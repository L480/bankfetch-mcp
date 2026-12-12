import asyncio
import json
import os
import socket
import sqlite3
import stat
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from bankfetch import db, mcp_server
from bankfetch.errors import ConfigError
from bankfetch.model import Txn

TOKEN = "t" * 40
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def txn(id, d, amount, **kw):
    return Txn(id=id, booking_date=d, amount=amount, currency="EUR", status="booked", **kw)


@pytest.fixture
def data_dir(tmp_path):
    conn = db.connect(tmp_path)
    db.upsert_account(conn, "c24", "giro-1", "Checking")
    db.upsert_account(conn, "amex", "card-2", "Card")
    db.describe_account(conn, "amex/card-2", "shared household account")
    db.merge_account(
        conn,
        "c24/giro-1",
        [
            txn("1", "2026-01-05", "-10.00", counterparty="Bakery Ltd", category="food"),
            txn("2", "2026-01-20", "2000.00", counterparty="Employer", category="salary"),
            txn("3", "2026-02-02", "-30.50", counterparty="Shop 100%", description="a_b"),
            Txn(
                id="4",
                booking_date="2026-02-03",
                amount="-1.00",
                currency="EUR",
                status="pending",
                counterparty="Bakery Ltd",
            ),
        ],
    )
    db.merge_account(
        conn,
        "amex/card-2",
        [txn("1", "2026-02-10", "-99.99", counterparty="bakery ltd", category="food")],
    )
    conn.close()
    return tmp_path


@pytest.fixture
def client(data_dir):
    app = mcp_server.build_app(db.db_path(data_dir), TOKEN, ["testserver"])
    with TestClient(app) as c:
        yield c


def rpc(client, method, params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers=headers or HEADERS)


def call(client, name, **args):
    resp = rpc(client, "tools/call", {"name": name, "arguments": args})
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    return result


def data(client, name, **args):
    result = call(client, name, **args)
    assert not result.get("isError"), result
    return result["structuredContent"]


def test_healthz_unauthenticated(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200 and resp.text == "ok"


@pytest.mark.parametrize(
    "auth", [None, "Bearer wrong", "Basic " + "t" * 40, f"Bearer {TOKEN}x", TOKEN]
)
def test_auth_rejected(client, auth):
    headers = {k: v for k, v in HEADERS.items() if k != "Authorization"}
    if auth:
        headers["Authorization"] = auth
    resp = rpc(client, "tools/list", headers=headers)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"


def test_auth_ok_and_tools_listed(client):
    resp = rpc(client, "tools/list")
    assert resp.status_code == 200
    tools = {t["name"]: t for t in resp.json()["result"]["tools"]}
    assert set(tools) == {
        "list_accounts",
        "search_transactions",
        "summarize",
        "query",
        "categorization_list_rules",
        "categorization_test_rule",
        "categorization_unassigned",
    }
    assert all(t["annotations"]["readOnlyHint"] for t in tools.values())
    assert "amount_cents" in tools["query"]["description"]


def test_host_header_checked(data_dir):
    app = mcp_server.build_app(db.db_path(data_dir), TOKEN, ["allowed.example:8000"])
    with TestClient(app) as c:
        assert rpc(c, "tools/list").status_code == 421
        ok = rpc(c, "tools/list", headers={**HEADERS, "Host": "allowed.example:8000"})
        assert ok.status_code == 200


def test_short_token_refused(data_dir):
    with pytest.raises(ConfigError, match="32"):
        mcp_server.build_app(db.db_path(data_dir), "short")


def test_list_accounts(client):
    accts = {a["id"]: a for a in data(client, "list_accounts")["accounts"]}
    assert accts["amex/card-2"]["description"] == "shared household account"
    giro = accts["c24/giro-1"]
    assert giro["rows"] == 4 and giro["currency"] == "EUR"
    assert giro["first_booking_date"] == "2026-01-05" and giro["last_booking_date"] == "2026-02-03"


def test_search_filters(client):
    res = data(client, "search_transactions")
    assert len(res["rows"]) == 5 and not res["truncated"]
    assert res["rows"][0]["booking_date"] == "2026-02-10"
    got = data(client, "search_transactions", text="bakery")["rows"]
    assert len(got) == 3
    got = data(client, "search_transactions", text="100%")["rows"]
    assert [r["id"] for r in got] == ["3"]
    assert len(data(client, "search_transactions", text="a_b")["rows"]) == 1
    assert len(data(client, "search_transactions", text="axb")["rows"]) == 0
    got = data(client, "search_transactions", date_from="2026-01-10", date_to="2026-02-02")
    assert [r["id"] for r in got["rows"]] == ["3", "2"]
    got = data(client, "search_transactions", min_amount=-31, max_amount=-10.0)["rows"]
    assert sorted(r["id"] for r in got) == ["1", "3"]
    assert len(data(client, "search_transactions", status="pending")["rows"]) == 1
    assert len(data(client, "search_transactions", category="salary")["rows"]) == 1


def test_search_paging_and_cap(client):
    res = data(client, "search_transactions", limit=2)
    assert len(res["rows"]) == 2 and res["truncated"]
    nxt = data(client, "search_transactions", limit=2, offset=4)
    assert len(nxt["rows"]) == 1 and not nxt["truncated"]


def test_account_filters(client):
    only = data(client, "search_transactions", accounts=["amex/card-2"])["rows"]
    assert {r["account_id"] for r in only} == {"amex/card-2"}
    rest = data(client, "search_transactions", exclude_accounts=["amex/card-2"])["rows"]
    assert {r["account_id"] for r in rest} == {"c24/giro-1"}
    none = data(
        client, "search_transactions", accounts=["amex/card-2"], exclude_accounts=["amex/card-2"]
    )
    assert none["rows"] == []
    err = call(client, "search_transactions", accounts=["nope/x"])
    assert err["isError"]
    text = err["content"][0]["text"]
    assert "nope/x" in text and "c24/giro-1" in text and "amex/card-2" in text


def test_summarize(client):
    by_month = {g["group"]: g for g in data(client, "summarize", group_by="month")["groups"]}
    jan = by_month["2026-01"]
    assert (jan["count"], jan["sum_in"], jan["sum_out"], jan["net"]) == (2, 2000.0, -10.0, 1990.0)
    assert by_month["2026-02"]["count"] == 2
    with_pending = data(client, "summarize", group_by="month", include_pending=True)["groups"]
    assert {g["group"]: g["count"] for g in with_pending}["2026-02"] == 3
    by_acct = data(client, "summarize", group_by="account", exclude_accounts=["amex/card-2"])
    assert [g["group"] for g in by_acct["groups"]] == ["c24/giro-1"]
    cats = data(client, "summarize", group_by="category", text="bakery")["groups"]
    assert {g["group"]: g["count"] for g in cats} == {"food": 2}
    cp = data(client, "summarize", group_by="counterparty", date_from="2026-02-01")["groups"]
    assert cp[0]["group"] == "bakery ltd" and cp[0]["sum_out"] == -99.99
    assert call(client, "summarize", group_by="weekday")["isError"]


def test_query_ok(client):
    res = data(client, "query", sql="SELECT SUM(amount_cents) AS s FROM transactions;")
    assert res["columns"] == ["s"] and res["rows"] == [[185851]]
    res = data(client, "query", sql="WITH x AS (SELECT 1 AS a) SELECT a FROM x")
    assert res["rows"] == [[1]]
    res = data(client, "query", sql="SELECT id FROM transactions", limit=2)
    assert len(res["rows"]) == 2 and res["truncated"]
    res = data(
        client,
        "query",
        sql="WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 3) SELECT n FROM c",
    )
    assert res["rows"] == [[1], [2], [3]]


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO accounts VALUES ('a','b','c','d','e','f')",
        "UPDATE accounts SET description = 'x'",
        "DELETE FROM transactions",
        "DROP TABLE transactions",
        "ATTACH DATABASE ':memory:' AS m",
        "PRAGMA user_version = 5",
        "PRAGMA table_info(accounts)",
        "SELECT 1; SELECT 2",
        "SELECT 1; DROP TABLE accounts",
        "WITH x AS (SELECT 1) DELETE FROM accounts",
        "WITH x AS (SELECT 1) INSERT INTO runs (started_at, banks) SELECT 'a', 'b' FROM x",
        "",
        "  ;  ",
        "SELEC 1",
    ],
)
def test_query_rejects(client, data_dir, sql):
    result = call(client, "query", sql=sql)
    assert result["isError"]
    with closing(sqlite3.connect(db.db_path(data_dir))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 5
        assert (
            conn.execute("SELECT description FROM accounts WHERE id = 'c24/giro-1'").fetchone()[0]
            == ""
        )
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)


def test_query_timeout(data_dir, monkeypatch):
    monkeypatch.setattr(mcp_server, "TIMEOUT_S", 0.2)
    app = mcp_server.build_app(db.db_path(data_dir), TOKEN, ["testserver"])
    sql = "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c) SELECT COUNT(*) FROM c"
    with TestClient(app) as c:
        result = call(c, "query", sql=sql)
    assert result["isError"] and "timed out" in result["content"][0]["text"]


def test_missing_db_is_tool_error(tmp_path):
    app = mcp_server.build_app(db.db_path(tmp_path), TOKEN, ["testserver"])
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200
        result = call(c, "list_accounts")
    assert result["isError"] and "not found" in result["content"][0]["text"]


def test_works_from_read_only_directory(data_dir):
    path = db.db_path(data_dir)
    path.chmod(0o400)
    data_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(data_dir, os.W_OK):
            pytest.skip("directory still writable (running as root)")
        with closing(mcp_server.open_ro(path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 5
    finally:
        data_dir.chmod(stat.S_IRWXU)


def test_ro_connection_cannot_write(data_dir):
    with (
        closing(mcp_server.open_ro(db.db_path(data_dir))) as conn,
        pytest.raises(sqlite3.OperationalError),
    ):
        conn.execute("DELETE FROM transactions")
    assert mcp_server.open_ro.__name__ == "open_ro"


def test_serve_requires_token(data_dir, monkeypatch):
    monkeypatch.delenv("BANKFETCH_MCP_TOKEN", raising=False)
    with pytest.raises(ConfigError):
        mcp_server.serve(str(data_dir))


def test_serve_starts_uvicorn(data_dir, monkeypatch):
    seen = {}
    monkeypatch.setenv("BANKFETCH_MCP_TOKEN", TOKEN)
    monkeypatch.setenv("BANKFETCH_MCP_HOST", "127.0.0.1")
    monkeypatch.setenv("BANKFETCH_MCP_PORT", "0")
    monkeypatch.setenv("BANKFETCH_MCP_ALLOWED_HOSTS", "a:1, b:2")
    monkeypatch.setattr(
        mcp_server.uvicorn.Server, "run", lambda self, sockets: seen.update(socks=sockets)
    )
    mcp_server.serve(str(data_dir))
    (sock,) = seen["socks"]
    assert sock.getsockname()[0] == "127.0.0.1"
    sock.close()


def test_listen_socket_dualstack():
    if not socket.has_dualstack_ipv6():
        pytest.skip("no dual-stack IPv6")
    sock = mcp_server.listen_socket("::", 0)
    port = sock.getsockname()[1]
    with closing(socket.create_connection(("127.0.0.1", port), timeout=2)):
        pass
    sock.close()


def test_query_oversized_value_is_error(client):
    result = call(client, "query", sql="SELECT hex(zeroblob(100000000))")
    assert result["isError"]


def test_response_size_capped(data_dir):
    with closing(db.connect(data_dir)) as conn:
        db.merge_account(
            conn,
            "c24/giro-1",
            [txn(f"big{i}", "2026-03-01", "-1.00", description="x" * 5000) for i in range(600)],
        )
    app = mcp_server.build_app(db.db_path(data_dir), TOKEN, ["testserver"])
    with TestClient(app) as c:
        res = data(c, "search_transactions", limit=1000, text="xxxx")
        assert res["truncated"] and 0 < len(res["rows"]) < 600
        res = data(c, "query", sql="SELECT description FROM transactions", limit=1000)
        assert res["truncated"] and len(res["rows"]) < 600


def test_bounded_stops_early():
    pulled = 0

    def gen():
        nonlocal pulled
        for _ in range(1000):
            pulled += 1
            yield ["x" * 500_000]

    rows, truncated = mcp_server._bounded(gen(), 1000)
    assert truncated
    assert len(rows) == 3
    assert pulled == len(rows) + 1


def test_bounded_row_limit_lookahead():
    pulled = 0

    def gen():
        nonlocal pulled
        for i in range(10):
            pulled += 1
            yield [i]

    rows, truncated = mcp_server._bounded(gen(), 2)
    assert truncated
    assert rows == [[0], [1]]
    assert pulled == 3
    assert mcp_server._bounded(iter([[1], [2]]), 2) == ([[1], [2]], False)


def test_query_large_values_truncated(client):
    sql = "WITH RECURSIVE c(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM c WHERE i < 50) SELECT hex(zeroblob(250000)) FROM c"
    res = data(client, "query", sql=sql, limit=1000)
    assert res["truncated"]
    assert len(res["rows"]) <= 4


@pytest.mark.parametrize(
    ("kw", "ids"),
    [
        ({"min_amount": 1.004}, set()),
        ({"min_amount": 0.994}, {"1"}),
        ({"max_amount": 1.006}, {"1"}),
        ({"max_amount": 0.996}, set()),
        ({"min_amount": 1.0, "max_amount": 1.0}, {"1"}),
        ({"min_amount": 0.005, "max_amount": 0.005}, set()),
    ],
)
def test_amount_filters_cent_precision(tmp_path, kw, ids):
    with closing(db.connect(tmp_path)) as conn:
        db.upsert_account(conn, "b", "x", "X")
        db.merge_account(conn, "b/x", [txn("1", "2026-01-01", "1.00")])
    app = mcp_server.build_app(db.db_path(tmp_path), TOKEN, ["testserver"])
    with TestClient(app) as c:
        rows = data(c, "search_transactions", **kw)["rows"]
    assert {r["id"] for r in rows} == ids


def test_text_filter_unicode_casefold(tmp_path):
    with closing(db.connect(tmp_path)) as conn:
        db.upsert_account(conn, "b", "x", "X")
        db.merge_account(
            conn,
            "b/x",
            [
                txn("1", "2026-01-01", "-1.00", counterparty="MÜLLER GmbH"),
                txn("2", "2026-01-02", "-2.00"),
            ],
        )
    app = mcp_server.build_app(db.db_path(tmp_path), TOKEN, ["testserver"])
    with TestClient(app) as c:
        assert [r["id"] for r in data(c, "search_transactions", text="müller")["rows"]] == ["1"]
        assert data(c, "summarize", group_by="account", text="müller")["groups"][0]["count"] == 1
        assert data(c, "search_transactions", text="100%")["rows"] == []


def test_bind_family():
    assert mcp_server.bind_family("127.0.0.1") == (socket.AF_INET, False)
    assert mcp_server.bind_family("::1") == (socket.AF_INET6, socket.has_dualstack_ipv6())
    assert mcp_server.bind_family("::") == (socket.AF_INET6, socket.has_dualstack_ipv6())


@pytest.mark.parametrize(
    "bad", ["2026-12", "garbage", "2026-13-01", "2026-1-01", "\uff12026-01-01"]
)
def test_invalid_dates_rejected(client, bad):
    for name, key in (("search_transactions", "date_from"), ("search_transactions", "date_to")):
        assert call(client, name, **{key: bad})["isError"]
    assert call(client, "summarize", group_by="month", date_to=bad)["isError"]
    assert call(client, "summarize", group_by="month", date_from=bad)["isError"]


def test_valid_dates_still_work(client):
    assert data(client, "search_transactions", date_from="2026-01-01", date_to="2026-12-31")
    assert data(client, "summarize", group_by="month", date_to="2026-12-31")["groups"]


def test_query_blob_values_are_hex(client):
    res = data(client, "query", sql="SELECT randomblob(4) AS b, x'00ff' AS c")
    json.dumps(res)
    assert res["rows"][0][1] == "00ff" and len(res["rows"][0][0]) == 8


async def _asgi(app, scope):
    sent = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    return sent


def test_bearer_auth_non_http_scopes():
    inner_calls = []

    async def inner(scope, receive, send):
        inner_calls.append(scope["type"])

    app = mcp_server.BearerAuth(inner, "t" * 32)
    sent = asyncio.run(_asgi(app, {"type": "websocket", "path": "/mcp", "headers": []}))
    assert sent == [{"type": "websocket.close", "code": 1008}] and not inner_calls
    asyncio.run(_asgi(app, {"type": "lifespan"}))
    assert inner_calls == ["lifespan"]
