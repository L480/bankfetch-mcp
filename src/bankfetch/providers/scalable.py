import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..errors import ProviderError
from ..http import LOG_BODY, redact_text
from ..model import AccountData, Json, Txn, fmt_amount
from ..tmpdirs import shm_dir
from .base import Context, ProviderInfo
from .c24 import _day

PAGE_SIZE = 100
SLACK_DAYS = 7
MAX_PAGES = 1000
LOGIN_TIMEOUT = 600
CMD_TIMEOUT = 120
SKIP_STATUS = {"CANCELLED", "EXPIRED", "REJECTED"}
PENDING_STATUS = {"CREATED", "REQUESTED", "PENDING", "PARTIAL_FILLED", "CANCEL_REQUESTED"}
OUTFLOW = ("WITHDRAW", "FEE", "TAX", "OUT", "BUY", "SAVINGS_PLAN", "SWAP_OUT")
CONFIG_TOML = '[auth]\nsession_backend = "file"\n'


def make_home() -> Path:
    return Path(tempfile.mkdtemp(prefix="bankfetch-sc-", dir=shm_dir()))


def sc_env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    for k in list(env):
        if k.startswith("SC_"):
            del env[k]
    sub = {n: home / n for n in ("home", "config", "data", "state", "cache", "tmp")}
    for p in sub.values():
        p.mkdir(mode=0o700)
    cfg = sub["config"] / "scalable-cli"
    cfg.mkdir(mode=0o700)
    (cfg / "config.toml").write_text(CONFIG_TOML)
    env.update(
        HOME=str(sub["home"]),
        XDG_CONFIG_HOME=str(sub["config"]),
        XDG_DATA_HOME=str(sub["data"]),
        XDG_STATE_HOME=str(sub["state"]),
        XDG_CACHE_HOME=str(sub["cache"]),
        TMPDIR=str(sub["tmp"]),
    )
    return env


class Sc:
    def __init__(self, path: str, env: dict[str, str], log: Callable[[str], None] | None = None):
        self.path = path
        self.env = env
        self.log = log

    def _run(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        try:
            r = subprocess.run([self.path, *args], env=self.env, **kw)  # noqa: S603
            if self.log:
                self.log(f"sc {' '.join(args)} -> exit {r.returncode}")
                for name in ("stdout", "stderr"):
                    out = getattr(r, name, None)
                    if isinstance(out, str) and out:
                        cut = "...[truncated]" if len(out) > LOG_BODY else ""
                        self.log(f"sc {name}: {out[:LOG_BODY]}{cut}")
            return r
        except FileNotFoundError:
            raise ProviderError(
                f"Scalable: '{self.path}' not found (check scalable.sc_path)."
            ) from None
        except subprocess.TimeoutExpired:
            raise ProviderError(f"Scalable: `sc {args[0]}` timed out.") from None

    def login(self) -> None:
        r = self._run(["login", "--local-read-only"], timeout=LOGIN_TIMEOUT)
        if r.returncode != 0:
            raise ProviderError(f"Scalable: login failed (sc exit {r.returncode}).")

    def logout(self) -> None:
        with contextlib.suppress(ProviderError):
            self._run(["logout"], timeout=30, capture_output=True)

    def json(self, args: list[str]) -> Json:
        r = self._run([*args, "--json"], capture_output=True, text=True, timeout=CMD_TIMEOUT)
        try:
            env = json.loads(r.stdout, parse_float=Decimal)
        except ValueError:
            env = None
        if r.returncode != 0 or not isinstance(env, dict) or env.get("ok") is False:
            err = (env or {}).get("error") or {} if isinstance(env, dict) else {}
            detail = err.get("code") or f"Exit {r.returncode}"
            raise ProviderError(
                redact_text(f"Scalable: `sc {' '.join(args[:2])}` failed ({detail}).")
            )
        data: Json = env["data"] if isinstance(env.get("data"), dict) else env
        result = data.get("result")
        return result if isinstance(result, dict) else data


def _signed(amount: object, kind: str, side: str | None = None) -> str:
    if amount in (None, ""):
        return ""
    text = str(amount)
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ProviderError("Scalable: amount not readable.") from None
    if text.lstrip().startswith("-") or value == 0:
        return fmt_amount(value)
    marker = (side or kind or "").upper()
    if "TAX_RETURN" not in marker and any(m in marker for m in OUTFLOW):
        value = -value
    return fmt_amount(value)


def skip_reason(it: Json) -> str | None:
    status = str(it.get("status") or "").upper()
    if status in SKIP_STATUS:
        return f"status {status}"
    if it.get("amount") in (None, ""):
        return f"no amount ({it.get('summary_type') or it.get('type') or 'unknown type'})"
    return None


def parse_item(it: Json) -> Txn | None:
    if skip_reason(it):
        return None
    status = str(it.get("status") or "").upper()
    kind = (
        it.get("cash_transaction_type")
        or it.get("security_transaction_type")
        or it.get("non_trade_security_transaction_type")
        or it.get("type")
        or ""
    )
    day = _day(
        it.get("last_event_datetime") if isinstance(it.get("last_event_datetime"), str) else ""
    )
    qty = it.get("quantity")
    if qty in (None, ""):
        qty = it.get("eltif_quantity")
    return Txn(
        id=str(it.get("id") or ""),
        booking_date=day,
        value_date=day,
        amount=_signed(it["amount"], str(kind), it.get("side")),
        currency=it.get("currency") or "EUR",
        status="pending" if status in PENDING_STATUS else "booked",
        type=str(kind),
        description=it.get("description") or "",
        isin=it.get("isin") or it.get("related_isin") or "",
        quantity=fmt_amount(Decimal(str(qty))) if qty not in (None, "") else "",
    )


def _page_all(sc: Sc, base: list[str], since: date | None) -> list[Txn]:
    args = [*base, "--page-size", str(PAGE_SIZE)]
    if since:
        args += ["--from-time", f"{since - timedelta(days=SLACK_DAYS)}T00:00:00Z"]
    out: list[Txn] = []
    dropped: Counter[str] = Counter()
    seen = 0
    cursor = None
    for _ in range(MAX_PAGES):
        data = sc.json(args + (["--cursor", cursor] if cursor else []))
        items = data.get("items") or []
        seen += len(items)
        for it in items:
            if reason := skip_reason(it):
                dropped[reason] += 1
            else:
                if txn := parse_item(it):
                    out.append(txn)
        cursor = data.get("cursor")
        if not cursor or not items:
            break
    if seen and not out:
        reasons = ", ".join(f"{n}x {r}" for r, n in dropped.most_common())
        raise ProviderError(
            f"Scalable: `sc {' '.join(base[:2])}` returned {seen} items, all dropped ({reasons})."
        )
    return out


INFO = ProviderInfo(
    name="scalable",
    label="Scalable Capital",
    defaults={"enabled": False, "sc_path": "sc"},
    login="Browser login through the official 'sc' CLI.",
)


def fetch(ctx: Context) -> list[AccountData]:
    sc_path = ctx.cfg.get("sc_path") or "sc"
    home = make_home()
    sc = Sc(sc_path, {}, ctx.file_log if ctx.debug else None)
    try:
        sc.env = sc_env(home)
        ctx.prompter.info("Scalable: device-code login (`sc` prints URL and code).")
        sc.login()
        try:
            result: list[AccountData] = []
            pf = sc.json(["broker", "portfolios"]).get("portfolios") or []
            for p in pf:
                pid = str(p["portfolio_id"])
                slug = (
                    "cash-account"
                    if len(pf) == 1
                    else f"cash-account-{re.sub(r'[^a-z0-9]', '', pid.lower())[-4:]}"
                )
                txns = _page_all(
                    sc, ["broker", "transactions", "--portfolio-id", pid], ctx.since_for(slug)
                )
                result.append(AccountData(slug, "Cash account", txns))
            if ctx.cfg.get("overnight", True):
                txns = _page_all(sc, ["overnight", "transactions"], ctx.since_for("overnight"))
                result.append(AccountData("overnight", "Overnight", txns))
            return result
        finally:
            sc.logout()
    finally:
        shutil.rmtree(home, ignore_errors=True)
