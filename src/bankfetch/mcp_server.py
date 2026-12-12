import hmac
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import quote

import anyio.to_thread
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__, categorization
from .categorization import Kind, RuleInput
from .db import db_path
from .errors import ConfigError

TIMEOUT_S = 30.0
DEFAULT_LIMIT = 200
MAX_LIMIT = 1000
MIN_TOKEN_LEN = 32
MAX_VALUE_BYTES = 1_000_000
MAX_RESPONSE_BYTES = 2_000_000
LOOPBACK_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)

SCHEMA_DOC = """\
Schema (SQLite, read-only):
accounts(id TEXT PK '<bank>/<slug>', bank, slug, name, description, updated_at)
transactions(account_id -> accounts.id, id, booking_date 'YYYY-MM-DD', value_date,
  amount TEXT exact decimal, amount_cents INTEGER, currency, status 'booked'|'pending', type,
  counterparty, description, category, original_amount, original_currency, isin, quantity,
  first_seen, updated_at; PK (account_id, id))
runs(id, started_at, finished_at, banks, summary)
amount_cents is integer cents; negative = money out, positive = money in.
Categorization (own database, attached as `categorization`):
rules(id, priority, active, counterparty_like, description_like, account_like, type_in,
  direction, amount_min_cents, amount_max_cents, kind, category, merchant, spread_months, note,
  created_at, updated_at, created_by), overrides(account_id, transaction_id, kind, category,
  merchant, spread_months, note, created_at, updated_at, created_by),
  audit_log(id, at, tool, source, entity, entity_key, old, new)
View categorized(account_id, id, booking_date, amount_cents, currency, status, type, counterparty,
  description, kind, category, merchant, spread_months, source): every transaction once with its
  resolved category. source = 'override' | 'rule:<id>' | 'none' (no match: kind income/expense,
  category 'Uncategorized'). Sum categorized.amount_cents per currency, not across currencies."""

INSTRUCTIONS = """\
bankfetch serves the user's bank transactions (read-only). Categorization: start with \
categorization_unassigned(group_by="counterparty"). Prefer one rule per merchant \
(counterparty_like "%PATTERN%") over overrides; overrides only for one-off exceptions. Run \
categorization_test_rule before categorization_upsert_rule. Priorities in steps of 10, specific \
rules lower than generic ones. Categories are free text: reuse existing ones (see \
categorization_list_rules). If the write tools are available, set `source` (e.g. "weekly-task")."""


class DbUnavailable(Exception):
    pass


def open_ro(
    path: Path, timeout: float | None = None, rules_db: Path | None = None
) -> sqlite3.Connection:
    if not path.is_file():
        raise ToolError(
            f"Database not found at {path}; run 'bankfetch fetch' first (or 'bankfetch demo')."
        )
    conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.create_function("fold", 1, _fold, deterministic=True)
    try:
        categorization.setup_read(conn, rules_db)
    except BaseException:
        conn.close()
        raise
    conn.execute("PRAGMA query_only = ON")
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
    deadline = time.monotonic() + (timeout or TIMEOUT_S)
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
    return conn


def _fold(value: Any) -> Any:
    return value.casefold() if isinstance(value, str) else value


def _bounded(
    rows: Iterable[Any], n: int, conv: Callable[[Any], Any] = list
) -> tuple[list[Any], bool]:
    out: list[Any] = []
    size = 0
    for r in rows:
        if len(out) == n:
            return out, True
        item = conv(r)
        size += len(
            json.dumps(list(item.values()) if isinstance(item, dict) else item, default=str)
        )
        if size > MAX_RESPONSE_BYTES:
            return out, True
        out.append(item)
    return out, False


_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _iso_date(name: str, value: str | None) -> str | None:
    if not value:
        return None
    try:
        if _ISO_DATE.fullmatch(value):
            date.fromisoformat(value)
            return value
    except ValueError:
        pass
    raise ToolError(f"{name} must be YYYY-MM-DD.")


def _hex_blobs(row: Iterable[Any]) -> list[Any]:
    return [v.hex() if isinstance(v, bytes) else v for v in row]


def _limit(limit: int | None) -> int:
    return max(1, min(limit or DEFAULT_LIMIT, MAX_LIMIT))


def _cents(value: float | str | None, rounding: str) -> int | None:
    if value is None:
        return None
    try:
        cents = Decimal(str(value)) * 100
    except ArithmeticError:
        raise ToolError(f"Invalid amount {value!r}.") from None
    if not cents.is_finite():
        raise ToolError(f"Invalid amount {value!r}.")
    return int(cents.to_integral_value(rounding))


def _resolve_accounts(
    conn: sqlite3.Connection, accounts: list[str] | None, exclude: list[str] | None
) -> list[str]:
    valid = [r[0] for r in conn.execute("SELECT id FROM accounts ORDER BY id")]
    for aid in [*(accounts or []), *(exclude or [])]:
        if aid not in valid:
            raise ToolError(f"Unknown account '{aid}'. Valid ids: {', '.join(valid)}")
    chosen = accounts if accounts is not None else valid
    return [a for a in chosen if a not in (exclude or [])]


def _in(column: str, ids: list[str]) -> tuple[str, list[str]]:
    if not ids:
        return "1 = 0", []
    return f"{column} IN ({', '.join('?' for _ in ids)})", ids


TEXT_SQL = (
    "(instr(fold(counterparty), fold(?)) > 0 OR instr(fold(description), fold(?)) > 0"
    " OR instr(fold(category), fold(?)) > 0)"
)


def list_accounts_impl(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT a.id, a.bank, a.name, a.description, COUNT(t.id) AS rows,"
        " MIN(t.booking_date) AS first_booking_date, MAX(t.booking_date) AS last_booking_date,"
        " GROUP_CONCAT(DISTINCT t.currency) AS currency"
        " FROM accounts a LEFT JOIN transactions t ON t.account_id = a.id"
        " GROUP BY a.id ORDER BY a.id"
    )
    return {"accounts": [dict(r) for r in rows]}


def search_impl(
    conn: sqlite3.Connection,
    *,
    date_from: str | None,
    date_to: str | None,
    text: str | None,
    min_amount: float | None,
    max_amount: float | None,
    status: str | None,
    category: str | None,
    limit: int | None,
    offset: int,
    accounts: list[str] | None,
    exclude_accounts: list[str] | None,
) -> dict[str, Any]:
    date_from = _iso_date("date_from", date_from)
    date_to = _iso_date("date_to", date_to)
    ids = _resolve_accounts(conn, accounts, exclude_accounts)
    where: list[str] = []
    args: list[Any] = []
    clause, params = _in("account_id", ids)
    where.append(clause)
    args += params
    if date_from:
        where.append("booking_date >= ?")
        args.append(date_from)
    if date_to:
        where.append("booking_date <= ?")
        args.append(date_to)
    if text:
        where.append(TEXT_SQL)
        args += [text] * 3
    if (lo := _cents(min_amount, ROUND_CEILING)) is not None:
        where.append("amount_cents >= ?")
        args.append(lo)
    if (hi := _cents(max_amount, ROUND_FLOOR)) is not None:
        where.append("amount_cents <= ?")
        args.append(hi)
    if status:
        where.append("status = ?")
        args.append(status)
    if category:
        where.append("category = ?")
        args.append(category)
    n = _limit(limit)
    cur = conn.execute(
        "SELECT account_id, id, booking_date, value_date, amount, currency, status, type,"  # noqa: S608
        " counterparty, description, category, original_amount, original_currency, isin, quantity"
        f" FROM transactions WHERE {' AND '.join(where)}"
        " ORDER BY booking_date DESC, account_id, id LIMIT ? OFFSET ?",
        [*args, n + 1, max(0, offset)],
    )
    rows, truncated = _bounded(cur, n, dict)
    return {"rows": rows, "truncated": truncated, "offset": max(0, offset)}


GROUPS = {
    "month": "substr(booking_date, 1, 7)",
    "account": "account_id",
    "category": "COALESCE(category, '')",
    "counterparty": "COALESCE(counterparty, '')",
}


def summarize_impl(
    conn: sqlite3.Connection,
    *,
    group_by: str,
    date_from: str | None,
    date_to: str | None,
    text: str | None,
    include_pending: bool,
    accounts: list[str] | None,
    exclude_accounts: list[str] | None,
) -> dict[str, Any]:
    if group_by not in GROUPS:
        raise ToolError(f"group_by must be one of: {', '.join(GROUPS)}")
    date_from = _iso_date("date_from", date_from)
    date_to = _iso_date("date_to", date_to)
    ids = _resolve_accounts(conn, accounts, exclude_accounts)
    clause, params = _in("account_id", ids)
    where = [clause]
    args: list[Any] = list(params)
    if not include_pending:
        where.append("status = 'booked'")
    if date_from:
        where.append("booking_date >= ?")
        args.append(date_from)
    if date_to:
        where.append("booking_date <= ?")
        args.append(date_to)
    if text:
        where.append(TEXT_SQL)
        args += [text] * 3
    order = "grp" if group_by in ("month", "account") else "sum_out_cents, grp"
    cur = conn.execute(
        f"SELECT {GROUPS[group_by]} AS grp, currency, COUNT(*) AS count,"  # noqa: S608
        " COALESCE(SUM(CASE WHEN amount_cents > 0 THEN amount_cents END), 0) AS sum_in_cents,"
        " COALESCE(SUM(CASE WHEN amount_cents < 0 THEN amount_cents END), 0) AS sum_out_cents,"
        " SUM(amount_cents) AS net_cents"
        f" FROM transactions WHERE {' AND '.join(where)}"
        f" GROUP BY grp, currency ORDER BY {order} LIMIT ?",
        [*args, MAX_LIMIT + 1],
    )
    out = [
        {
            "group": r["grp"],
            "currency": r["currency"],
            "count": r["count"],
            "sum_in": r["sum_in_cents"] / 100,
            "sum_out": r["sum_out_cents"] / 100,
            "net": r["net_cents"] / 100,
        }
        for r in cur.fetchmany(MAX_LIMIT + 1)
    ]
    return {"group_by": group_by, "groups": out[:MAX_LIMIT], "truncated": len(out) > MAX_LIMIT}


def unassigned_impl(
    conn: sqlite3.Connection,
    *,
    since: str | None,
    categories: list[str] | None,
    group_by: str,
    limit: int | None,
) -> dict[str, Any]:
    since = _iso_date("since", since)
    where = ["source = 'none'"]
    args: list[Any] = []
    if categories:
        where[0] = f"(source = 'none' OR category IN ({', '.join('?' for _ in categories)}))"
        args += categories
    if since:
        where.append("booking_date >= ?")
        args.append(since)
    cond = " AND ".join(where)
    n = _limit(limit)
    if group_by == "counterparty":
        total_groups, total = conn.execute(
            f"SELECT COUNT(DISTINCT COALESCE(norm(counterparty), '')), COUNT(*)"  # noqa: S608
            f" FROM categorized WHERE {cond}",
            args,
        ).fetchone()
        cur = conn.execute(
            "SELECT MIN(counterparty) AS counterparty, COUNT(*) AS count,"  # noqa: S608
            " SUM(amount_cents) AS sum_cents, MIN(booking_date) AS first_booking_date,"
            " MAX(booking_date) AS last_booking_date,"
            " GROUP_CONCAT(DISTINCT account_id) AS accounts,"
            " MAX(description) AS sample_description"
            f" FROM categorized WHERE {cond} GROUP BY norm(counterparty)"
            " ORDER BY count DESC, ABS(sum_cents) DESC, counterparty LIMIT ?",
            [*args, n + 1],
        )
        rows, truncated = _bounded(cur, n, dict)
        return {
            "groups": rows,
            "total_groups": total_groups,
            "total_transactions": total,
            "truncated": truncated,
        }
    total = conn.execute(f"SELECT COUNT(*) FROM categorized WHERE {cond}", args).fetchone()[0]  # noqa: S608
    cur = conn.execute(
        f"SELECT * FROM categorized WHERE {cond}"  # noqa: S608
        " ORDER BY booking_date DESC, account_id, id LIMIT ?",
        [*args, n + 1],
    )
    rows, truncated = _bounded(cur, n, dict)
    return {"rows": rows, "total": total, "truncated": truncated}


_ALLOWED_ACTIONS = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)


def _authorizer(action: int, *_: object) -> int:
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def query_impl(conn: sqlite3.Connection, sql: str, limit: int | None) -> dict[str, Any]:
    stmt = sql.strip().rstrip(";").strip()
    first = stmt.split(None, 1)[0].upper() if stmt else ""
    if first not in ("SELECT", "WITH"):
        raise ToolError("Only a single SELECT/WITH statement is allowed.")
    n = _limit(limit)
    conn.set_authorizer(_authorizer)
    try:
        cur = conn.execute(stmt)
        cols = [d[0] for d in cur.description or []]
        rows, truncated = _bounded(cur, n, _hex_blobs)
    except sqlite3.ProgrammingError as exc:
        raise ToolError(f"Only a single SELECT/WITH statement is allowed ({exc}).") from exc
    except sqlite3.DatabaseError as exc:
        msg = "query timed out" if "interrupt" in str(exc) else str(exc)
        raise ToolError(f"SQL error: {msg}") from exc
    finally:
        conn.set_authorizer(None)
    return {"columns": cols, "rows": rows, "truncated": truncated}


T = TypeVar("T")


def _run(
    path: Path, fn: Callable[[sqlite3.Connection], T], rules_db: Path | None = None
) -> Callable[[], T]:
    def call() -> T:
        with closing(open_ro(path, rules_db=rules_db)) as conn:
            try:
                return fn(conn)
            except sqlite3.OperationalError as exc:
                msg = "query timed out" if "interrupt" in str(exc) else str(exc)
                raise ToolError(f"Database error: {msg}") from exc

    return call


def _txn_row(path: Path, aid: str, tid: str) -> sqlite3.Row | None:
    with closing(open_ro(path)) as conn:
        row: sqlite3.Row | None = conn.execute(
            "SELECT status FROM transactions WHERE account_id = ? AND id = ?", (aid, tid)
        ).fetchone()
    return row


def build_server(path: Path, rules_db: Path | None = None) -> MCPServer:
    if rules_db is not None:
        categorization.init_db(rules_db)
    server = MCPServer("bankfetch", version=__version__, instructions=INSTRUCTIONS)

    @server.tool(annotations=READ_ONLY)
    async def list_accounts() -> dict[str, Any]:
        """List all bank accounts with id, bank, name, description, currency, row count and
        first/last booking date. Read `description` to map phrases like "the household account" or
        "the joint account" to account ids; pass those ids as `accounts` / `exclude_accounts`
        to the other tools."""
        return await anyio.to_thread.run_sync(_run(path, list_accounts_impl, rules_db))

    @server.tool(annotations=READ_ONLY)
    async def search_transactions(
        date_from: str | None = None,
        date_to: str | None = None,
        text: str | None = None,
        min_amount: float | None = None,
        max_amount: float | None = None,
        status: Literal["booked", "pending"] | None = None,
        category: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        accounts: list[str] | None = None,
        exclude_accounts: list[str] | None = None,
    ) -> dict[str, Any]:
        """Search transactions, newest booking date first. Dates are YYYY-MM-DD (inclusive).
        `text` is a case-insensitive substring match over counterparty, description and category.
        Amounts are decimals in the account currency (negative = money out); min/max compare at cent
        precision (min rounds up, max rounds down). `accounts` limits to
        these ids, `exclude_accounts` removes ids (ids from list_accounts). Result is capped at
        `limit` (max 1000); `truncated` says whether more rows exist (use `offset`)."""

        def fn(conn: sqlite3.Connection) -> dict[str, Any]:
            return search_impl(
                conn,
                date_from=date_from,
                date_to=date_to,
                text=text,
                min_amount=min_amount,
                max_amount=max_amount,
                status=status,
                category=category,
                limit=limit,
                offset=offset,
                accounts=accounts,
                exclude_accounts=exclude_accounts,
            )

        return await anyio.to_thread.run_sync(_run(path, fn, rules_db))

    @server.tool(annotations=READ_ONLY)
    async def summarize(
        group_by: Literal["month", "account", "category", "counterparty"],
        date_from: str | None = None,
        date_to: str | None = None,
        accounts: list[str] | None = None,
        exclude_accounts: list[str] | None = None,
        text: str | None = None,
        include_pending: bool = False,
    ) -> dict[str, Any]:
        """Aggregate transactions per month, account, category or counterparty: count, sum_in,
        sum_out (negative), net. Booked rows only unless `include_pending`. Groups are per
        currency. Filters as in search_transactions; `text` matches counterparty, description,
        category."""

        def fn(conn: sqlite3.Connection) -> dict[str, Any]:
            return summarize_impl(
                conn,
                group_by=group_by,
                date_from=date_from,
                date_to=date_to,
                text=text,
                include_pending=include_pending,
                accounts=accounts,
                exclude_accounts=exclude_accounts,
            )

        return await anyio.to_thread.run_sync(_run(path, fn, rules_db))

    @server.tool(
        annotations=READ_ONLY, description=f"Run one read-only SELECT/WITH statement.\n{SCHEMA_DOC}"
    )
    async def query(sql: str, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
        def fn(conn: sqlite3.Connection) -> dict[str, Any]:
            return query_impl(conn, sql, limit)

        return await anyio.to_thread.run_sync(_run(path, fn, rules_db))

    @server.tool(annotations=READ_ONLY)
    async def categorization_list_rules(active_only: bool = True) -> dict[str, Any]:
        """List categorization rules by priority (lower wins), each with `applied`: the number of
        transactions currently resolved by it. Reuse existing categories."""
        return await anyio.to_thread.run_sync(
            _run(path, lambda c: categorization.list_rules_impl(c, active_only), rules_db)
        )

    @server.tool(annotations=READ_ONLY)
    async def categorization_test_rule(rule: RuleInput, id: int | None = None) -> dict[str, Any]:
        """Dry run, writes nothing: how many transactions a rule would match / take over and
        examples that would change. With `id` it replaces that rule in the simulation. LIKE
        patterns need `%` for substring (`%REWE%`), match case-insensitively and fold Unicode
        (`ß` becomes `SS`). `type_in` is an exact, case-sensitive list. Amounts are signed cents."""
        stored = categorization.validate_rule(rule)
        return await anyio.to_thread.run_sync(
            _run(path, lambda c: categorization.test_rule_impl(c, stored, id), rules_db)
        )

    @server.tool(annotations=READ_ONLY)
    async def categorization_unassigned(
        since: str | None = None,
        categories: list[str] | None = None,
        group_by: Literal["transaction", "counterparty"] = "transaction",
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Transactions still without a rule or override (source 'none'), plus those in the given
        catch-all `categories`, newest first. `group_by="counterparty"` returns one row per
        counterparty (count, sum_cents, date span, accounts, sample_description), most frequent
        first, to write one rule per merchant. `since` is YYYY-MM-DD; `limit` caps rows/groups."""
        return await anyio.to_thread.run_sync(
            _run(
                path,
                lambda c: unassigned_impl(
                    c, since=since, categories=categories, group_by=group_by, limit=limit
                ),
                rules_db,
            )
        )

    if rules_db is None:
        return server

    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
    destructive = ToolAnnotations(
        read_only_hint=False, destructive_hint=True, open_world_hint=False
    )

    async def applied(rule_id: int) -> int:
        counts = await anyio.to_thread.run_sync(_run(path, categorization.applied_counts, rules_db))
        return counts.get(f"rule:{rule_id}", 0)

    @server.tool(annotations=write)
    async def categorization_upsert_rule(
        rule: RuleInput, id: int | None = None, source: str = "chat"
    ) -> dict[str, Any]:
        """Create a rule, or with `id` fully replace that rule (omitted fields become empty). All
        set conditions must match; lower `priority` wins, ties by id; an override beats any rule.
        Call categorization_test_rule first. Rules are never deleted, only deactivated."""
        source = categorization.validate_source(source)
        stored = categorization.validate_rule(rule)
        row = await anyio.to_thread.run_sync(
            lambda: categorization.upsert_rule(rules_db, stored, id, source)
        )
        return {"rule": categorization.rule_out(row), "applied": await applied(row["id"])}

    @server.tool(annotations=write)
    async def categorization_deactivate_rule(id: int, source: str = "chat") -> dict[str, Any]:
        """Deactivate a rule (kept for the audit trail)."""
        source = categorization.validate_source(source)
        row, changed = await anyio.to_thread.run_sync(
            lambda: categorization.deactivate_rule(rules_db, id, source)
        )
        return {"rule": categorization.rule_out(row), "changed": changed}

    @server.tool(annotations=write)
    async def categorization_set_override(
        account_id: str,
        transaction_id: str,
        kind: Kind,
        category: str | None = None,
        merchant: str | None = None,
        spread_months: int | None = None,
        note: str | None = None,
        source: str = "chat",
    ) -> dict[str, Any]:
        """Categorize one booked transaction, beating every rule. Only for one-off exceptions;
        prefer a rule. `category` is required unless kind is transfer or ignore."""
        source = categorization.validate_source(source)
        outcome = categorization.validate_outcome(kind, category, merchant, spread_months, note)

        def fn() -> dict[str, Any]:
            row = _txn_row(path, account_id, transaction_id)
            if row is None:
                raise ToolError(f"Unknown transaction {account_id} / {transaction_id}.")
            if row["status"] != "booked":
                raise ToolError(
                    "Transaction is pending and its id changes when booked; wait or use a rule."
                )
            stored = categorization.set_override(
                rules_db, account_id, transaction_id, outcome, source
            )
            with closing(open_ro(path, rules_db=rules_db)) as conn:
                cat = categorization.get_categorized(conn, account_id, transaction_id)
            return {"override": stored, "transaction": cat}

        return await anyio.to_thread.run_sync(fn)

    @server.tool(annotations=destructive)
    async def categorization_delete_override(
        account_id: str, transaction_id: str, source: str = "chat"
    ) -> dict[str, Any]:
        """Remove an override; the transaction falls back to the rules."""
        source = categorization.validate_source(source)
        await anyio.to_thread.run_sync(
            lambda: categorization.delete_override(rules_db, account_id, transaction_id, source)
        )
        return {"deleted": True}

    return server


class BearerAuth:
    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["path"] == "/healthz":
            await PlainTextResponse("ok")(scope, receive, send)
            return
        given = dict(scope["headers"]).get(b"authorization", b"")
        if not hmac.compare_digest(given, self.expected):
            resp = PlainTextResponse(
                "unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
            await resp(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_app(
    path: Path, token: str, allowed_hosts: list[str] | None = None, rules_db: Path | None = None
) -> ASGIApp:
    if len(token) < MIN_TOKEN_LEN:
        raise ConfigError(f"BANKFETCH_MCP_TOKEN must be at least {MIN_TOKEN_LEN} characters.")
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts or LOOPBACK_HOSTS,
        allowed_origins=[],
    )
    app = build_server(path, rules_db).streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security
    )
    return BearerAuth(app, token)


def bind_family(host: str) -> tuple[socket.AddressFamily, bool]:
    if ":" in host:
        return socket.AF_INET6, socket.has_dualstack_ipv6()
    return socket.AF_INET, False


def listen_socket(host: str, port: int) -> socket.socket:
    family, dual = bind_family(host)
    return socket.create_server((host, port), family=family, dualstack_ipv6=dual)


def _rules_db(rules_dir: str | None) -> Path | None:
    return Path(rules_dir).expanduser() / categorization.RULES_DB_NAME if rules_dir else None


def serve(output_dir: str, rules_dir: str | None = None) -> None:
    token = os.environ.get("BANKFETCH_MCP_TOKEN", "")
    hosts = [h.strip() for h in os.environ.get("BANKFETCH_MCP_ALLOWED_HOSTS", "").split(",")]
    app = build_app(db_path(output_dir), token, [h for h in hosts if h], _rules_db(rules_dir))
    sock = listen_socket(
        os.environ.get("BANKFETCH_MCP_HOST", "::"),
        int(os.environ.get("BANKFETCH_MCP_PORT", "8000")),
    )
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])


def serve_stdio(output_dir: str, rules_dir: str | None = None) -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    build_server(db_path(output_dir), _rules_db(rules_dir)).run("stdio")
