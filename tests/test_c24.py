import json
from datetime import date

import httpx
import pytest
import respx

from bankfetch.errors import ProviderError
from bankfetch.providers import c24
from tests.helpers import make_ctx

A = c24.API


def txn(i, d, amount, number="111", prelim=False, **kw):
    return {
        "id": i,
        "type": "SEPA_CREDIT_TRANSFER",
        "preliminary": prelim,
        "amount": amount,
        "date": d,
        "sortDate": d,
        "account_number": number,
        "counterpart": " Max Muster ",
        "data": [
            {"title": "Verwendungszweck", "content": "Miete"},
            {"title": "Buchungsdatum", "content": "09.03.2026"},
        ],
        **kw,
    }


def login_mocks(rotate=False):
    respx.get(A + c24.P_QR_GENERATE).mock(return_value=httpx.Response(200, json={"qrtoken": "QR1"}))
    statuses = [httpx.Response(200, json={"qrtoken": "QR1"})]
    if rotate:
        statuses.append(httpx.Response(200, json={"qrtoken": "QR2"}))
    statuses.append(
        httpx.Response(200, json={"qrtoken": "QR2" if rotate else "QR1", "web_login_uuid": "WL"})
    )
    respx.post(A + c24.P_QR_STATUS).mock(side_effect=statuses)
    done = respx.post(A + c24.P_COMPLETE).mock(
        return_value=httpx.Response(200, json={"access_token": "ACC", "refresh_token": "REF"})
    )
    respx.get(A + c24.P_ME).mock(return_value=httpx.Response(200, json={}))
    return done


def data_mocks(pages=None, int_numbers=False):
    respx.get(A + c24.P_ACCOUNTS).mock(
        return_value=httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "account_number": "111",
                        "iban": "DE00 0000 0000 0000 0012 34",
                        "name": "Giro",
                        "state": "active",
                    },
                    {"account_number": "999", "iban": "DE99", "state": "closed"},
                ],
                "pockets": [
                    {
                        "pocket_number": "P1",
                        "custom_details": {"name": "Rücklagen"},
                        "state": "active",
                    }
                ],
            },
        )
    )
    respx.get(A + c24.P_POCKETS).mock(
        return_value=httpx.Response(
            200,
            json={
                "pockets": [
                    {"pocket_number": "P1", "state": "active"},
                    {
                        "pocket_number": "P2",
                        "personalization": {"name": "Urlaub"},
                        "date_of_closure": "2026-01-01",
                    },
                ]
            },
        )
    )
    seen = []

    def search(request):
        body = json.loads(request.content)
        seen.append(body)
        num = body["criteria"]["account_numbers"][0]
        off = body["pagination"]["offset"]
        if num == "111" and int_numbers:
            return httpx.Response(
                200,
                json={
                    "transactions": [txn("a", "2026-03-10", "-1", number=111)],
                    "pagination": {"more": False},
                },
            )
        if num == "111":
            if off == 0:
                return httpx.Response(
                    200,
                    json={
                        "transactions": [
                            txn("a", "2026-03-10T09:13:47+01:00", "-12.34"),
                            txn("b", "2026-03-09", "1.000,50", prelim=True),
                        ],
                        "pagination": {"more": True},
                    },
                )
            return httpx.Response(
                200,
                json={"transactions": [txn("c", "2020-01-01", "5")], "pagination": {"more": False}},
            )
        return httpx.Response(
            200,
            json={
                "transactions": [txn("p", "2026-02-01", "50", number="P1")],
                "pagination": {"more": False},
            },
        )

    respx.post(A + c24.P_SEARCH).mock(side_effect=search)
    return seen


@respx.mock
def test_full_flow_accounts_paging_parsing():
    done = login_mocks(rotate=True)
    seen = data_mocks()
    ctx, p = make_ctx({}, codes=["123456"])
    accts = c24.fetch(ctx)
    assert p.qrs == ["QR1", "QR2"]
    assert json.loads(done.calls[0].request.content) == {
        "web_login_pin": "123456",
        "qrtoken": "QR2",
        "web_login_uuid": "WL",
    }
    assert [a.slug for a in accts] == ["giro-1234", "pocket-ruecklagen"]
    t = {x.id: x for x in accts[0].txns}
    assert set(t) == {"a", "b", "c"}
    assert t["a"].amount == "-12.34" and t["a"].booking_date == "2026-03-09"
    assert (
        t["b"].status == "pending"
        and t["b"].amount == "1000.50"
        and t["b"].booking_date == "2026-03-09"
    )
    assert t["a"].counterparty == "Max Muster" and t["a"].description == "Miete"
    assert [s["pagination"]["offset"] for s in seen[:2]] == [0, 30]
    assert accts[1].txns[0].id == "p"
    last = [c.request for c in respx.calls if str(c.request.url).endswith(c24.P_SEARCH)][0]
    assert last.headers["authorization"] == "Bearer ACC" and last.headers["origin"] == c24.ORIGIN
    assert last.headers["x-c24-guid"] == last.headers["x-c24-tracingsession"]


@respx.mock
def test_since_stops_paging():
    login_mocks()
    seen = data_mocks()
    ctx, _ = make_ctx({}, codes=["123456"], since=date(2026, 3, 20))
    accts = c24.fetch(ctx)
    giro_calls = [s for s in seen if s["criteria"]["account_numbers"] == ["111"]]
    assert len(giro_calls) == 1 and len(accts[0].txns) == 2


@respx.mock
def test_rejected_code():
    login_mocks()
    respx.post(A + c24.P_COMPLETE).mock(return_value=httpx.Response(403))
    ctx, _ = make_ctx({}, codes=["123456"])
    with pytest.raises(ProviderError, match="rejected"):
        c24.fetch(ctx)


@respx.mock
def test_qr_expiry_regenerates_then_gives_up():
    respx.get(A + c24.P_QR_GENERATE).mock(return_value=httpx.Response(200, json={"qrtoken": "Q"}))
    respx.post(A + c24.P_QR_STATUS).mock(return_value=httpx.Response(200, json={"qrtoken": "Q"}))
    ctx, p = make_ctx({})
    with pytest.raises(ProviderError, match="too often"):
        c24.fetch(ctx)
    assert len(p.qrs) == c24.MAX_QR


@respx.mock
def test_token_refresh_on_401():
    login_mocks()
    respx.get(A + c24.P_ACCOUNTS).mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json={"accounts": [], "pockets": []})]
    )
    respx.get(A + c24.P_POCKETS).mock(return_value=httpx.Response(200, json={"pockets": []}))
    respx.post(A + c24.P_REFRESH).mock(
        return_value=httpx.Response(200, json={"access_token": "ACC2"})
    )
    ctx, _ = make_ctx({}, codes=["123456"])
    assert c24.fetch(ctx) == []
    assert respx.calls[-1].request.headers.get("authorization") == "Bearer ACC2"


def test_amount_formats():
    assert c24._amount("-1222.01") == "-1222.01"
    assert c24._amount("7,09 €") == "7.09"
    assert c24._amount("1.234,56") == "1234.56"
    assert c24._amount(5) == "5"


@respx.mock
def test_integer_account_number_in_response_is_kept():
    login_mocks()
    data_mocks(int_numbers=True)
    ctx, _ = make_ctx({}, codes=["123456"])
    assert [t.id for t in c24.fetch(ctx)[0].txns] == ["a"]
