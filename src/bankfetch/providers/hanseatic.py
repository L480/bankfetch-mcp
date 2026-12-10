# Ported from gnampf1/SyncusGnampfus (GPL-2.0), src/de/gnampf/syncusgnampfus/hanseatic/HanseaticSynchronizeJobKontoauszug.java@c9afb07  # noqa: E501
import base64
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import httpx

from ..errors import ProviderError
from ..http import http_status
from ..model import AccountData, Json, Txn, fmt_amount, slugify
from .base import Context, ProviderInfo, json_of

SIGN_IN_URL = base64.b64decode(
    "aHR0cHM6Ly9tZWluZS5oYW5zZWF0aWNiYW5rLmRlL2RlL3JlZ2lzdGVyL3NpZ24taW4="
).decode()
SCA_CUSTOMER = "/openScaBroker/1.0/customer/"
ACCOUNTS = "/customerportal/1.0/accounts?skipCache=false"
TRANSACTIONS = "/transaction/1.0/transactionsEnriched/"
SCA_SESSION = "/scaBroker/1.0/session"
SCA_STATUS = "/scaBroker/1.0/status/"
FORM = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}
BROWSER = {
    "Accept": "application/json",
    "Origin": "https://meine.hanseaticbank.de",
    "Referer": "https://meine.hanseaticbank.de/",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
}
MAX_PAGES = 500
CURRENCIES = {"978": "EUR", "840": "USD", "826": "GBP", "756": "CHF"}


def _find(html: str, name: str) -> str:
    m = re.search(rf'{name}:"([^"]+)"', html.replace("\n", "").replace("\r", ""))
    if not m:
        raise ProviderError(f"Sign-in page does not contain {name} (page format changed?).")
    return m.group(1)


def _raise_status(resp: httpx.Response, what: str) -> None:
    if resp.status_code != 200:
        raise ProviderError(f"{what} failed ({http_status(resp)}).")


def _id_token_claims(token: str) -> Json:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims: Json = json.loads(base64.urlsafe_b64decode(payload))
        return claims
    except (IndexError, ValueError) as exc:
        raise ProviderError("ID token not readable.") from exc


class Session:
    def __init__(self, ctx: Context, client: httpx.Client):
        self.ctx = ctx
        self.c = client
        self.base = ""
        self.basic = ""
        self.auth = ""
        self.login_id = ctx.cfg.get("login_id", "")
        self.password = ctx.cfg.get("password", "")

    def _token(self, headers: Json, data: Json) -> httpx.Response:
        return self.c.post(f"{self.base}/token", headers={**FORM, **headers}, data=data)

    def _basic_headers(self) -> Json:
        h = {"authorization": f"Basic {self.basic}"}
        if self.ctx.state.get("devicetoken"):
            h["DEVICETOKEN"] = self.ctx.state["devicetoken"]
        return h

    def login(self) -> None:
        if not self.login_id or not self.password:
            raise ProviderError("Hanseatic: login ID/password missing (bankfetch config set).")
        page = self.c.get(SIGN_IN_URL, headers={"Accept-Language": "de-DE,de;q=0.9"})
        _raise_status(page, "Sign-in page")
        self.basic = _find(page.text, "BASIC_AUTH").removeprefix("Basic ")
        self.base = _find(page.text, "NORTHLAYER_BASE_URL")
        if not self.base.startswith("https://"):
            raise ProviderError("Hanseatic: unexpected API base URL (page format changed?).")
        key = _find(page.text, "NORTHLAYER_CLIENT_KEY")
        secret = _find(page.text, "NORTHLAYER_CLIENT_SECRET")

        resp = self._token(
            {"authorization": "Bearer undefined"},
            {"grant_type": "client_credentials", "client_id": key, "client_secret": secret},
        )
        _raise_status(resp, "Login (client token)")
        generic = json_of(resp).get("access_token")
        if not generic:
            raise ProviderError("No generic token received.")

        resp = self._token(
            self._basic_headers(),
            {
                "grant_type": "hbSCACustomPassword",
                "password": self.password,
                "loginId": self.login_id,
            },
        )
        _raise_status(resp, "Login")
        body = json_of(resp)
        token = body.get("access_token")
        if not token:
            if not body.get("id_token"):
                raise ProviderError("Neither access nor ID token received.")
            body = self._sca_login(body["id_token"], generic)
            token = body["access_token"]
        self.auth = f"{body.get('token_type') or 'Bearer'} {token}"
        self.ctx.prompter.info("Hanseatic: login successful.")

    def _sca_login(self, id_token: str, generic: str) -> Json:
        sca_id = _id_token_claims(id_token).get("sca_id")
        if not sca_id:
            raise ProviderError("sca_id missing in the ID token.")
        status_url = f"{self.base}{SCA_CUSTOMER}{self.login_id}/status/{sca_id}"
        headers = {"authorization": f"Bearer {generic}"}
        otp: str | None = None
        informed = False

        def check() -> str | None:
            nonlocal otp, informed
            resp = self.c.get(status_url, headers=headers)
            _raise_status(resp, "SCA status")
            data = json_of(resp)
            status = data.get("status")
            if status == "complete":
                result = data.get("resultData") or {}
                if result.get("DEVICETOKEN"):
                    self.ctx.state["devicetoken"] = result["DEVICETOKEN"]
                return "done"
            if status in ("open", "accepted"):
                if data.get("scaType") == "SMS":
                    otp = self.ctx.prompter.ask_code("Hanseatic: enter the TAN sent by SMS.", None)
                    return "otp"
                if not informed:
                    self.ctx.prompter.info("Hanseatic: confirm the sign-in in the Hanseatic app.")
                    informed = True
                return None
            raise ProviderError(f"Unknown SCA status '{status}', approval denied?")

        self.ctx.wait_for(check, "approval in the Hanseatic app")
        if otp is None:
            data = {
                "grant_type": "hbSCACustomPassword",
                "password": self.password,
                "loginId": self.login_id,
            }
        else:
            data = {
                "grant_type": "hbSCACustomPassword",
                "loginId": self.login_id,
                "otp": otp,
                "scaId": sca_id,
            }
        resp = self._token(self._basic_headers(), data)
        _raise_status(resp, "Login (second factor)")
        body: Json = json_of(resp)
        if not body.get("access_token"):
            raise ProviderError("Login failed, no access token after 2FA.")
        return body

    def get(self, path: str) -> httpx.Response:
        return self.c.get(self.base + path, headers={"authorization": self.auth})

    def approve_history(self) -> None:
        otp: str | None = None
        last = None

        def attempt() -> bool:
            nonlocal otp, last
            resp = self.c.post(
                self.base + SCA_SESSION,
                headers={"authorization": self.auth},
                json={"initiator": "ton-sca-fe", "lang": "de", "session": self.auth},
            )
            _raise_status(resp, "2FA request")
            data = json_of(resp)
            uid = data.get("scaUniqueId")
            otp = None
            if data.get("scaType") == "SMS":
                msg = "Hanseatic: enter the TAN for older transactions (SMS)."
                if last:
                    msg += f" Last code not accepted ({last})."
                otp = self.ctx.prompter.ask_code(msg, None)
            else:
                self.ctx.prompter.info("Hanseatic: confirm fetching older transactions in the app.")
            url = f"{self.base}{SCA_STATUS}{uid}"

            def poll() -> Json | None:
                nonlocal otp
                if otp is not None:
                    r = self.c.put(url, headers={"authorization": self.auth}, json={"otp": otp})
                    otp = None
                else:
                    r = self.c.get(url, headers={"authorization": self.auth})
                _raise_status(r, "2FA validation")
                d = json_of(r)
                if d.get("status") in ("open", "accepted"):
                    return None
                return dict(d)

            result = self.ctx.wait_for(poll, "approval for older transactions")
            if result.get("status") == "complete" and result.get("resultCode") == 200:
                return True
            last = f"{result.get('resultCode')} / {result.get('status')}"
            return False

        for _ in range(3):
            if attempt():
                return
        raise ProviderError("Approval for older transactions rejected.")


def _dmy(text: str) -> str:
    try:
        return datetime.strptime(text, "%d.%m.%Y").date().isoformat()
    except (ValueError, TypeError):
        return ""


def _foreign(text: str) -> tuple[str, str]:
    m = re.match(r"^\s*(-?[\d.,]+)\s*([A-Za-z€$£]+)\s*$", text or "")
    if not m:
        return "", ""
    num = m.group(1).replace(".", "").replace(",", ".")
    try:
        return fmt_amount(Decimal(num)), m.group(2)
    except InvalidOperation:
        return "", ""


def parse_transaction(t: Json) -> Txn:
    merchant = t.get("merchantData") or {}
    orig_amount, orig_cur = _foreign(t.get("foreignAmount", ""))
    booked = t.get("booked", True) is not False
    code = str(t.get("currencyCode", ""))
    return Txn(
        id=str(t.get("transactionId") or ""),
        booking_date=_dmy(t.get("date", "")),
        value_date=_dmy(t.get("transactionDate", "")),
        amount=fmt_amount(t["amount"]),
        currency=CURRENCIES.get(code, code),
        status="booked" if booked else "pending",
        type=t.get("creditDebitKey") or "",
        counterparty=t.get("merchantName") or t.get("recipientName") or merchant.get("name") or "",
        description=t.get("description") or "",
        category=merchant.get("category") or "",
        original_amount=orig_amount,
        original_currency=orig_cur,
    )


def _fetch_transactions(s: Session, number: str, since: date | None) -> list[Txn]:
    out: dict[int, list[Txn]] = {}
    page = 0
    sca_done = False
    while True:
        page += 1
        if page > MAX_PAGES:
            raise ProviderError("Too many pages (aborting).")
        resp = s.get(
            f"{TRANSACTIONS}{number}?page={page}&withReservations=true&withEnrichments=true"
        )
        _raise_status(resp, "Fetching transactions")
        body = json_of(resp)
        items = [parse_transaction(t) for t in body.get("transactions") or []]
        out[page] = items
        more = bool(body.get("more", False))
        more_sca = bool(body.get("moreWithSCA", False))
        dates = [d for t in items if t.status == "booked" and (d := t.booking_date)]
        reached = since is not None and dates and min(dates) < since.isoformat()
        if reached or (not items and not more):
            break
        if more:
            continue
        if more_sca:
            if sca_done:
                raise ProviderError("Second factor succeeded but was requested again.")
            s.ctx.prompter.info(
                "Hanseatic: second factor needed for older transactions; the request may only "
                "show up after opening the Hanseatic app."
            )
            try:
                s.approve_history()
            except ProviderError as exc:
                s.ctx.prompter.info(f"Hanseatic: {exc} Keeping the recent transactions only.")
                break
            sca_done = True
            out.clear()
            page = 0
            continue
        break
    return [t for p in sorted(out) for t in out[p]]


INFO = ProviderInfo(
    name="hanseatic",
    label="Hanseatic Bank",
    defaults={"enabled": False, "login_id": "", "password": "", "state": {}},
    secret_keys=frozenset({"login_id", "password"}),
    login="Login ID + password, then approval in the Hanseatic app or an SMS TAN.",
)


def fetch(ctx: Context) -> list[AccountData]:
    with ctx.client(headers=BROWSER) as client:
        s = Session(ctx, client)
        s.login()
        resp = s.get(ACCOUNTS)
        _raise_status(resp, "Account query")
        accounts = json_of(resp)
        own = [a for a in accounts if str(a.get("customerNumber")) == s.login_id] or accounts
        result = []
        for acc in own:
            number = str(acc.get("accountNumber"))
            slug = f"credit-card-{slugify(number)[-4:]}"
            since = ctx.since_for(slug)
            txns = _fetch_transactions(s, number, since)
            result.append(AccountData(slug, f"Hanseatic credit card {slug[-4:]}", txns))
        return result
