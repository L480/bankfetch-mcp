import hashlib
import json
import os
import sqlite3
import stat
import time
import unicodedata
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from bankfetch import categorization, cli, db, mcp_server
from bankfetch.errors import ConfigError
from bankfetch.model import Txn
from tests.test_mcp import TOKEN, call, data, rpc

NFD_MUELLER = unicodedata.normalize("NFD", "Müller Bäckerei")
WRITE_TOOLS = {
    "categorization_upsert_rule",
    "categorization_deactivate_rule",
    "categorization_set_override",
    "categorization_delete_override",
}
READ_TOOLS = {
    "categorization_list_rules",
    "categorization_test_rule",
    "categorization_unassigned",
}


def t(id, d, amount, status="booked", **kw):
    return Txn(id=id, booking_date=d, amount=amount, currency="EUR", status=status, **kw)


@pytest.fixture
def data_dir(tmp_path):
    conn = db.connect(tmp_path)
    db.upsert_account(conn, "c24", "giro-1", "Checking")
    db.upsert_account(conn, "amex", "card-2", "Card")
    db.merge_account(
        conn,
        "c24/giro-1",
        [
            t("1", "2026-01-05", "-10.00", counterparty="REWE Markt 123", type="CARD"),
            t("2", "2026-01-20", "2000.00", counterparty="Employer GmbH", type="TRANSFER"),
            t("3", "2026-02-02", "-30.50", counterparty=NFD_MUELLER, description="Brötchen"),
            t("4", "2026-02-03", "-1.00", counterparty="REWE Markt 123", status="pending"),
            t("5", "2026-02-04", "0.00", counterparty="Zero Inc"),
            t("6", "2026-02-05", "-5.00", counterparty="Straße Café", description=None),
            t("7", "2026-02-06", "-7.00"),
        ],
    )
    db.merge_account(
        conn,
        "amex/card-2",
        [t("1", "2026-02-10", "-99.99", counterparty="rewe markt 456", type="CARD")],
    )
    conn.close()
    return tmp_path


@pytest.fixture
def rules_db(tmp_path):
    d = tmp_path / "rules"
    d.mkdir()
    return d / "categorization.db"


@pytest.fixture
def client(data_dir, rules_db):
    app = mcp_server.build_app(db.db_path(data_dir), TOKEN, ["testserver"], rules_db)
    with TestClient(app) as c:
        yield c


def rule(**kw):
    base = {"priority": 10, "kind": "expense", "category": "Groceries"}
    return {**base, **kw}


def add(client, **kw):
    return data(client, "categorization_upsert_rule", rule=rule(**kw))["rule"]


def cats(client):
    res = data(
        client, "query", sql="SELECT account_id, id, kind, category, source FROM categorized"
    )
    return {(r[0], r[1]): tuple(r[2:]) for r in res["rows"]}


def test_fallback_without_rules(data_dir):
    app = mcp_server.build_app(db.db_path(data_dir), TOKEN, ["testserver"])
    with TestClient(app) as c:
        names = {x["name"] for x in rpc(c, "tools/list").json()["result"]["tools"]}
        assert names >= READ_TOOLS and not names & WRITE_TOOLS
        res = data(
            c, "query", sql="SELECT kind, category, source, COUNT(*) FROM categorized GROUP BY 1"
        )
        assert ["expense", "Uncategorized", "none", 7] in res["rows"]
        assert data(c, "categorization_list_rules")["rules"] == []
        un = data(c, "categorization_unassigned")
        assert un["total"] == 8 and not un["truncated"]


def test_instructions_in_initialize(client):
    resp = rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    )
    text = resp.json()["result"]["instructions"]
    assert 'group_by="counterparty"' in text and "categorization_test_rule" in text


def test_wiring_with_rules_dir(client, rules_db):
    names = {x["name"] for x in rpc(client, "tools/list").json()["result"]["tools"]}
    assert names >= (READ_TOOLS | WRITE_TOOLS)
    assert stat.S_IMODE(rules_db.stat().st_mode) == 0o600
    tools = {x["name"]: x for x in rpc(client, "tools/list").json()["result"]["tools"]}
    assert tools["categorization_delete_override"]["annotations"]["destructiveHint"]
    assert not tools["categorization_upsert_rule"]["annotations"]["destructiveHint"]


def test_unwritable_rules_dir(tmp_path):
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(d, os.W_OK):
            pytest.skip("directory still writable (running as root)")
        with pytest.raises(ConfigError, match="not writable"):
            categorization.init_db(d / "categorization.db")
    finally:
        d.chmod(stat.S_IRWXU)


def test_missing_rules_dir(tmp_path):
    with pytest.raises(ConfigError, match="does not exist"):
        categorization.init_db(tmp_path / "nope" / "categorization.db")


def test_newer_schema_refused(rules_db):
    categorization.init_db(rules_db)
    with closing(sqlite3.connect(rules_db)) as conn:
        conn.execute("PRAGMA user_version = 99")
    with pytest.raises(ConfigError, match="newer"):
        categorization.open_rw(rules_db)


def test_cli_passes_rules_dir(data_dir, monkeypatch):
    seen = {}
    monkeypatch.setattr(mcp_server, "serve_stdio", lambda d, r=None: seen.update(d=d, r=r))
    assert cli.main(["mcp", "--stdio", "--output-dir", str(data_dir), "--rules-dir", "/x"]) == 0
    assert seen["r"] == "/x"
    monkeypatch.setenv("BANKFETCH_RULES_DIR", "/y")
    monkeypatch.setattr(mcp_server, "serve", lambda d, r=None: seen.update(r=r))
    monkeypatch.setenv("BANKFETCH_MCP_TOKEN", TOKEN)
    assert cli.main(["mcp", "--output-dir", str(data_dir)]) == 0
    assert seen["r"] == "/y"


def test_serve_builds_rules_db(data_dir, rules_db, monkeypatch):
    monkeypatch.setenv("BANKFETCH_MCP_TOKEN", TOKEN)
    monkeypatch.setenv("BANKFETCH_MCP_HOST", "127.0.0.1")
    monkeypatch.setenv("BANKFETCH_MCP_PORT", "0")
    monkeypatch.setattr(mcp_server.uvicorn.Server, "run", lambda self, sockets: sockets[0].close())
    mcp_server.serve(str(data_dir), str(rules_db.parent))
    assert rules_db.is_file()
    ran = []
    monkeypatch.setattr(mcp_server.MCPServer, "run", lambda self, transport: ran.append(transport))
    mcp_server.serve_stdio(str(data_dir), str(rules_db.parent))
    assert ran == ["stdio"]


def test_resolution(client):
    r1 = add(client, priority=20, counterparty_like="%rewe%", category="Groceries")
    r2 = add(client, priority=10, counterparty_like="%markt%", category="Market", merchant="M")
    add(client, priority=10, counterparty_like="%markt%", category="Later")
    add(client, priority=30, counterparty_like="%müller%", category="Bakery", spread_months=3)
    add(client, priority=30, kind="transfer", category=None, direction="in", amount_min_cents=0)
    c = cats(client)
    assert c[("c24/giro-1", "1")] == ("expense", "Market", f"rule:{r2['id']}")
    assert c[("amex/card-2", "1")][2] == f"rule:{r2['id']}"
    assert c[("c24/giro-1", "3")][1] == "Bakery"
    assert c[("c24/giro-1", "2")][0] == "transfer"
    assert c[("c24/giro-1", "5")] == ("expense", "Uncategorized", "none")
    assert c[("c24/giro-1", "7")][2] == "none" and r1["id"] == 1
    n = data(client, "query", sql="SELECT COUNT(*) FROM categorized")["rows"][0][0]
    assert n == 8
    row = data(
        client,
        "query",
        sql="SELECT merchant, spread_months FROM categorized WHERE account_id = 'c24/giro-1'"
        " AND id IN ('1', '3') ORDER BY id",
    )["rows"]
    assert row == [["M", None], [NFD_MUELLER, 3]]


def test_fallback_income(client):
    res = data(client, "query", sql="SELECT kind FROM categorized WHERE id = '2'")
    assert res["rows"] == [["income"]]


@pytest.mark.parametrize(
    ("kw", "ids"),
    [
        ({"counterparty_like": "%STRASSE%"}, {"6"}),
        ({"counterparty_like": "%straße%"}, {"6"}),
        ({"counterparty_like": "%müller%"}, {"3"}),
        ({"description_like": "%BRÖTCHEN%"}, {"3"}),
        ({"account_like": "AMEX/%"}, {"1a"}),
        ({"type_in": ["CARD", "XX"]}, {"1", "1a"}),
        ({"type_in": ["card"]}, set()),
        ({"direction": "in"}, {"2"}),
        ({"direction": "out"}, {"1", "3", "4", "6", "7", "1a"}),
        ({"amount_min_cents": -1000, "amount_max_cents": -500}, {"1", "6", "7"}),
        ({"amount_min_cents": 0, "amount_max_cents": 0}, {"5"}),
        ({"counterparty_like": "%rewe%", "direction": "out", "account_like": "c24/%"}, {"1", "4"}),
        ({"counterparty_like": "%rewe%", "direction": "in"}, set()),
    ],
)
def test_conditions(client, kw, ids):
    add(client, **kw)
    got = {
        (r[1] if r[0] == "c24/giro-1" else r[1] + "a")
        for r in data(
            client, "query", sql="SELECT account_id, id FROM categorized WHERE source = 'rule:1'"
        )["rows"]
    }
    assert got == ids


def test_inactive_and_deactivate(client):
    r = add(client, counterparty_like="%rewe%")
    out = data(client, "categorization_deactivate_rule", id=r["id"], source="weekly-task")
    assert out["changed"] and not out["rule"]["active"]
    again = data(client, "categorization_deactivate_rule", id=r["id"])
    assert not again["changed"]
    assert cats(client)[("c24/giro-1", "1")][2] == "none"
    assert data(client, "categorization_list_rules")["rules"] == []
    assert len(data(client, "categorization_list_rules", active_only=False)["rules"]) == 1


def test_override_beats_rule(client):
    add(client, counterparty_like="%rewe%")
    res = data(
        client,
        "categorization_set_override",
        account_id="c24/giro-1",
        transaction_id="1",
        kind="business",
        category="Work",
        note="n",
    )
    assert res["transaction"]["source"] == "override" and res["transaction"]["kind"] == "business"
    res = data(
        client,
        "categorization_set_override",
        account_id="c24/giro-1",
        transaction_id="1",
        kind="ignore",
    )
    assert res["override"]["category"] is None
    assert data(client, "categorization_list_rules")["rules"][0]["applied"] == 2
    data(client, "categorization_delete_override", account_id="c24/giro-1", transaction_id="1")
    assert data(client, "categorization_list_rules")["rules"][0]["applied"] == 3


def test_upsert_replace_and_list(client):
    r = add(client, counterparty_like="%rewe%", type_in=["CARD", " "], merchant="REWE")
    assert r["type_in"] == ["CARD"] and r["counterparty_like"] == "%REWE%"
    out = data(
        client,
        "categorization_upsert_rule",
        id=r["id"],
        rule=rule(account_like="amex/%", category="Other"),
        source="dashboard",
    )
    assert out["rule"]["counterparty_like"] is None and out["rule"]["merchant"] is None
    assert out["rule"]["created_by"] == "chat" and out["applied"] == 1
    listed = data(client, "categorization_list_rules")["rules"][0]
    assert listed["applied"] == 1 and listed["type_in"] is None


def bad(client, tool, match, **args):
    res = call(client, tool, **args)
    assert res["isError"]
    assert match in res["content"][0]["text"]


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({}, "at least one condition"),
        ({"counterparty_like": "%_%"}, "wildcards"),
        ({"counterparty_like": "x" * 201}, "200"),
        ({"counterparty_like": "  "}, "at least one condition"),
        ({"type_in": ["a,b"]}, "comma"),
        ({"type_in": ["a"] * 21, "direction": "in"}, "20"),
        ({"type_in": ["a" * 101]}, "100"),
        ({"direction": "up"}, "direction"),
        ({"direction": "in", "amount_min_cents": 10**12 + 1}, "within"),
        ({"direction": "in", "amount_min_cents": 5, "amount_max_cents": 4}, "exceed"),
        ({"direction": "in", "priority": -1}, "priority"),
        ({"direction": "in", "priority": 1_000_001}, "priority"),
        ({"direction": "in", "category": None}, "category is required"),
        ({"direction": "in", "category": "x" * 101}, "100"),
        ({"direction": "in", "merchant": "x" * 101}, "100"),
        ({"direction": "in", "note": "x" * 501}, "500"),
        ({"direction": "in", "spread_months": 0}, "spread_months"),
        ({"direction": "in", "spread_months": 121}, "spread_months"),
        ({"direction": "in", "kind": "bogus"}, "kind"),
    ],
)
def test_rule_validation(client, kw, match):
    base = {} if "kind" in kw else {"kind": "expense"}
    payload = {"priority": 1, "category": "C", **base, **kw}
    bad(client, "categorization_upsert_rule", match, rule=payload)
    bad(client, "categorization_test_rule", match, rule=payload)
    assert data(client, "query", sql="SELECT COUNT(*) FROM rules")["rows"] == [[0]]


def test_other_validation_errors(client):
    ok = rule(direction="in")
    bad(client, "categorization_upsert_rule", "source", rule=ok, source="Bad Source")
    bad(client, "categorization_upsert_rule", "Unknown rule id 9", rule=ok, id=9)
    bad(client, "categorization_test_rule", "Unknown rule id 9", rule=ok, id=9)
    bad(client, "categorization_deactivate_rule", "Unknown rule id 9", id=9)
    bad(client, "categorization_deactivate_rule", "source", id=1, source="")
    bad(
        client,
        "categorization_set_override",
        "Unknown transaction",
        account_id="c24/giro-1",
        transaction_id="zzz",
        kind="ignore",
    )
    bad(
        client,
        "categorization_set_override",
        "pending",
        account_id="c24/giro-1",
        transaction_id="4",
        kind="ignore",
    )
    bad(
        client,
        "categorization_set_override",
        "category is required",
        account_id="c24/giro-1",
        transaction_id="1",
        kind="expense",
    )
    bad(
        client,
        "categorization_delete_override",
        "No override",
        account_id="c24/giro-1",
        transaction_id="1",
    )
    bad(client, "categorization_unassigned", "since", since="2026-13-99")
    assert data(client, "query", sql="SELECT COUNT(*) FROM audit_log")["rows"] == [[0]]


def audit(rules_db):
    with closing(sqlite3.connect(rules_db)) as conn:
        return conn.execute(
            "SELECT tool, source, entity, entity_key, old, new FROM audit_log ORDER BY id"
        ).fetchall()


def test_audit_log(client, rules_db):
    r = add(client, counterparty_like="%rewe%")
    data(
        client,
        "categorization_upsert_rule",
        id=r["id"],
        rule=rule(direction="in"),
        source="weekly-task",
    )
    data(client, "categorization_deactivate_rule", id=r["id"])
    data(
        client,
        "categorization_set_override",
        account_id="c24/giro-1",
        transaction_id="1",
        kind="ignore",
    )
    data(client, "categorization_delete_override", account_id="c24/giro-1", transaction_id="1")
    rows = audit(rules_db)
    assert [x[0] for x in rows] == [
        "categorization_upsert_rule",
        "categorization_upsert_rule",
        "categorization_deactivate_rule",
        "categorization_set_override",
        "categorization_delete_override",
    ]
    assert rows[0][4] is None and json.loads(rows[0][5])["counterparty_like"] == "%REWE%"
    assert rows[1][1] == "weekly-task" and json.loads(rows[1][4])["id"] == r["id"]
    assert json.loads(rows[2][5])["active"] == 0
    assert rows[3][2:4] == ("override", '["c24/giro-1", "1"]') and rows[3][4] is None
    assert rows[4][5] is None and json.loads(rows[4][4])["kind"] == "ignore"
    with closing(sqlite3.connect(rules_db)) as conn:
        for sql in (
            "UPDATE audit_log SET tool = 'x'",
            "DELETE FROM audit_log",
            "DELETE FROM rules",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)


def test_rw_connection_locked_down(rules_db):
    categorization.init_db(rules_db)
    with closing(categorization.open_rw(rules_db)) as conn:
        conn.set_authorizer(None)
        assert [r[2] for r in conn.execute("PRAGMA database_list")] == [str(rules_db)]
        conn.set_authorizer(categorization._write_authorizer)
        for sql in (
            "ATTACH DATABASE ':memory:' AS m",
            "PRAGMA user_version = 3",
            "CREATE TABLE x (a)",
            "INSERT INTO sqlite_master VALUES (1)",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(sql)
        conn.execute("SELECT * FROM rules").fetchall()
    assert categorization._write_authorizer(sqlite3.SQLITE_INSERT, "other") == sqlite3.SQLITE_DENY
    assert categorization._write_authorizer(sqlite3.SQLITE_UPDATE, "rules") == sqlite3.SQLITE_OK


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO categorization.rules (priority, kind) VALUES (1, 'ignore')",
        "UPDATE categorization.rules SET active = 0",
        "DELETE FROM categorization.overrides",
        "DELETE FROM categorization.audit_log",
        "ATTACH DATABASE ':memory:' AS m",
        "DETACH DATABASE categorization",
        "PRAGMA categorization.user_version",
        "CREATE TABLE categorization.x (a)",
        "DROP VIEW categorized",
        "DROP TABLE categorization.rules",
    ],
)
def test_query_rejects_writes(client, sql):
    assert call(client, "query", sql=sql)["isError"]


def test_query_reads_everything(client):
    add(client, counterparty_like="%rewe%")
    for table in ("categorized", "categorization.rules", "rules", "overrides", "audit_log"):
        res = data(client, "query", sql="SELECT COUNT(*) FROM " + table)  # noqa: S608
        assert res["rows"][0][0] >= 0


def snapshot(data_dir):
    path = db.db_path(data_dir)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with closing(sqlite3.connect(path)) as conn:
        rows = [
            conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()  # noqa: S608
            for t in ("accounts", "transactions", "runs")
        ]
    return digest, repr(rows), path.stat().st_mtime_ns


def test_bankfetch_db_never_modified(client, data_dir):
    before = snapshot(data_dir)
    add(client, counterparty_like="%rewe%")
    data(client, "categorization_upsert_rule", rule=rule(counterparty_like="%markt%"), id=1)
    data(client, "list_accounts")
    data(client, "search_transactions")
    data(client, "summarize", group_by="category")
    data(client, "categorization_list_rules")
    data(client, "categorization_test_rule", rule=rule(direction="in"))
    data(client, "categorization_unassigned")
    data(client, "categorization_unassigned", group_by="counterparty")
    data(client, "categorization_deactivate_rule", id=1)
    data(
        client,
        "categorization_set_override",
        account_id="c24/giro-1",
        transaction_id="1",
        kind="ignore",
    )
    data(client, "categorization_delete_override", account_id="c24/giro-1", transaction_id="1")
    data(client, "query", sql="SELECT * FROM categorized")
    call(client, "query", sql="DELETE FROM transactions")
    call(client, "categorization_set_override", account_id="x", transaction_id="y", kind="ignore")
    call(client, "categorization_upsert_rule", rule={"priority": 1, "kind": "ignore"})
    assert snapshot(data_dir) == before


def test_test_rule(client, rules_db):
    add(client, priority=5, counterparty_like="%rewe markt 1%", category="Early")
    add(client, priority=50, counterparty_like="%rewe%", category="Groceries")
    data(
        client,
        "categorization_set_override",
        account_id="amex/card-2",
        transaction_id="1",
        kind="ignore",
    )
    before = rules_db.read_bytes()
    n_audit = len(audit(rules_db))
    cand = rule(priority=10, counterparty_like="%rewe%", category="Food")
    res = data(client, "categorization_test_rule", rule=cand)
    assert res["matches"] == 3 and res["would_apply"] == 0 and res["changed"] == 0
    cand["priority"] = 1
    res = data(client, "categorization_test_rule", rule=cand)
    assert res["matches"] == 3 and res["would_apply"] == 2 and res["changed"] == 2
    ex = res["examples"][0]
    assert ex["id"] == "4" and ex["current_source"] == "rule:1" and ex["new_category"] == "Food"
    res = data(client, "categorization_test_rule", rule=rule(counterparty_like="%rewe%"), id=2)
    assert res["would_apply"] == 0 and res["rule"]["priority"] == 10
    res = data(
        client,
        "categorization_test_rule",
        rule=rule(priority=60, counterparty_like="%rewe%", category="Groceries"),
        id=2,
    )
    assert res["would_apply"] == 0 and res["changed"] == 0
    assert rules_db.read_bytes() == before and len(audit(rules_db)) == n_audit


def test_test_rule_examples_capped(tmp_path):
    conn = db.connect(tmp_path)
    db.upsert_account(conn, "c24", "giro-1", "Checking")
    db.merge_account(
        conn,
        "c24/giro-1",
        [t(str(i), "2026-01-01", "-1.00", counterparty="Shop") for i in range(60)],
    )
    conn.close()
    app = mcp_server.build_app(
        db.db_path(tmp_path), TOKEN, ["testserver"], tmp_path / "categorization.db"
    )
    with TestClient(app) as c:
        res = data(c, "categorization_test_rule", rule=rule(counterparty_like="%shop%"))
    assert res["changed"] == 60 and len(res["examples"]) == 50


def test_unassigned(client):
    add(client, counterparty_like="%rewe%", category="Misc")
    res = data(client, "categorization_unassigned")
    assert res["total"] == 5 and res["rows"][0]["booking_date"] == "2026-02-06"
    res = data(client, "categorization_unassigned", categories=["Misc"], since="2026-02-01")
    assert len(res["rows"]) == 6
    res = data(client, "categorization_unassigned", limit=2)
    assert len(res["rows"]) == 2 and res["truncated"]


def test_unassigned_by_counterparty(client):
    res = data(client, "categorization_unassigned", group_by="counterparty")
    assert res["total_transactions"] == 8 and res["total_groups"] == 7 and not res["truncated"]
    top = res["groups"][0]
    assert top["count"] == 2 and top["first_booking_date"] == "2026-01-05"
    assert (
        top["accounts"] == "c24/giro-1"
        and top["sum_cents"] == -1100
        and top["sample_description"] is None
    )
    assert any(g["counterparty"] is None and g["count"] == 1 for g in res["groups"])
    res = data(client, "categorization_unassigned", group_by="counterparty", limit=2)
    assert len(res["groups"]) == 2 and res["truncated"] and res["total_groups"] == 7
    add(client, counterparty_like="%rewe%")
    res = data(client, "categorization_unassigned", group_by="counterparty", since="2026-02-01")
    assert res["total_transactions"] == 4


def test_performance_guard(tmp_path):
    conn = db.connect(tmp_path)
    db.upsert_account(conn, "c24", "giro-1", "Checking")
    db.merge_account(
        conn,
        "c24/giro-1",
        [t(str(i), "2026-01-01", "-1.00", counterparty=f"Merchant {i}") for i in range(5000)],
    )
    conn.close()
    rules = tmp_path / "categorization.db"
    categorization.init_db(rules)
    with closing(categorization.open_rw(rules)) as rw:
        rw.executemany(
            "INSERT INTO rules (priority, counterparty_like, kind, category, created_at,"
            " updated_at, created_by) VALUES (?, ?, 'expense', 'C', 'n', 'n', 'x')",
            [(i, f"%NOMATCH{i}%") for i in range(500)],
        )
    start = time.monotonic()
    with closing(mcp_server.open_ro(db.db_path(tmp_path), rules_db=rules)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM categorized").fetchone()[0] == 5000
    assert time.monotonic() - start < 2


def test_missing_rules_file_is_tool_error(data_dir, tmp_path):
    with pytest.raises(Exception, match="Rules database unavailable"):
        mcp_server.open_ro(db.db_path(data_dir), rules_db=tmp_path / "gone.db")
