# Endpoint facts only from ahef-xyz/moneyfornothing; no code copied.
import re
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from time import time
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ..errors import ProviderError
from ..http import http_status
from ..model import AccountData, Json, Txn, fmt_amount, slugify
from .base import Context, ProviderInfo, json_of

API = "https://api.c24.de"
ORIGIN = "https://banking.c24.de"
P_QR_GENERATE = "/api/qrtoken/generate/"
P_QR_STATUS = "/api/qrtoken/status/"
P_COMPLETE = "/api/web-login/complete/"
P_REFRESH = "/api/web-login/refresh/"  # UNVERIFIED: refresh-token request/response shape
P_ME = "/api/v2/user/me/"
P_ACCOUNTS = "/api/user/me/accounts/internal/"
P_POCKETS = "/api/v3/pockets/"
P_SEARCH = "/api/v3/transactions/search/"
PAGE = 30
POLL_S = 2
POLLS_PER_QR = 60
MAX_ROTATIONS = 2
MAX_QR = 5
SLACK_DAYS = 7
CLOSED = {"closed", "terminated", "cancelled", "deleted"}
BERLIN = ZoneInfo("Europe/Berlin")


def _day(text: str | None) -> str:
    """ISO day; tz-aware timestamps are converted to the Berlin calendar day."""
    if not text:
        return ""
    text = text.strip()
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})", text)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    if "T" in text:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return (dt.astimezone(BERLIN) if dt.tzinfo else dt).date().isoformat()
        except ValueError:
            pass
    return text[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", text) else ""


def _amount(raw: object) -> str:
    text = str(raw).replace("\N{MINUS SIGN}", "-")
    text = re.sub(r"[^\d,.\-]", "", text)
    if "," in text and "." in text:
        text = (
            text.replace(".", "").replace(",", ".")
            if text.rfind(",") > text.rfind(".")
            else text.replace(",", "")
        )
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return fmt_amount(Decimal(text))
    except InvalidOperation as exc:
        raise ProviderError("C24: amount not readable.") from exc


def detail(tx: Json, *titles: str) -> str:
    wanted = {t.lower() for t in titles}
    for d in tx.get("data") or []:
        content = (d.get("content") or "").strip()
        if str(d.get("title", "")).lower() in wanted and content:
            return content
    return ""


def parse_transaction(tx: Json, currency: str = "EUR") -> Txn:
    pending = tx.get("preliminary") is True
    event = _day(tx.get("date"))
    booking = _day(detail(tx, "Buchungsdatum")) or event
    return Txn(
        id=str(tx.get("id") or ""),
        booking_date=event if pending else booking,
        value_date=event if pending else booking,
        amount=_amount(tx["amount"]),
        currency=currency,
        status="pending" if pending else "booked",
        type=tx.get("type") or "",
        counterparty=(tx.get("counterpart") or "").strip(),
        description=detail(tx, "Verwendungszweck", "Beschreibung") or tx.get("type") or "",
    )


class C24:
    def __init__(self, ctx: Context, client: httpx.Client):
        self.ctx = ctx
        self.c = client
        self.access = ""
        self.refresh = ""
        self.guid = str(uuid.uuid4())

    def headers(self, auth: bool = True) -> dict[str, str]:
        h = {
            "Accept": "application/json",
            "Origin": ORIGIN,
            "Referer": ORIGIN + "/",
            "x-c24-guid": self.guid,
            "x-c24-unicorn-guid": self.guid,
            "x-c24-tracingsession": self.guid,
            "x-c24-timestamp": str(int(time() * 1000)),
        }
        if auth and self.access:
            h["Authorization"] = f"Bearer {self.access}"
        return h

    def call(
        self, method: str, path: str, *, json: Any = None, auth: bool = True, retry: bool = True
    ) -> httpx.Response:
        resp = self.c.request(method, API + path, headers=self.headers(auth), json=json)
        if resp.status_code == 401 and auth and retry and self.refresh and self._renew():
            return self.call(method, path, json=json, auth=auth, retry=False)
        return resp

    def _renew(self) -> bool:
        resp = self.c.post(
            API + P_REFRESH, headers=self.headers(False), json={"refresh_token": self.refresh}
        )
        if resp.status_code != 200:
            return False
        data = json_of(resp)
        if not data.get("access_token"):
            return False
        self.access = data["access_token"]
        self.refresh = data.get("refresh_token") or self.refresh
        return True

    def login(self) -> None:
        p = self.ctx.prompter
        for _ in range(MAX_QR):
            resp = self.call("GET", P_QR_GENERATE, auth=False)
            token = json_of(resp).get("qrtoken") if resp.status_code == 200 else None
            if not token:
                raise ProviderError(f"C24: no QR token received ({http_status(resp)}).")
            p.show_qr(token, "C24: scan the QR code with the C24 app.")
            uuid_ = None
            rotations = 0
            for _poll in range(POLLS_PER_QR):
                self.ctx.sleep(POLL_S)
                st = self.call("POST", P_QR_STATUS, json={"qrtoken": token}, auth=False)
                if st.status_code != 200:
                    break
                body = json_of(st)
                rotated = body.get("qrtoken")
                if rotated and rotated != token:
                    token = rotated
                    rotations += 1
                    if rotations > MAX_ROTATIONS:
                        break
                    p.show_qr(token, "C24: scan the QR code with the C24 app (new code).")
                uuid_ = body.get("web_login_uuid")
                if uuid_:
                    break
            if not uuid_:
                p.info("C24: QR code expired, generating a new one.")
                continue
            pin = p.ask_code("C24: enter the 6-digit code from the C24 app.", 6)
            done = self.call(
                "POST",
                P_COMPLETE,
                json={"web_login_pin": pin, "qrtoken": token, "web_login_uuid": uuid_},
                auth=False,
            )
            if 400 <= done.status_code < 500:
                raise ProviderError(f"C24: code rejected ({http_status(done)}).")
            data = json_of(done) if done.status_code == 200 else {}
            if not data.get("access_token"):
                raise ProviderError(f"C24: login incomplete ({http_status(done)}).")
            self.access = data["access_token"]
            self.refresh = data.get("refresh_token") or ""
            if self.call("GET", P_ME).status_code != 200:
                raise ProviderError("C24: session invalid after login.")
            return
        raise ProviderError("C24: QR code expired too often.")

    def get_json(self, path: str, what: str) -> Json:
        resp = self.call("GET", path)
        if resp.status_code != 200:
            raise ProviderError(f"C24: {what} failed ({http_status(resp)}).")
        data: Json = json_of(resp)
        return data

    def accounts(self) -> list[tuple[str, str, str]]:
        """(account/pocket number, slug, name)"""
        data = self.get_json(P_ACCOUNTS, "fetching accounts")
        pockets = list(data.get("pockets") or [])
        known = {p.get("pocket_number") for p in pockets}
        extra = self.get_json(P_POCKETS, "fetching pockets").get("pockets") or []
        pockets += [p for p in extra if p.get("pocket_number") not in known]
        out = []
        for a in data.get("accounts") or []:
            if str(a.get("state", "")).lower() in CLOSED:
                continue
            num = str(a["account_number"])
            ident = re.sub(r"\s", "", a.get("iban") or num)
            out.append((num, f"giro-{ident[-4:]}", a.get("name") or "C24 account"))
        for p in pockets:
            if str(p.get("state", "")).lower() in CLOSED or p.get("date_of_closure"):
                continue
            name = (
                (p.get("custom_details") or {}).get("name")
                or (p.get("personalization") or {}).get("name")
                or "pocket"
            )
            num = str(p["pocket_number"])
            out.append((num, f"pocket-{slugify(name) or num[-4:]}", name))
        slugs: dict[str, int] = {}
        uniq = []
        for num, slug, name in out:
            n = slugs.get(slug, 0)
            slugs[slug] = n + 1
            uniq.append((num, slug if n == 0 else f"{slug}-{num[-4:]}", name))
        return uniq

    def transactions(self, number: str, since: date | None) -> list[Txn]:
        stop = since - timedelta(days=SLACK_DAYS) if since else None
        out: list[Txn] = []
        offset = 0
        for _ in range(10_000):
            resp = self.call(
                "POST",
                P_SEARCH,
                json={
                    "criteria": {"account_numbers": [number]},
                    "pagination": {"limit": PAGE, "offset": offset},
                },
            )
            if resp.status_code != 200:
                raise ProviderError(f"C24: fetching transactions failed ({http_status(resp)}).")
            body = json_of(resp)
            items = body.get("transactions") or []
            out.extend(
                parse_transaction(t)
                for t in items
                if str(t.get("account_number", number)) == number
            )
            more = (body.get("pagination") or {}).get("more")
            oldest = _day((items[-1].get("sortDate") or items[-1].get("date")) if items else "")
            if not items or not more:
                break
            if stop and oldest and oldest < stop.isoformat():
                break
            offset += PAGE
        return out


INFO = ProviderInfo(
    name="c24",
    label="C24",
    defaults={"enabled": False},
    login="QR code scanned with the C24 app, then a 6-digit code from the app.",
)


def fetch(ctx: Context) -> list[AccountData]:
    with ctx.client(
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
        }
    ) as client:
        c24 = C24(ctx, client)
        c24.login()
        return [
            AccountData(slug, name, c24.transactions(num, ctx.since_for(slug)))
            for num, slug, name in c24.accounts()
        ]
