# Skeleton for a new bank: copy to <name>.py, rename INFO.name, replace the placeholder endpoints.
from decimal import Decimal

import httpx

from ..errors import ProviderError
from ..http import http_status
from ..model import AccountData, Txn, fmt_amount, slugify
from .base import Context, ProviderInfo, json_of

BASE = "https://bank.example"  # UNVERIFIED: placeholder, not a real API
P_LOGIN = "/api/login"
P_CODE = "/api/login/code"
P_APPROVAL = "/api/login/approval"
P_ACCOUNTS = "/api/accounts"
P_TRANSACTIONS = "/api/accounts/{id}/transactions"

INFO = ProviderInfo(
    name="example",
    label="Example Bank",
    defaults={"enabled": False, "user": "", "password": ""},
    secret_keys=frozenset({"user", "password"}),
    login="User + password, then a 6-digit SMS code or an approval in the bank app.",
)


def _check(resp: httpx.Response, what: str) -> None:
    if resp.status_code != 200:
        raise ProviderError(f"{what} failed ({http_status(resp)}).")


def fetch(ctx: Context) -> list[AccountData]:
    user, password = ctx.cfg.get("user", ""), ctx.cfg.get("password", "")
    if not user or not password:
        raise ProviderError("Example Bank: user/password missing (bankfetch config set).")
    with ctx.client() as c:
        resp = c.post(BASE + P_LOGIN, json={"user": user, "password": password})
        _check(resp, "Login")
        second_factor = json_of(resp).get("second_factor")

        if second_factor == "sms":
            code = ctx.prompter.ask_code("Example Bank: enter the SMS code.", digits=6)
            resp = c.post(BASE + P_CODE, json={"code": code})
            _check(resp, "Code check")
        elif second_factor == "app":
            ctx.prompter.info("Example Bank: approve the login in the bank app.")
            ctx.wait_for(
                lambda: json_of(c.get(BASE + P_APPROVAL)).get("status") == "approved",
                "app approval",
                interval=2,
            )

        resp = c.get(BASE + P_ACCOUNTS)
        _check(resp, "Account list")
        result: list[AccountData] = []
        for acct in json_of(resp)["accounts"]:
            slug = slugify(acct["name"])
            since = ctx.since_for(slug)
            params = {"from": since.isoformat()} if since else {}
            resp = c.get(BASE + P_TRANSACTIONS.format(id=acct["id"]), params=params)
            _check(resp, "Transactions")
            txns = [_parse(item) for item in json_of(resp)["transactions"]]
            result.append(AccountData(slug, acct["name"], txns))
    return result


def _parse(item: dict[str, object]) -> Txn:
    return Txn(
        id=str(item["id"]),
        booking_date=str(item["date"]),
        amount=fmt_amount(Decimal(str(item["amount"]))),
        currency=str(item.get("currency") or "EUR"),
        status="pending" if item.get("pending") else "booked",
        counterparty=str(item.get("merchant") or ""),
        description=str(item.get("text") or ""),
    )
