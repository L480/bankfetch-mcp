# Ported from gnampf1/SyncusGnampfus (GPL-2.0), src/de/gnampf/syncusgnampfus/amex/AMEXSynchronizeJobKontoauszug.java@c9afb07
import base64
import contextlib
import json
import os
import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx

from ..errors import ProviderError
from ..http import SEP, http_status, redact_text
from ..model import AccountData, Json, Txn, fmt_amount
from .base import Context, ProviderInfo, json_of


def _d(b64: str) -> str:
    return base64.b64decode(b64).decode()


APP_ID = _d("Y29tLmFtZXJpY2FuZXhwcmVzcy5hbmRyb2lkLmFjY3RzdmNzLmRl")
APP_VERSION = "7.35.1"
APP_NAME = "AMEX"
GIT_SHA = "857f2581d"
DEVICE_MODEL = "SM-S911B"
USER_AGENT = f"Android/14 {APP_ID}/{APP_VERSION} de-DE {DEVICE_MODEL}"
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"

URL_LOGIN = _d(
    "aHR0cHM6Ly9tb2JpbGVvbmUuYW1lcmljYW5leHByZXNzLmNvbS9tb2JpbGVvbmUvbXNsL3NlcnZpY2VzL2FjY291bnRzZXJ2aWNpbmcvdjEvbG9naW5zdW1tYXJ5"
)
URL_CHALLENGES = _d(
    "aHR0cHM6Ly9mdW5jdGlvbnMuYW1lcmljYW5leHByZXNzLmNvbS9SZWFkQXV0aGVudGljYXRpb25DaGFsbGVuZ2VzLnYz"
)
URL_DELIVERY = _d(
    "aHR0cHM6Ly9mdW5jdGlvbnMuYW1lcmljYW5leHByZXNzLmNvbS9DcmVhdGVPbmVUaW1lUGFzc2NvZGVEZWxpdmVyeS52Mw=="
)
URL_ANSWER = _d(
    "aHR0cHM6Ly9mdW5jdGlvbnMuYW1lcmljYW5leHByZXNzLmNvbS9VcGRhdGVBdXRoZW50aWNhdGlvblRva2VuV2l0aENoYWxsZW5nZS52Mw=="
)
URL_FINAL_LOGIN = _d(
    "aHR0cHM6Ly9nbG9iYWwuYW1lcmljYW5leHByZXNzLmNvbS9teWNhL2xvZ29uL2VtZWEvYWN0aW9uL2xvZ2lu"
)
URL_TRUST = _d(
    "aHR0cHM6Ly9mdW5jdGlvbnMuYW1lcmljYW5leHByZXNzLmNvbS9DcmVhdGVUd29GYWN0b3JBdXRoZW50aWNhdGlvbkZvclVzZXIudjE="
)
URL_ACTIVITY = _d(
    "aHR0cHM6Ly9nbG9iYWwuYW1lcmljYW5leHByZXNzLmNvbS9hY3Rpdml0eS9yZWNlbnQ/YXBwdjU9ZmFsc2U="
)
URL_TIMELINE = _d(
    "aHR0cHM6Ly9tb2JpbGVvbmUuYW1lcmljYW5leHByZXNzLmNvbS9tb2JpbGVvbmUvbXNsL3NlcnZpY2VzL3RpbWVsaW5lL3YxL3RpbWVsaW5lRGV0YWls"
)
URL_PERIODS = _d(
    "aHR0cHM6Ly9nbG9iYWwuYW1lcmljYW5leHByZXNzLmNvbS9hcGkvc2VydmljaW5nL3YxL2ZpbmFuY2lhbHMvc3RhdGVtZW50X3BlcmlvZHM="
)
URL_TRANSACTIONS = _d(
    "aHR0cHM6Ly9tb2JpbGVvbmUuYW1lcmljYW5leHByZXNzLmNvbS9tb2JpbGVvbmUvbXNsL3NlcnZpY2VzL3N0YXRlbWVudHMvdjEvdHJhbnNhY3Rpb25zP2VuZERhdGU9"
)
URL_LOGOUT = _d("aHR0cHM6Ly9mdW5jdGlvbnMuYW1lcmljYW5leHByZXNzLmNvbS9EZWxldGVVc2VyU2Vzc2lvbi52MQ==")
JOURNEY = "aexp.global:create:session"
MAX_CODE_TRIES = 3
MAX_OFFSET_PAGES = 1000


def _utc_offset_s() -> int:
    off = datetime.now().astimezone().utcoffset()
    return int(off.total_seconds()) if off else 0


def _axp(name: str) -> str:
    return f"x-axp-{name}"


def parse_transit(source: Any) -> Any:
    """Port of upstream TransformStrangeJSON for the cached transit-JSON page state."""
    if not isinstance(source, list) or not source:
        return source
    head = source[0]
    if isinstance(head, list):
        return parse_transit(head)
    out: Json = {}
    if head == "^ ":
        for i in range(1, len(source) - 1, 2):
            val = source[i + 1]
            out[source[i]] = parse_transit(val) if isinstance(val, list) else val
        return out
    if head == "~#iM":
        arr = source[1]
        for i in range(0, len(arr) - 1, 2):
            val = arr[i + 1]
            out[arr[i]] = parse_transit(val) if isinstance(val, list) else val
        return out
    if head == "~#iL":
        return [parse_transit(v) if isinstance(v, list) else v for v in source[1]]
    return source


def cards_from_state(state: Json, wanted: set[str] | None = None) -> dict[str, Json]:
    """Path from upstream, confirmed 2026-12-08: modules/axp-myca-root/products/details/types/CARD_PRODUCT."""
    try:
        products = state["modules"]["axp-myca-root"]["products"]["details"]["types"][
            "CARD_PRODUCT"
        ]["productsList"]
    except (KeyError, TypeError):
        return {}
    cards: dict[str, Json] = {}
    for item in products.values():
        number = (item.get("account") or {}).get("display_account_number")
        token = item.get("account_token")
        if not number or not token:
            continue
        entry = {"token": token}
        if (item.get("_flags") or {}).get("isSupp"):
            for main in products.values():
                supps = main.get("supplementary_accounts") or []
                if token in supps:
                    entry["main_token"] = main.get("account_token")
                    entry["supp_index"] = supps.index(token) + 1
                    break
        cards[str(number)] = entry
    return cards


def extract_initial_state(html: str) -> Json | None:
    """Upstream needs a JS engine; only an inline JSON assignment is handled here."""
    m = re.search(r"__INITIAL_STATE__\s*=\s*", html)
    if not m:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(html, m.end())
        if isinstance(value, str):
            value = json.loads(value)
        parsed = parse_transit(value)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _card_entry(raw: Any) -> Json:
    return {"token": raw} if isinstance(raw, str) else dict(raw)


def _status_text(status: Json) -> str:
    """reportingCode plus the status texts the server sent (upstream only knows LOGON1001)."""
    parts = []
    for key in ("reportingCode", "legacyCode", "message", "statusDescription"):
        value = status.get(key)
        if isinstance(value, str | int) and not isinstance(value, bool) and str(value).strip():
            parts.append(redact_text(str(value).strip())[:200])
    return SEP.join(dict.fromkeys(parts)) or "unbekannt"


class Amex:
    def __init__(self, ctx: Context, client: httpx.Client):
        self.ctx = ctx
        self.c = client
        self.cookies: dict[str, str] = {}
        self.raw_token = ""
        self.gatekeeper: str | None = None
        self.bluebox: str | None = None
        st = ctx.state
        dev = st.get("device_id", "")
        self.device_id: str = dev if len(dev) == 16 else os.urandom(8).hex()
        self.instance_id: str = st.get("instance_id") or base64.urlsafe_b64encode(
            os.urandom(16)
        ).decode().rstrip("=")

    def _common_headers(self, request_id: str | None = None) -> dict[str, str]:
        now = datetime.now(UTC)
        return {
            "Accept": "application/json",
            _axp("timezoneoffset"): str(_utc_offset_s() * 1000),
            _axp("public-guid"): "UNAVAILABLE",
            _axp("os"): "Android",
            _axp("request-id"): request_id or str(uuid.uuid4()),
            _axp("git-sha"): GIT_SHA,
            _axp("manufacturer"): "samsung",
            _axp("device-time"): now.strftime("%Y-%m-%dT%H:%M:%S.")
            + f"{now.microsecond // 1000:03d}Z",
            _axp("device-timezone-name"): str(datetime.now().astimezone().tzinfo or "UTC"),
            _axp("locales"): "x-axp-locales: de-DE",
            _axp("app-id"): APP_ID,
            _axp("app-version"): APP_VERSION,
            _axp("app-name"): APP_NAME,
            _axp("instance-id"): self.instance_id,
            _axp("device-code-name"): "dm1q",
            _axp("device-id"): self.device_id,
            _axp("device-model"): DEVICE_MODEL,
            _axp("os-version"): "14",
            _axp("app-market"): "de",
            "User-Agent": USER_AGENT,
            _axp("process-id"): str(uuid.uuid4()),
        }

    def mobile_headers(self, account_token: str | None = None) -> dict[str, str]:
        h = self._common_headers()
        h["Content-Type"] = "application/json; charset=UTF-8"
        h["Authorization"] = "AMAT " + self.raw_token
        if account_token:
            h[_axp("account-token")] = account_token
        if self.gatekeeper:
            h[_axp("gatekeeper")] = self.gatekeeper
        if self.bluebox:
            h[_axp("blueboxvalues")] = self.bluebox
        return h

    def _send(self, method: str, url: str, headers: dict[str, str], **kw: Any) -> httpx.Response:
        h = dict(headers)
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        resp = self.c.request(method, url, headers=h, follow_redirects=True, **kw)
        for hop in [*resp.history, resp]:
            for raw in hop.headers.get_list("set-cookie"):
                pair = raw.split(";", 1)[0]
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    self.cookies[k.strip()] = v.strip()
        return resp

    def web(self, method: str, url: str, **kw: Any) -> httpx.Response:
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        headers.update(kw.pop("headers", {}))
        return self._send(method, url, headers, **kw)

    def mobile(self, method: str, url: str, token: str | None = None, **kw: Any) -> httpx.Response:
        return self._send(method, url, self.mobile_headers(token), **kw)

    def login(self) -> None:
        cfg = self.ctx.cfg
        if not cfg.get("user") or not cfg.get("password"):
            raise ProviderError("AMEX: user/password missing (bankfetch config set).")
        headers = self._common_headers()
        headers.update({"X-SpanRelay": "LOGIN_PROCESS", _axp("request-sequence"): "1"})
        body = {
            "loginCredentials": {
                "userIdLogin": {
                    "userId": cfg["user"],
                    "password": cfg["password"],
                    "rememberMeFlag": True,
                }
            },
            "cardArtRequest": [{"minimumWidth": 1490, "tag": "big-image"}],
        }
        self.ctx.prompter.info("AMEX: Login ...")
        resp = self._send("POST", URL_LOGIN, headers, json=body)
        if resp.status_code == 403:
            raise ProviderError(
                "AMEX: login rejected (403), technical problems or bot protection; retry in a few hours."
            )
        if resp.status_code != 200:
            raise ProviderError(f"AMEX: login failed ({http_status(resp)}).")
        data = json_of(resp)
        status = data.get("status") or {}
        if not status.get("success"):
            if status.get("reportingCode") == "LOGON1001":
                raise ProviderError("AMEX: wrong username or password.")
            raise ProviderError(
                f"AMEX: login rejected ({_status_text(status)}). Unknown code; "
                "check the account in the AMEX web portal (locked/confirmation needed?), details: --debug."
            )
        logon = data.get("logonData") or {}
        if logon.get("cupcake"):
            self.cookies["blueboxvalues"] = logon["cupcake"]
        if logon.get("gateKeeperCookie"):
            self.cookies["gatekeeper"] = logon["gateKeeperCookie"]
        self.bluebox = logon.get("cupcake") or None
        self.gatekeeper = logon.get("gateKeeperCookie") or None
        self.raw_token = (logon.get("jsonWebToken") or {}).get("rawToken") or ""
        self.cookies["device-id"] = self.device_id
        self.cookies["instance-id"] = self.instance_id
        need_2fa = logon.get("statusCode", 0) != 0
        reauth = logon.get("reauth")
        if need_2fa:
            if not reauth:
                raise ProviderError("AMEX: login failed, wrong password?")
            trusted = self._second_factor(reauth)
        else:
            trusted = True
        if trusted and cfg.get("trust", True):
            self.ctx.state["device_id"] = self.device_id
            self.ctx.state["instance_id"] = self.instance_id

    def _json_post(self, url: str, body: Any, what: str) -> Json:
        resp = self.web(
            "POST",
            url,
            json=body,
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "Accept": "application/json",
            },
        )
        if resp.status_code != 200:
            raise ProviderError(f"AMEX: {what} failed ({http_status(resp)}).")
        result: Json = json_of(resp)
        return result

    def _second_factor(self, reauth: Json) -> bool:
        token = reauth.get("assessmentToken", "")
        meta = {
            "applicationId": reauth.get("applicationId"),
            "authenticationActionId": reauth.get("actionId"),
            "locale": "de-DE",
        }
        data = self._json_post(
            URL_CHALLENGES,
            {"assessmentToken": token, "meta": meta, "userJourneyIdentifier": JOURNEY},
            "Querying 2FA methods",
        )
        by_cat = {q.get("category"): q for q in data.get("challengeQuestions") or []}
        question = None
        for ch in self.ctx.cfg.get("otp_order", "ES").upper():
            q = by_cat.get({"E": "OTP_EMAIL", "S": "OTP_SMS"}.get(ch, ""))
            if q:
                question = q
                break
        if question is None:
            raise ProviderError(
                f"AMEX: no matching OTP method (otp_order={self.ctx.cfg.get('otp_order')}, "
                f"offered: {', '.join(map(str, by_cat)) or 'none'})."
            )
        option = question["challengeOptions"][0]
        delivery = self._json_post(
            URL_DELIVERY,
            {
                "locale": "de-DE",
                "otpDeliveryRequest": {
                    "deliveryMethod": question["category"].replace("OTP_", ""),
                    "encryptedValue": option["encryptedValue"],
                },
                "userJourneyIdentifier": JOURNEY,
            },
            "Requesting second factor",
        )
        channel = delivery["encryptedChannelValue"]
        masked = option.get("maskedValue")
        for _ in range(MAX_CODE_TRIES):
            otp = self.ctx.prompter.ask_code(
                "AMEX: enter the verification code"
                + (f" (sent to {masked})" if masked else "")
                + ".",
                None,
            )
            ans = self._json_post(
                URL_ANSWER,
                {
                    "assessmentToken": token,
                    "challengeAnswers": [{"encryptedValue": channel, "type": "OTP", "value": otp}],
                    "userJourneyIdentifier": JOURNEY,
                },
                "Validating second factor",
            )
            if not ans.get("pendingChallenges"):
                break
        else:
            raise ProviderError("AMEX: verification code repeatedly rejected.")
        now = datetime.now()
        form = {
            "request_type": "login",
            "Face": "de_DE",
            "Logon": "Logon",
            "version": "4",
            "mfaId": reauth.get("mfaId", ""),
            "b_hour": now.hour,
            "b_minute": now.minute,
            "b_second": now.second,
            "b_dayNumber": now.day,
            "b_month": now.month - 1,
            "b_year": now.year,
            "b_timeZone": int(
                (now.astimezone().utcoffset() or datetime.now() - datetime.now()).total_seconds()
                // 3600
            ),
        }
        resp = self.web("POST", URL_FINAL_LOGIN, data=form, headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise ProviderError(f"AMEX: final login failed ({http_status(resp)}).")
        if json_of(resp).get("statusCode", 0) != 0:
            raise ProviderError("AMEX: login not completed after second factor.")
        if self.ctx.cfg.get("trust", True):
            trust = self.web(
                "POST",
                URL_TRUST,
                content=json.dumps(
                    [{"locale": "de-DE", "trust": True, "deviceName": "OnlineBanking"}]
                ),
                headers={
                    "Content-Type": "application/json; charset=UTF-8",
                    "Accept": "application/json",
                },
            )
            if trust.status_code != 200:
                self.ctx.prompter.info(
                    f"AMEX: device could not be saved as trusted ({http_status(trust)}); the next run needs 2FA again."
                )
                return False
        return True

    def resolve_cards(self) -> dict[str, Json]:
        cards = {k: _card_entry(v) for k, v in (self.ctx.state.get("cards") or {}).items()}
        cards.update({k: _card_entry(v) for k, v in (self.ctx.cfg.get("cards") or {}).items()})
        resp = self.web("GET", URL_ACTIVITY, headers={"Accept": "text/html"})
        if resp.status_code != 200:
            raise ProviderError(f"AMEX: session setup failed ({http_status(resp)}).")
        if not self.ctx.cfg.get("cards"):
            state = extract_initial_state(resp.text)
            found = cards_from_state(state) if state else {}
            if found:
                self.ctx.state["cards"] = found
                cards = found
        if not cards:
            raise ProviderError(
                "AMEX: no card tokens known. Upstream obtains them by executing the web page's JavaScript "
                "(not ported). Enter the tokens by hand: see docs/banks.md (amex.cards)."
            )
        return cards

    def web_api_headers(self, token: str) -> dict[str, str]:
        return {
            "account_token": token,
            "account_tokens": token,
            "Correlation_id": f"MYCA-{uuid.uuid4()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": "https://global.americanexpress.com/activity/recent",
        }

    def pending(self, token: str) -> list[Json]:
        now = datetime.now().astimezone()
        body = {
            "sortedIndex": 0,
            "localTime": now.strftime("%m-%d-%YT%I:%M:%S %p %Z"),
            "timeZone": now.tzname() or "UTC",
            "timestampInMilli": str(int(now.timestamp() * 1000)),
            "timeZoneOffsetInMilli": str(_utc_offset_s() * 1000),
            "pendingChargeEnabled": True,
            "cmlEnabled": False,
            "payWithPointsEnabled": False,
            "pushEnabled": False,
            "goodsSvcOfferEnabled": False,
            "payYourWayEnabled": False,
        }
        resp = self.mobile("POST", URL_TIMELINE, token, json=body)
        if resp.status_code != 200:
            raise ProviderError(f"AMEX: fetching reservations failed ({http_status(resp)}).")
        timeline = json_of(resp).get("timeline") or {}
        tmap = timeline.get("transactionMap") or {}
        out = []
        for item in timeline.get("timelineItems") or []:
            for sub in item.get("subItems") or []:
                if sub.get("type") == "pendingTransaction" and sub.get("id") in tmap:
                    out.append(tmap[sub["id"]])
        return out

    def booked(self, token: str, since: date | None) -> list[Json]:
        resp = self.web("GET", URL_PERIODS, headers=self.web_api_headers(token))
        if resp.status_code != 200:
            raise ProviderError(f"AMEX: fetching billing periods failed ({http_status(resp)}).")
        out: list[Json] = []
        for period in json_of(resp):
            end = period["statement_end_date"]
            end_day = _parse_day(end)
            if since is not None and end_day is not None and end_day < since:
                break
            offset = 0
            for _ in range(MAX_OFFSET_PAGES):
                r = self.mobile(
                    "GET", f"{URL_TRANSACTIONS}{end}&offset={offset}&sort=NEWEST", token
                )
                if r.status_code != 200:
                    raise ProviderError(
                        f"AMEX: fetching bookings up to {end} failed ({http_status(r)})."
                    )
                txs = (json_of(r).get("data") or {}).get("transactions") or []
                if not txs:
                    break
                out.extend(txs)
                offset += len(txs)
        return out

    def logout(self) -> None:
        with contextlib.suppress(httpx.HTTPError):
            self.web("GET", URL_LOGOUT, headers={"Accept": "application/json"})


def _parse_day(text: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(
                str(text)[: 10 if "-" in str(text) or "." in str(text) else 8], fmt
            ).date()
        except ValueError:
            continue
    return None


def _supp_index(t: Json) -> int:
    try:
        return int(str(t.get("suppIndex") or 0))
    except ValueError:
        return 0


def parse_transaction(t: Json, pending: bool) -> Txn:
    charge = str((t.get("chargeDate") or {}).get("rawValue", ""))
    day = _parse_day(charge)
    desc = t.get("description") or [""]
    ext = t.get("extendedTransactionDetails") or {}
    raw = (t.get("amount") or {}).get("rawValue", 0)
    return Txn(
        id=str(t.get("transactionId") or t.get("transactionReference") or ""),
        booking_date=day.isoformat() if day else "",
        value_date=day.isoformat() if day else "",
        amount=fmt_amount(Decimal(str(raw)), negate=True),
        currency="EUR",
        status="pending" if pending else "booked",
        counterparty=ext.get("merchantName") or "",
        description=re.sub(r" +", " ", desc[0] if desc else ""),
    )


INFO = ProviderInfo(
    name="amex",
    label="American Express (DE)",
    defaults={"enabled": False, "user": "", "password": "", "otp_order": "ES", "state": {}},
    secret_keys=frozenset({"user", "password", "cards"}),
    login="Username + password, then a one-time code by e-mail or SMS.",
)


def fetch(ctx: Context) -> list[AccountData]:
    with ctx.client(http2=True) as client:
        amex = Amex(ctx, client)
        try:
            amex.login()
            cards = amex.resolve_cards()
            groups: dict[str, list[tuple[str, Json]]] = {}
            for number, entry in sorted(cards.items()):
                groups.setdefault(entry.get("main_token") or entry["token"], []).append(
                    (number, entry)
                )
            result = []
            for token, members in groups.items():
                slugs = {n: f"card-{re.sub(r'[^0-9]', '', n)[-5:] or n}" for n, _ in members}
                sinces = [ctx.since_for(sl) for sl in slugs.values()]
                since = None if None in sinces else min(d for d in sinces if d)
                raw = [(t, True) for t in amex.pending(token)]
                raw += [(t, False) for t in amex.booked(token, since)]
                by_supp: dict[int, list[Txn]] = {}
                for t, pend in raw:
                    by_supp.setdefault(_supp_index(t), []).append(parse_transaction(t, pend))
                main = next((n for n, e in members if "main_token" not in e), members[0][0])
                per_card = {
                    number: by_supp.pop(
                        int(entry.get("supp_index") or 0) if "main_token" in entry else 0, []
                    )
                    for number, entry in members
                }
                for rest in by_supp.values():
                    per_card[main] += rest
                result += [
                    AccountData(slugs[n], f"AMEX card {slugs[n][5:]}", per_card[n])
                    for n, _ in members
                ]
            return result
        finally:
            amex.logout()
