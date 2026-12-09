from datetime import date
from decimal import Decimal

import httpx
import pytest
import respx

from bankfetch.errors import ProviderError
from bankfetch.providers import PROVIDERS
from bankfetch.providers import _template as tpl
from tests.helpers import make_ctx

CFG = {"user": "demo-user", "password": "demo-pw"}


def mock_bank(second_factor, approvals=(("pending",), ("approved",))):
    base = tpl.BASE
    respx.post(base + tpl.P_LOGIN).mock(
        return_value=httpx.Response(200, json={"second_factor": second_factor})
    )
    code = respx.post(base + tpl.P_CODE).mock(return_value=httpx.Response(200, json={}))
    status = respx.get(base + tpl.P_APPROVAL).mock(
        side_effect=[httpx.Response(200, json={"status": a[0]}) for a in approvals]
    )
    respx.get(base + tpl.P_ACCOUNTS).mock(
        return_value=httpx.Response(200, json={"accounts": [{"id": "A1", "name": "Main Account"}]})
    )
    tx = respx.get(base + tpl.P_TRANSACTIONS.format(id="A1")).mock(
        return_value=httpx.Response(
            200,
            text='{"transactions": [{"id": "t1", "date": "2026-03-01", "amount": -12.5,'
            ' "merchant": "Bakery", "text": "Rolls"}, {"id": "t2", "date": "2026-03-02",'
            ' "amount": 100.00, "pending": true}]}',
        )
    )
    return code, status, tx


@respx.mock
def test_sms_flow_and_parsing():
    code, _, tx = mock_bank("sms")
    ctx, prompter = make_ctx(CFG, codes=["123456"], since=date(2026, 2, 1))
    accounts = tpl.fetch(ctx)
    assert code.called and prompter.codes == []
    assert tx.calls[0].request.url.params["from"] == "2026-02-01"
    (acct,) = accounts
    assert (acct.slug, acct.name) == ("main-account", "Main Account")
    first, second = acct.txns
    assert (first.id, first.amount, first.status) == ("t1", "-12.5", "booked")
    assert Decimal(first.amount) < 0 and first.counterparty == "Bakery"
    assert (second.amount, second.status) == ("100.00", "pending")


@respx.mock
def test_app_approval_flow_waits():
    _, status, tx = mock_bank("app")
    ctx, prompter = make_ctx(CFG)
    tpl.fetch(ctx)
    assert status.call_count == 2
    assert "from" not in tx.calls[0].request.url.params
    assert any("approve" in m for m in prompter.messages)


def test_missing_credentials():
    ctx, _ = make_ctx({})
    with pytest.raises(ProviderError, match="missing"):
        tpl.fetch(ctx)


@respx.mock
def test_http_error_is_reported():
    respx.post(tpl.BASE + tpl.P_LOGIN).mock(return_value=httpx.Response(401))
    ctx, _ = make_ctx(CFG)
    with pytest.raises(ProviderError, match="Login failed"):
        tpl.fetch(ctx)


def test_template_is_not_registered():
    assert "_template" not in PROVIDERS and "example" not in PROVIDERS
