import json
import os
import stat
import sys
from datetime import date
from pathlib import Path

import pytest

from bankfetch.errors import ProviderError
from bankfetch.providers import scalable
from tests.helpers import make_ctx

FAKE = r"""#!__PY__
import json, os, sys
log = os.environ["FAKE_SC_LOG"]
args = sys.argv[1:]
with open(log, "a") as f:
    f.write(json.dumps({"args": args, "home": os.environ["HOME"], "xdg": os.environ["XDG_CONFIG_HOME"],
        "data": os.environ["XDG_DATA_HOME"], "toml": open(os.environ["XDG_CONFIG_HOME"] + "/scalable-cli/config.toml").read(),
        "leak": [k for k in os.environ if k.startswith("SC_")]}) + "\n")
def out(data): print(json.dumps({"ok": True, "command": "x", "data": data})); sys.exit(0)
def res(result): out({"account_id": "a", "portfolio_id": "pf-1234", "resolution": {"account": "x"}, "result": result})
if args[0] == "login":
    print("Open https://example.invalid and enter code ABCD", file=sys.stderr); sys.exit(int(os.environ.get("FAKE_SC_LOGIN_RC", "0")))
if args[0] == "logout": sys.exit(0)
if args[:2] == ["broker", "portfolios"]:
    out({"portfolios": [{"portfolio_id": "pf-1234"}], "resolution": {"status": "auto_resolved"}})
if args[:2] == ["broker", "transactions"]:
    if "--cursor" not in args:
        res({"cursor": "c2", "items": [
            {"id": "t1", "currency": "EUR", "status": "SETTLED", "last_event_datetime": "2026-03-10T10:00:00Z", "description": "Deposit", "cash_transaction_type": "DEPOSIT", "amount": "100"},
            {"id": "t2", "currency": "EUR", "status": "FILLED", "last_event_datetime": "2026-03-09T10:00:00Z", "description": "Buy", "isin": "US0378331005", "security_transaction_type": "SINGLE", "quantity": "1.23", "amount": "200", "side": "BUY"},
            {"id": "t3", "currency": "EUR", "status": "CANCELLED", "last_event_datetime": "2026-03-08T10:00:00Z", "amount": "5"},
            {"id": "t4", "currency": "EUR", "status": "CREATED", "last_event_datetime": None, "description": "future"}]})
    res({"cursor": None, "items": [{"id": "t5", "currency": "EUR", "status": "SETTLED", "last_event_datetime": "2026-03-01T10:00:00Z", "cash_transaction_type": "FEE", "amount": "1.5", "description": "Fee"}]})
if args[:2] == ["overnight", "transactions"]:
    out({"savings_account_id": "s", "result": {"cursor": None, "items": [{"id": "o1", "currency": "EUR", "status": "SETTLED", "last_event_datetime": "2026-03-02T00:00:00Z", "cash_transaction_type": "INTEREST", "amount": "0.42", "description": "Zinsen"}]}})
sys.exit(3)
"""


@pytest.fixture
def fake_sc(tmp_path, monkeypatch):
    path = tmp_path / "bin" / "sc"
    path.parent.mkdir()
    path.write_text(FAKE.replace("__PY__", sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "log"
    monkeypatch.setenv("FAKE_SC_LOG", str(log))
    monkeypatch.setenv("SC_PKCS11_PIN", "should-not-leak")
    return str(path), log


def calls(log: Path):
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_fetch_isolated_home_and_cleanup(fake_sc):
    path, log = fake_sc
    ctx, _ = make_ctx({"sc_path": path})
    accts = scalable.fetch(ctx)
    assert [a.slug for a in accts] == ["cash-account", "overnight"]
    c = calls(log)
    assert c[0]["args"] == ["login", "--local-read-only"]
    assert c[-1]["args"] == ["logout"]
    homes = {x["home"] for x in c}
    assert len(homes) == 1
    home = Path(homes.pop())
    assert home.parent == Path(c[0]["xdg"]).parent
    assert str(home).startswith(("/dev/shm/", tempfile_root())) and "bankfetch-sc-" in str(home)
    assert all(x["toml"] == scalable.CONFIG_TOML and x["leak"] == [] for x in c)
    assert str(os.path.expanduser("~")) not in {x["home"] for x in c}
    assert not Path(c[0]["xdg"]).parent.exists()


def tempfile_root():
    import tempfile

    return tempfile.gettempdir() + "/"


def test_parsing_signs_status_paging(fake_sc):
    path, log = fake_sc
    accts = scalable.fetch(make_ctx({"sc_path": path})[0])
    t = {x.id: x for x in accts[0].txns}
    assert set(t) == {"t1", "t2", "t5"}
    assert t["t1"].amount == "100" and t["t1"].booking_date == "2026-03-10"
    assert (
        t["t2"].amount == "-200" and t["t2"].isin == "US0378331005" and t["t2"].quantity == "1.23"
    )
    assert t["t5"].amount == "-1.5"
    assert accts[1].txns[0].amount == "0.42"
    tx_calls = [c["args"] for c in calls(log) if c["args"][:2] == ["broker", "transactions"]]
    assert "--cursor" in tx_calls[1] and tx_calls[1][tx_calls[1].index("--cursor") + 1] == "c2"
    assert "--portfolio-id" in tx_calls[0]


def test_since_passed_as_from_time(fake_sc):
    path, log = fake_sc
    scalable.fetch(make_ctx({"sc_path": path}, since=date(2026, 3, 15))[0])
    first = [c["args"] for c in calls(log) if c["args"][:2] == ["broker", "transactions"]][0]
    assert first[first.index("--from-time") + 1] == "2026-03-08T00:00:00Z"


def test_overnight_can_be_disabled(fake_sc):
    path, _ = fake_sc
    accts = scalable.fetch(make_ctx({"sc_path": path, "overnight": False})[0])
    assert [a.slug for a in accts] == ["cash-account"]


def test_login_failure_cleans_up(fake_sc, monkeypatch):
    path, log = fake_sc
    monkeypatch.setenv("FAKE_SC_LOGIN_RC", "1")
    with pytest.raises(ProviderError, match="login failed"):
        scalable.fetch(make_ctx({"sc_path": path})[0])
    c = calls(log)
    assert not Path(c[0]["xdg"]).parent.exists()


def test_missing_sc(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(scalable, "make_home", lambda: Path(tempfile.mkdtemp(dir=tmp_path)))
    with pytest.raises(ProviderError, match="not found"):
        scalable.fetch(make_ctx({"sc_path": str(tmp_path / "nope")})[0])
    assert list(tmp_path.iterdir()) == []


def test_home_dir_prefers_shm_then_tmpdir(monkeypatch, tmp_path):
    h = scalable.make_home()
    try:
        expected = (
            "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
        )
        if expected:
            assert str(h).startswith("/dev/shm/")
    finally:
        h.rmdir()
    monkeypatch.setattr(scalable, "shm_dir", lambda: None)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", None)
    h = scalable.make_home()
    try:
        assert h.parent == tmp_path
    finally:
        h.rmdir()


def item(summary_type, **kw):
    base = {
        "id": "x1",
        "summary_type": summary_type,
        "currency": "EUR",
        "type": "T",
        "status": "SETTLED",
        "is_cancellation": False,
        "last_event_datetime": "2026-03-10T10:00:00Z",
        "description": None,
        "custodian": None,
        "unknown_summary_type": False,
    }
    return {**base, **kw}


PROJECTED = [
    item(
        "BrokerSecurityTransactionSummary",
        id="s1",
        isin="US0378331005",
        security_transaction_type="SINGLE",
        quantity="2",
        amount=150.5,
        side="BUY",
        limit_price=None,
        stop_price=None,
    ),
    item(
        "BrokerCashTransactionSummary",
        id="c1",
        related_isin=None,
        cash_transaction_type="DEPOSIT",
        amount="100",
    ),
    item(
        "BrokerCashTransactionSummary",
        id="c2",
        related_isin="DE0001",
        cash_transaction_type="DIVIDEND",
        amount="3.2",
    ),
    item(
        "BrokerNonTradeSecurityTransactionSummary",
        id="n1",
        isin="DE0002",
        non_trade_security_transaction_type="TRANSFER_IN",
        quantity="4",
        amount="40",
    ),
    item(
        "BrokerEltifTransactionSummary",
        id="e1",
        isin="LU0003",
        security_transaction_type="SINGLE",
        eltif_quantity="5",
        amount="50",
        side="SELL",
    ),
]


def test_parse_every_projected_type():
    txns = {t.id: t for t in (scalable.parse_item(i) for i in PROJECTED) if t}
    assert set(txns) == {"s1", "c1", "c2", "n1", "e1"}
    assert txns["s1"].amount == "-150.5" and txns["s1"].quantity == "2"
    assert txns["c1"].amount == "100" and txns["c1"].type == "DEPOSIT"
    assert txns["c2"].isin == "DE0001" and txns["c2"].amount == "3.2"
    assert txns["n1"].type == "TRANSFER_IN" and txns["n1"].amount == "40"
    assert txns["e1"].quantity == "5" and txns["e1"].amount == "50"


def test_sc_json_unwraps_envelope_and_result():
    sc = scalable.Sc("x", {})
    sc._run = lambda args, **kw: type(  # type: ignore[method-assign]
        "R",
        (),
        {
            "returncode": 0,
            "stdout": json.dumps({"ok": True, "data": {"result": {"items": [1]}, "a": 1}}),
            "stderr": "",
        },
    )()
    assert sc.json(["broker", "transactions"]) == {"items": [1]}


def test_all_items_dropped_raises(fake_sc):
    path, _ = fake_sc
    dropped = [
        item("BrokerCashTransactionSummary", id="a", status="CANCELLED", amount="1"),
        item("BrokerCashTransactionSummary", id="b", status="CANCELLED", amount="2"),
        item("BrokerFutureSummary", id="c", amount=None),
    ]
    sc = scalable.Sc(path, {})
    sc.json = lambda args: {"items": dropped, "cursor": None}  # type: ignore[method-assign]
    with pytest.raises(ProviderError) as e:
        scalable._page_all(sc, ["broker", "transactions"], None)
    msg = str(e.value)
    assert "3 items" in msg and "2x status CANCELLED" in msg and "1x no amount" in msg


def test_debug_logs_sc_calls_without_secrets(fake_sc):
    path, _ = fake_sc
    lines: list[str] = []
    ctx, _ = make_ctx({"sc_path": path})
    ctx.debug = True
    ctx.file_log = lines.append
    scalable.fetch(ctx)
    out = "\n".join(lines)
    assert "sc broker portfolios --json -> exit 0" in out
    assert "sc stdout:" in out and "pf-1234" in out
