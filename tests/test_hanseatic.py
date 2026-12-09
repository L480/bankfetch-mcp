import base64
import json
from decimal import Decimal

import httpx
import pytest
import respx

from bankfetch.errors import ProviderError
from bankfetch.providers import hanseatic
from tests.helpers import make_ctx

BASE = "https://api.example.invalid"
HTML = (
    'window.cfg={BASIC_AUTH:"Basic QkFTSUM=",NORTHLAYER_BASE_URL:"'
    + BASE
    + '",NORTHLAYER_CLIENT_KEY:"ckey",NORTHLAYER_CLIENT_SECRET:"csecret"};'
)


def jwt(claims):
    enc = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{enc}.s"


def tx(i, date, amount, booked=True, **kw):
    return {
        "transactionId": i,
        "date": date,
        "transactionDate": date,
        "amount": amount,
        "currencyCode": 978,
        "booked": booked,
        "creditDebitKey": "KARTEN-UMS.",
        "description": f"Shop {i}",
        "merchantName": "Shop",
        "merchantData": {"category": "Shopping"},
        "foreignAmount": "14,50 USD",
        **kw,
    }


def setup_common(mock, login_status=200, login_json=None):
    mock.get(hanseatic.SIGN_IN_URL).mock(return_value=httpx.Response(200, text=HTML))
    return mock


def accounts_route(mock):
    mock.get(f"{BASE}{hanseatic.ACCOUNTS}").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"customerNumber": "CUST1", "accountNumber": "9999991234"},
                {"customerNumber": "OTHER", "accountNumber": "1111111111"},
            ],
        )
    )


CFG = {"login_id": "CUST1", "password": "pw-fake"}


@respx.mock
def test_login_direct_paging_and_parse():
    setup_common(respx)
    seen = []

    def token(request):
        seen.append(request.content.decode())
        if "client_credentials" in seen[-1]:
            return httpx.Response(200, json={"access_token": "generic"})
        return httpx.Response(200, json={"access_token": "usertok", "token_type": "Bearer"})

    respx.post(f"{BASE}/token").mock(side_effect=token)
    accounts_route(respx)
    pages = {
        "1": {
            "transactions": [tx(1, "05.03.2026", 12.5), tx("", "04.03.2026", -3.1, booked=False)],
            "more": True,
        },
        "2": {"transactions": [tx(3, "01.01.2026", -0.1)], "more": False, "moreWithSCA": False},
    }
    respx.get(url__startswith=f"{BASE}{hanseatic.TRANSACTIONS}9999991234").mock(
        side_effect=lambda r: httpx.Response(200, text=json.dumps(pages[r.url.params["page"]]))
    )
    ctx, _ = make_ctx(CFG)
    accts = hanseatic.fetch(ctx)
    assert [a.slug for a in accts] == ["credit-card-1234"]
    t = accts[0].txns
    assert [x.id for x in t] == ["1", "", "3"]
    assert t[0].amount == "12.5" and t[0].booking_date == "2026-03-05" and t[0].currency == "EUR"
    assert t[1].status == "pending"
    assert t[0].original_amount == "14.50" and t[0].original_currency == "USD"
    assert t[2].amount == "-0.1"
    assert any("grant_type=hbSCACustomPassword" in s and "password=pw-fake" in s for s in seen)
    assert ctx.state == {}


@respx.mock
def test_app_approval_branch_stores_devicetoken():
    setup_common(respx)
    calls = {"pw": 0}

    def token(request):
        body = request.content.decode()
        if "client_credentials" in body:
            return httpx.Response(200, json={"access_token": "generic"})
        calls["pw"] += 1
        if calls["pw"] == 1:
            return httpx.Response(200, json={"id_token": jwt({"sca_id": "SCA1"})})
        assert request.headers["devicetoken"] == "DEV-TOKEN"
        return httpx.Response(200, json={"access_token": "usertok"})

    respx.post(f"{BASE}/token").mock(side_effect=token)
    respx.get(f"{BASE}{hanseatic.SCA_CUSTOMER}CUST1/status/SCA1").mock(
        side_effect=[
            httpx.Response(200, json={"status": "open", "scaType": "APP"}),
            httpx.Response(200, json={"status": "accepted"}),
            httpx.Response(
                200, json={"status": "complete", "resultData": {"DEVICETOKEN": "DEV-TOKEN"}}
            ),
        ]
    )
    accounts_route(respx)
    respx.get(url__startswith=f"{BASE}{hanseatic.TRANSACTIONS}").mock(
        return_value=httpx.Response(200, json={"transactions": [], "more": False})
    )
    ctx, p = make_ctx(CFG)
    hanseatic.fetch(ctx)
    assert ctx.state["devicetoken"] == "DEV-TOKEN"
    assert any("app" in m for m in p.messages)


@respx.mock
def test_sms_branch_sends_otp():
    setup_common(respx)
    bodies = []

    def token(request):
        body = request.content.decode()
        bodies.append(body)
        if "client_credentials" in body:
            return httpx.Response(200, json={"access_token": "generic"})
        if "otp=" in body:
            return httpx.Response(200, json={"access_token": "usertok"})
        return httpx.Response(200, json={"id_token": jwt({"sca_id": "SCA2"})})

    respx.post(f"{BASE}/token").mock(side_effect=token)
    respx.get(f"{BASE}{hanseatic.SCA_CUSTOMER}CUST1/status/SCA2").mock(
        return_value=httpx.Response(200, json={"status": "open", "scaType": "SMS"})
    )
    accounts_route(respx)
    respx.get(url__startswith=f"{BASE}{hanseatic.TRANSACTIONS}").mock(
        return_value=httpx.Response(200, json={"transactions": [], "more": False})
    )
    ctx, _ = make_ctx(CFG, codes=["123456"])
    hanseatic.fetch(ctx)
    assert "otp=123456" in bodies[-1] and "scaId=SCA2" in bodies[-1]


@respx.mock
def test_more_with_sca_reapproval_restarts():
    setup_common(respx)
    respx.post(f"{BASE}/token").mock(return_value=httpx.Response(200, json={"access_token": "t"}))
    accounts_route(respx)
    state = {"sca": False}

    def txs(request):
        if not state["sca"]:
            return httpx.Response(
                200,
                json={"transactions": [tx(1, "05.03.2026", 1)], "more": False, "moreWithSCA": True},
            )
        page = request.url.params["page"]
        if page == "1":
            return httpx.Response(
                200, json={"transactions": [tx(1, "05.03.2026", 1)], "more": True}
            )
        return httpx.Response(200, json={"transactions": [tx(2, "01.01.2020", 2)], "more": False})

    respx.get(url__startswith=f"{BASE}{hanseatic.TRANSACTIONS}").mock(side_effect=txs)
    respx.post(f"{BASE}{hanseatic.SCA_SESSION}").mock(
        return_value=httpx.Response(200, json={"scaType": "SMS", "scaUniqueId": "U1"})
    )

    def put(request):
        assert json.loads(request.content) == {"otp": "424242"}
        state["sca"] = True
        return httpx.Response(200, json={"status": "complete", "resultCode": 200})

    respx.put(f"{BASE}{hanseatic.SCA_STATUS}U1").mock(side_effect=put)
    ctx, _ = make_ctx(CFG, codes=["424242"])
    txns = hanseatic.fetch(ctx)[0].txns
    assert [t.id for t in txns] == ["1", "2"]


@respx.mock
def test_history_sca_failure_keeps_recent():
    setup_common(respx)
    respx.post(f"{BASE}/token").mock(return_value=httpx.Response(200, json={"access_token": "t"}))
    accounts_route(respx)
    respx.get(url__startswith=f"{BASE}{hanseatic.TRANSACTIONS}").mock(
        return_value=httpx.Response(
            200,
            json={"transactions": [tx(1, "05.03.2026", 1)], "more": False, "moreWithSCA": True},
        )
    )
    respx.post(f"{BASE}{hanseatic.SCA_SESSION}").mock(return_value=httpx.Response(500, json={}))
    ctx, _ = make_ctx(CFG)
    assert [t.id for t in hanseatic.fetch(ctx)[0].txns] == ["1"]


@respx.mock
def test_since_stops_paging_without_sca():
    from datetime import date

    setup_common(respx)
    respx.post(f"{BASE}/token").mock(return_value=httpx.Response(200, json={"access_token": "t"}))
    accounts_route(respx)
    route = respx.get(url__startswith=f"{BASE}{hanseatic.TRANSACTIONS}").mock(
        return_value=httpx.Response(
            200,
            json={
                "transactions": [tx(1, "05.03.2026", 1), tx(2, "01.02.2026", 1)],
                "more": True,
                "moreWithSCA": True,
            },
        )
    )
    ctx, _ = make_ctx(CFG, since=date(2026, 2, 15))
    assert len(hanseatic.fetch(ctx)[0].txns) == 2
    assert route.call_count == 1


@respx.mock
def test_login_rejected_is_provider_error_without_secrets():
    setup_common(respx)
    respx.post(f"{BASE}/token").mock(
        side_effect=[httpx.Response(200, json={"access_token": "g"}), httpx.Response(401, json={})]
    )
    ctx, _ = make_ctx(CFG)
    with pytest.raises(ProviderError) as e:
        hanseatic.fetch(ctx)
    assert "pw-fake" not in str(e.value) and "401" in str(e.value)


def test_missing_credentials():
    ctx, _ = make_ctx({})
    with pytest.raises(ProviderError):
        hanseatic.fetch(ctx)


def test_parse_decimal_precision():
    t = hanseatic.parse_transaction(
        {"amount": Decimal("0.30000000000000004"), "date": "01.01.2026"}
    )
    assert t.amount == "0.30000000000000004"


@respx.mock
def test_non_https_base_url_is_rejected_before_any_token_request():
    respx.get(hanseatic.SIGN_IN_URL).mock(
        return_value=httpx.Response(200, text=HTML.replace(BASE, "http://api.example.invalid"))
    )
    token = respx.post(url__regex=r".*/token").mock(return_value=httpx.Response(200, json={}))
    ctx, _ = make_ctx(CFG)
    with pytest.raises(ProviderError, match="unexpected API base URL") as exc:
        hanseatic.fetch(ctx)
    assert "api.example.invalid" not in str(exc.value) and not token.called
