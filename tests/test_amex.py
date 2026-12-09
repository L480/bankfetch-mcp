import json
from datetime import date

import httpx
import pytest
import respx

from bankfetch.errors import ProviderError
from bankfetch.providers import amex
from tests.helpers import make_ctx

CFG = {"user": "user@example.invalid", "password": "pw-fake", "otp_order": "ES"}
TOKEN = "card-token-1"
LOGIN_OK = {
    "status": {"success": True},
    "logonData": {
        "statusCode": 0,
        "cupcake": "CUP",
        "gateKeeperCookie": "GK",
        "jsonWebToken": {"rawToken": "RAW"},
    },
}
LOGIN_2FA = {
    "status": {"success": True},
    "logonData": {
        "statusCode": 1,
        "cupcake": "CUP",
        "gateKeeperCookie": "GK",
        "jsonWebToken": {"rawToken": "RAW"},
        "reauth": {
            "assessmentToken": "ASS",
            "applicationId": "APP",
            "actionId": "ACT",
            "mfaId": "MFA",
        },
    },
}
PERIODS = [
    {"statement_start_date": "2026-02-02", "statement_end_date": "2026-03-01"},
    {"statement_start_date": "2026-01-02", "statement_end_date": "2026-02-01"},
]


def tx(i, ymd, raw, desc="SHOP  A"):
    return {
        "transactionId": i,
        "description": [desc],
        "chargeDate": {"rawValue": ymd},
        "amount": {"rawValue": raw},
        "extendedTransactionDetails": {"merchantName": "Shop A"},
    }


def mock_session(mock, login, state=None):
    mock.post(amex.URL_LOGIN).mock(
        return_value=httpx.Response(200, json=login, headers={"Set-Cookie": "sess=S1; Path=/"})
    )
    mock.get(amex.URL_ACTIVITY).mock(return_value=httpx.Response(200, text="<html></html>"))
    mock.get(amex.URL_LOGOUT).mock(return_value=httpx.Response(200, json={}))
    timeline = {
        "timeline": {
            "transactionMap": {"p1": tx("", 20260305, 9.99, "Pending")},
            "timelineItems": [
                {
                    "subItems": [
                        {"type": "pendingTransaction", "id": "p1"},
                        {"type": "x", "id": "p1"},
                    ]
                }
            ],
        }
    }
    mock.post(amex.URL_TIMELINE).mock(return_value=httpx.Response(200, json=timeline))
    mock.get(amex.URL_PERIODS).mock(return_value=httpx.Response(200, json=PERIODS))

    def txs(request):
        end = request.url.params["endDate"]
        off = int(request.url.params["offset"])
        data = {
            ("2026-03-01", 0): [tx("T1", 20260220, 12.5), tx("T2", 20260210, -100)],
            ("2026-02-01", 0): [tx("T3", 20260115, 1)],
        }.get((end, off), [])
        return httpx.Response(200, json={"data": {"transactions": data}})

    mock.get(url__startswith=amex.URL_TRANSACTIONS).mock(side_effect=txs)


def cfg(**extra):
    return {**CFG, "cards": {"12345": TOKEN}, **extra}


@respx.mock
def test_login_no_2fa_trusted_device_and_parsing():
    mock_session(respx, LOGIN_OK)
    state = {"device_id": "0123456789abcdef", "instance_id": "inst-1"}
    ctx, _ = make_ctx(cfg(), state)
    accts = amex.fetch(ctx)
    assert [a.slug for a in accts] == ["card-12345"]
    t = {x.id: x for x in accts[0].txns}
    assert t["T1"].amount == "-12.5" and t["T2"].amount == "100"
    assert t["T1"].booking_date == "2026-02-20" and t["T1"].counterparty == "Shop A"
    assert t["T1"].description == "SHOP A"
    assert [x for x in accts[0].txns if x.status == "pending"][0].amount == "-9.99"
    assert len(accts[0].txns) == 4
    login_req = respx.calls[0].request
    assert login_req.headers["x-axp-device-id"] == "0123456789abcdef"
    assert login_req.headers["x-axp-instance-id"] == "inst-1"
    assert login_req.headers["x-axp-app-id"] == amex.APP_ID
    mobile = [
        c.request for c in respx.calls if str(c.request.url).startswith(amex.URL_TRANSACTIONS)
    ][0]
    assert mobile.headers["x-axp-account-token"] == TOKEN
    assert mobile.headers["authorization"] == "AMAT RAW"
    assert "blueboxvalues=CUP" in mobile.headers["cookie"] and "sess=S1" in mobile.headers["cookie"]
    assert ctx.state["device_id"] == "0123456789abcdef"
    assert respx.calls[-1].request.url == amex.URL_LOGOUT


@respx.mock
def test_since_skips_old_periods():
    mock_session(respx, LOGIN_OK)
    ctx, _ = make_ctx(cfg(), since=date(2026, 2, 15))
    ids = {t.id for t in amex.fetch(ctx)[0].txns}
    assert "T3" not in ids and "T1" in ids


@respx.mock
def test_2fa_email_branch_and_trust_persisted():
    mock_session(respx, LOGIN_2FA)
    respx.post(amex.URL_CHALLENGES).mock(
        return_value=httpx.Response(
            200,
            json={
                "challengeQuestions": [
                    {
                        "category": "OTP_SMS",
                        "challengeOptions": [{"encryptedValue": "ENC-S", "maskedValue": "***99"}],
                    },
                    {
                        "category": "OTP_EMAIL",
                        "challengeOptions": [{"encryptedValue": "ENC-E", "maskedValue": "m***@x"}],
                    },
                ]
            },
        )
    )
    delivered = []
    respx.post(amex.URL_DELIVERY).mock(
        side_effect=lambda r: (
            delivered.append(json.loads(r.content)),
            httpx.Response(200, json={"encryptedChannelValue": "CHAN"}),
        )[1]
    )
    answers = []
    respx.post(amex.URL_ANSWER).mock(
        side_effect=lambda r: (answers.append(json.loads(r.content)), httpx.Response(200, json={}))[
            1
        ]
    )
    final = respx.post(amex.URL_FINAL_LOGIN).mock(
        return_value=httpx.Response(200, json={"statusCode": 0})
    )
    trust = respx.post(amex.URL_TRUST).mock(return_value=httpx.Response(200, json={}))
    ctx, p = make_ctx(cfg(), codes=["654321"])
    amex.fetch(ctx)
    assert delivered[0]["otpDeliveryRequest"] == {
        "deliveryMethod": "EMAIL",
        "encryptedValue": "ENC-E",
    }
    assert answers[0]["challengeAnswers"][0] == {
        "encryptedValue": "CHAN",
        "type": "OTP",
        "value": "654321",
    }
    assert b"mfaId=MFA" in final.calls[0].request.content
    assert trust.called
    assert len(ctx.state["device_id"]) == 16 and ctx.state["instance_id"]
    assert any("m***@x" in m for m in p.messages)


@respx.mock
def test_otp_order_sms_first():
    mock_session(respx, LOGIN_2FA)
    respx.post(amex.URL_CHALLENGES).mock(
        return_value=httpx.Response(
            200,
            json={
                "challengeQuestions": [
                    {"category": "OTP_EMAIL", "challengeOptions": [{"encryptedValue": "ENC-E"}]},
                    {"category": "OTP_SMS", "challengeOptions": [{"encryptedValue": "ENC-S"}]},
                ]
            },
        )
    )
    delivered = []
    respx.post(amex.URL_DELIVERY).mock(
        side_effect=lambda r: (
            delivered.append(json.loads(r.content)),
            httpx.Response(200, json={"encryptedChannelValue": "C"}),
        )[1]
    )
    respx.post(amex.URL_ANSWER).mock(return_value=httpx.Response(200, json={}))
    respx.post(amex.URL_FINAL_LOGIN).mock(return_value=httpx.Response(200, json={"statusCode": 0}))
    respx.post(amex.URL_TRUST).mock(return_value=httpx.Response(500))
    ctx, p = make_ctx(cfg(otp_order="SE"), codes=["111111"])
    amex.fetch(ctx)
    assert delivered[0]["otpDeliveryRequest"]["deliveryMethod"] == "SMS"
    assert "device_id" not in ctx.state


@respx.mock
def test_login_errors():
    respx.post(amex.URL_LOGIN).mock(
        return_value=httpx.Response(
            200, json={"status": {"success": False, "reportingCode": "LOGON1001"}}
        )
    )
    respx.get(amex.URL_LOGOUT).mock(return_value=httpx.Response(200))
    ctx, _ = make_ctx(cfg())
    with pytest.raises(ProviderError, match="wrong username"):
        amex.fetch(ctx)
    respx.post(amex.URL_LOGIN).mock(return_value=httpx.Response(403))
    with pytest.raises(ProviderError, match="403"):
        amex.fetch(make_ctx(cfg())[0])


@respx.mock
def test_missing_cards_gives_clear_error():
    mock_session(respx, LOGIN_OK)
    ctx, _ = make_ctx(CFG)
    with pytest.raises(ProviderError, match="card tokens"):
        amex.fetch(ctx)


def test_transit_and_card_discovery():
    products = [
        "^ ",
        "modules",
        [
            "^ ",
            "axp-myca-root",
            [
                "^ ",
                "products",
                [
                    "^ ",
                    "details",
                    [
                        "^ ",
                        "types",
                        [
                            "^ ",
                            "CARD_PRODUCT",
                            [
                                "^ ",
                                "productsList",
                                [
                                    "~#iM",
                                    [
                                        "k1",
                                        [
                                            "^ ",
                                            "account_token",
                                            "MAIN",
                                            "account",
                                            ["^ ", "display_account_number", "11111"],
                                            "supplementary_accounts",
                                            ["~#iL", ["SUPP"]],
                                        ],
                                        "k2",
                                        [
                                            "^ ",
                                            "account_token",
                                            "SUPP",
                                            "account",
                                            ["^ ", "display_account_number", "22222"],
                                            "_flags",
                                            ["^ ", "isSupp", True],
                                        ],
                                    ],
                                ],
                            ],
                        ],
                    ],
                ],
            ],
        ],
    ]
    html = "<script>window.__INITIAL_STATE__ = " + json.dumps(json.dumps(products)) + ";</script>"
    cards = amex.cards_from_state(amex.extract_initial_state(html))
    assert cards["11111"] == {"token": "MAIN"}
    assert cards["22222"] == {"token": "SUPP", "main_token": "MAIN", "supp_index": 1}
    assert amex.extract_initial_state("<html></html>") is None
    assert amex.extract_initial_state("window.__INITIAL_STATE__ = garbage") is None


def test_supp_index_parsing():
    assert amex._supp_index({"suppIndex": "01"}) == 1
    assert amex._supp_index({"suppIndex": "x"}) == 0
    assert amex._supp_index({}) == 0


def test_supp_card_split(monkeypatch):
    cards = {
        "12345": {"token": "MAIN"},
        "12346": {"token": "SUPP", "main_token": "MAIN", "supp_index": 1},
    }
    rows = [
        {**tx("A", 20260220, 1), "suppIndex": "00"},
        {**tx("B", 20260221, 2), "suppIndex": "01"},
        {**tx("C", 20260222, 3), "suppIndex": "07"},
    ]
    monkeypatch.setattr(amex.Amex, "login", lambda self: None)
    monkeypatch.setattr(amex.Amex, "logout", lambda self: None)
    monkeypatch.setattr(amex.Amex, "resolve_cards", lambda self: cards)
    monkeypatch.setattr(amex.Amex, "pending", lambda self, token: [])
    monkeypatch.setattr(amex.Amex, "booked", lambda self, token, since: rows)
    ctx, _ = make_ctx(cfg())
    got = {a.slug: sorted(t.id for t in a.txns) for a in amex.fetch(ctx)}
    assert got == {"card-12345": ["A", "C"], "card-12346": ["B"]}
