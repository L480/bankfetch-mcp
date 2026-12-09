import argparse
import getpass
import sqlite3
import sys
import traceback
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import date

from . import config as cfgmod
from . import db
from .config import output_dir_override
from .errors import ConfigError
from .http import redact_text
from .model import AccountData, Json, assign_ids
from .prompter import Prompter, TerminalPrompter
from .providers import get_provider, provider_names
from .providers.base import Context
from .runlog import LoggingPrompter, RunLog

MIN_SECRET_LEN = 4


@dataclass
class Row:
    bank: str
    account: str = "-"
    new: str = "-"
    updated: str = "-"
    total: str = "-"
    newest: str = "-"
    error: str = ""


def _describe(exc: Exception) -> str:
    msg = str(exc).strip() or type(exc).__name__
    if type(exc).__module__.split(".")[0] in ("httpx", "httpcore", "builtins", "ssl"):
        msg = f"{type(exc).__name__}: {msg}"
    return redact_text(msg)


def write_account(conn: sqlite3.Connection, bank: str, acct: AccountData) -> Row:
    aid = db.account_id(bank, acct.slug)
    assign_ids(aid, acct.txns)
    with db.transaction(conn):
        db.upsert_account(conn, bank, acct.slug, acct.name)
        res = db.merge_account(conn, aid, acct.txns)
    return Row(bank, acct.slug, str(res.new), str(res.updated), str(res.total), res.newest or "-")


def run_banks(
    data: Json,
    names: list[str],
    prompter: Prompter,
    *,
    full: bool = False,
    since: date | None = None,
    debug: bool = False,
    ctx_extra: Json | None = None,
    runlog: RunLog | None = None,
    conn: sqlite3.Connection | None = None,
    on_state_change: Callable[[], None] | None = None,
) -> tuple[list[Row], bool]:
    if conn is not None:
        return _run_banks(
            conn, data, names, prompter, full, since, debug, ctx_extra, runlog, on_state_change
        )
    with closing(db.connect(output_dir_override() or data["output_dir"])) as own:
        return _run_banks(
            own, data, names, prompter, full, since, debug, ctx_extra, runlog, on_state_change
        )


def _run_banks(
    conn: sqlite3.Connection,
    data: Json,
    names: list[str],
    prompter: Prompter,
    full: bool,
    since: date | None,
    debug: bool,
    ctx_extra: Json | None,
    runlog: RunLog | None,
    on_state_change: Callable[[], None] | None,
) -> tuple[list[Row], bool]:
    overlap = data["overlap_days"]
    rows: list[Row] = []
    state_dirty = False
    for bank in names:
        bank_cfg = data["banks"].get(bank)
        if bank_cfg is None:
            rows.append(Row(bank, error="not configured"))
            continue
        state_before = repr(bank_cfg.get("state"))

        def since_for(slug: str, bank: str = bank) -> date | None:
            return db.compute_since(conn, db.account_id(bank, slug), overlap, full, since)

        secrets = tuple(
            v
            for k, v in bank_cfg.items()
            if k in cfgmod.SECRET_KEYS and isinstance(v, str) and len(v) >= MIN_SECRET_LEN
        )
        if runlog:
            runlog.add_secrets(secrets)
        extra: Json = {"secrets": secrets}
        if runlog and debug:
            extra["file_log"] = runlog.write
        extra.update(ctx_extra or {})
        ctx = Context(
            cfg=bank_cfg,
            state=bank_cfg.setdefault("state", {}) if bank in cfgmod.STATEFUL else {},
            prompter=prompter,
            since_for=since_for,
            debug=debug,
            **extra,
        )
        if runlog:
            runlog.write(f"== {bank}")
        try:
            accounts = get_provider(bank).fetch(ctx)
            if not accounts:
                rows.append(Row(bank, error="no accounts found"))
            for acct in accounts or []:
                rows.append(write_account(conn, bank, acct))
        except Exception as exc:  # one bank never aborts the others
            rows.append(Row(bank, error=_describe(exc)))
            if runlog:
                runlog.write(f"ERROR {bank}: {type(exc).__name__}: {rows[-1].error}")
                if debug:
                    runlog.write("".join(traceback.format_exception(exc)))
        finally:
            if repr(bank_cfg.get("state")) != state_before:
                state_dirty = True
                if on_state_change:
                    on_state_change()
    return rows, state_dirty


def format_summary(rows: list[Row]) -> str:
    head = ("Bank", "Account", "new", "updated", "total", "newest", "Error")
    table = [head] + [
        (r.bank, r.account, r.new, r.updated, r.total, r.newest, r.error) for r in rows
    ]
    widths = [max(len(str(line[i])) for line in table) for i in range(len(head))]
    return "\n".join(
        "  ".join(str(c).ljust(w) for c, w in zip(line, widths, strict=True)).rstrip()
        for line in table
    )


def run_fetch(args: argparse.Namespace, prompter: Prompter | None = None) -> int:
    store = cfgmod.ConfigStore(cfgmod.default_path(getattr(args, "config", None)))
    if not store.exists():
        raise ConfigError(f"No configuration at {store.path}. Run first: bankfetch init")
    since = None
    if args.since:
        try:
            since = date.fromisoformat(args.since)
        except ValueError:
            raise ConfigError("--since expects YYYY-MM-DD.") from None
    unknown = [b for b in args.banks if b not in provider_names()]
    if unknown:
        raise ConfigError(
            f"Unknown bank: {', '.join(unknown)} (allowed: {', '.join(provider_names())})"
        )
    password = getpass.getpass("Master password: ")
    data = store.load(password)
    names = args.banks or [b for b in provider_names() if data["banks"].get(b, {}).get("enabled")]
    if not names:
        raise ConfigError("No bank enabled.")
    out_dir = output_dir_override() or data["output_dir"]
    conn = db.connect(out_dir)
    runlog = RunLog(out_dir)
    try:
        run_id = db.start_run(conn, names)
        rows, _ = run_banks(
            data,
            names,
            LoggingPrompter(prompter or TerminalPrompter(), runlog),
            full=args.full,
            since=since,
            debug=args.debug,
            runlog=runlog,
            conn=conn,
            on_state_change=lambda: store.save(data, password),
        )
        summary = format_summary(rows)
        db.finish_run(conn, run_id, summary)
        runlog.write(summary)
        print(summary, file=sys.stderr)
        print(f"Log: {runlog.path}", file=sys.stderr)
    finally:
        runlog.close()
        conn.close()
    return 1 if any(r.error for r in rows) else 0
