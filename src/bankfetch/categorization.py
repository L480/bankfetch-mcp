import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import quote

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from .db import now_iso, transaction
from .errors import ConfigError

T = TypeVar("T")
RULES_DB_NAME = "categorization.db"
KINDS = ("expense", "income", "savings", "transfer", "business", "ignore")
Kind = Literal["expense", "income", "savings", "transfer", "business", "ignore"]
MAX_PRIORITY = 1_000_000
MAX_CENTS = 10**12
EXAMPLES = 50
_KINDS_SQL = ", ".join(f"'{k}'" for k in KINDS)

_DDL = f"""
CREATE TABLE {{s}}rules (
  id INTEGER PRIMARY KEY,
  priority INTEGER NOT NULL,
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  counterparty_like TEXT,
  description_like TEXT,
  account_like TEXT,
  type_in TEXT,
  direction TEXT CHECK (direction IN ('in', 'out')),
  amount_min_cents INTEGER,
  amount_max_cents INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ({_KINDS_SQL})),
  category TEXT,
  merchant TEXT,
  spread_months INTEGER CHECK (spread_months BETWEEN 1 AND 120),
  note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  CHECK (counterparty_like IS NOT NULL OR description_like IS NOT NULL OR account_like IS NOT NULL
         OR type_in IS NOT NULL OR direction IS NOT NULL OR amount_min_cents IS NOT NULL
         OR amount_max_cents IS NOT NULL),
  CHECK (category IS NOT NULL OR kind IN ('transfer', 'ignore'))
);
CREATE INDEX {{s}}rules_order ON rules (active, priority, id);
CREATE TRIGGER {{s}}rules_no_delete BEFORE DELETE ON rules
  BEGIN SELECT RAISE(ABORT, 'rules are deactivated, never deleted'); END;
CREATE TABLE {{s}}overrides (
  account_id TEXT NOT NULL,
  transaction_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ({_KINDS_SQL})),
  category TEXT,
  merchant TEXT,
  spread_months INTEGER CHECK (spread_months BETWEEN 1 AND 120),
  note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  PRIMARY KEY (account_id, transaction_id),
  CHECK (category IS NOT NULL OR kind IN ('transfer', 'ignore'))
) WITHOUT ROWID;
CREATE TABLE {{s}}audit_log (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  tool TEXT NOT NULL,
  source TEXT NOT NULL,
  entity TEXT NOT NULL CHECK (entity IN ('rule', 'override')),
  entity_key TEXT NOT NULL,
  old TEXT,
  new TEXT
);
CREATE TRIGGER {{s}}audit_log_no_update BEFORE UPDATE ON audit_log
  BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER {{s}}audit_log_no_delete BEFORE DELETE ON audit_log
  BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""

MIGRATIONS = [_DDL]

RULE_COLS = (
    "priority",
    "active",
    "counterparty_like",
    "description_like",
    "account_like",
    "type_in",
    "direction",
    "amount_min_cents",
    "amount_max_cents",
    "kind",
    "category",
    "merchant",
    "spread_months",
    "note",
)
_CONDITIONS = RULE_COLS[2:9]
_CAND_COLS = ("id", *RULE_COLS)


def norm(value: Any) -> Any:
    return unicodedata.normalize("NFKC", value).upper() if isinstance(value, str) else value


class RuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    priority: int = Field(description="0..1000000, lower wins; ties go to the lower id")
    kind: Kind
    active: bool = True
    counterparty_like: str | None = Field(
        None, description="SQL LIKE on the counterparty, case-insensitive; '%REWE%' = contains"
    )
    description_like: str | None = Field(None, description="SQL LIKE on the description")
    account_like: str | None = Field(None, description="SQL LIKE on the account id")
    type_in: list[str] | None = Field(None, description="exact transaction `type` values")
    direction: Literal["in", "out"] | None = Field(None, description="in = amount > 0")
    amount_min_cents: int | None = Field(None, description="signed, inclusive")
    amount_max_cents: int | None = Field(None, description="signed, inclusive")
    category: str | None = Field(None, description="free text; required unless transfer/ignore")
    merchant: str | None = Field(None, description="display name, default: counterparty")
    spread_months: int | None = Field(None, description="spread the amount over N months")
    note: str | None = Field(None, description="why this rule exists")


def _text(name: str, value: str | None, max_len: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) > max_len:
        raise ToolError(f"{name} is longer than {max_len} characters.")
    return value or None


def _pattern(name: str, value: str | None, fold: bool) -> str | None:
    value = _text(name, value, 200)
    if value is not None and not value.strip("%_"):
        raise ToolError(f"{name} must contain more than wildcards.")
    return norm(value) if fold and value is not None else value


def _types(value: list[str] | None) -> str | None:
    if value is None:
        return None
    items = [s.strip() for s in value if s.strip()]
    if len(items) > 20:
        raise ToolError("type_in has more than 20 items.")
    for s in items:
        if "," in s:
            raise ToolError("type_in items must not contain a comma.")
        if len(s) > 100:
            raise ToolError("type_in items are limited to 100 characters.")
    return ",".join(items) or None


def _cents(name: str, value: int | None) -> int | None:
    if value is not None and abs(value) > MAX_CENTS:
        raise ToolError(f"{name} must be within +/-{MAX_CENTS}.")
    return value


def validate_outcome(
    kind: str,
    category: str | None,
    merchant: str | None,
    spread_months: int | None,
    note: str | None,
) -> dict[str, Any]:
    if kind not in KINDS:
        raise ToolError(f"kind must be one of: {', '.join(KINDS)}")
    category = _text("category", category, 100)
    if category is None and kind not in ("transfer", "ignore"):
        raise ToolError(f"category is required for kind '{kind}'.")
    if spread_months is not None and not 1 <= spread_months <= 120:
        raise ToolError("spread_months must be between 1 and 120.")
    return {
        "kind": kind,
        "category": category,
        "merchant": _text("merchant", merchant, 100),
        "spread_months": spread_months,
        "note": _text("note", note, 500),
    }


def validate_rule(rule: RuleInput) -> dict[str, Any]:
    if not 0 <= rule.priority <= MAX_PRIORITY:
        raise ToolError(f"priority must be between 0 and {MAX_PRIORITY}.")
    out: dict[str, Any] = {
        "priority": rule.priority,
        "active": int(rule.active),
        "counterparty_like": _pattern("counterparty_like", rule.counterparty_like, True),
        "description_like": _pattern("description_like", rule.description_like, True),
        "account_like": _pattern("account_like", rule.account_like, False),
        "type_in": _types(rule.type_in),
        "direction": rule.direction,
        "amount_min_cents": _cents("amount_min_cents", rule.amount_min_cents),
        "amount_max_cents": _cents("amount_max_cents", rule.amount_max_cents),
    }
    lo, hi = out["amount_min_cents"], out["amount_max_cents"]
    if lo is not None and hi is not None and lo > hi:
        raise ToolError("amount_min_cents must not exceed amount_max_cents.")
    if all(out[c] is None for c in _CONDITIONS):
        raise ToolError("A rule needs at least one condition.")
    out.update(
        validate_outcome(rule.kind, rule.category, rule.merchant, rule.spread_months, rule.note)
    )
    return {c: out[c] for c in RULE_COLS}


_SOURCE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def validate_source(source: str) -> str:
    if not _SOURCE.fullmatch(source):
        raise ToolError("source must match ^[a-z0-9][a-z0-9-]{0,31}$.")
    return source


def rule_out(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    if "type_in" in out:
        out["type_in"] = out["type_in"].split(",") if out["type_in"] else None
    if "active" in out:
        out["active"] = bool(out["active"])
    return out


def _migrate(conn: sqlite3.Connection, schema: str) -> None:
    prefix = "" if schema == "main" else f"{schema}."
    version = int(conn.execute(f"PRAGMA {schema}.user_version").fetchone()[0])
    if version > len(MIGRATIONS):
        raise ConfigError(f"Rules database schema v{version} is newer than this bankfetch.")
    for i in range(version, len(MIGRATIONS)):
        ddl = MIGRATIONS[i].replace("{s}", prefix)
        conn.executescript(f"BEGIN;{ddl}PRAGMA {schema}.user_version = {i + 1};COMMIT;")


def _setup_read(conn: sqlite3.Connection, rules_db: Path | None) -> None:
    conn.create_function("norm", 1, norm, deterministic=True)
    if rules_db is None:
        conn.execute("ATTACH DATABASE ':memory:' AS categorization")
        _migrate(conn, "categorization")
    else:
        conn.execute(
            "ATTACH DATABASE ? AS categorization", (f"file:{quote(str(rules_db))}?mode=ro",)
        )
    conn.execute(f"CREATE TEMP VIEW categorized AS {resolution_sql('categorization.rules')}")


def setup_read(conn: sqlite3.Connection, rules_db: Path | None) -> None:
    try:
        _setup_read(conn, rules_db)
    except sqlite3.OperationalError as exc:
        raise ToolError(f"Rules database unavailable: {exc}") from exc


def predicate(t: str = "t", x: str = "x") -> str:
    return (
        f"({x}.counterparty_like IS NULL OR {t}.n_cp LIKE {x}.counterparty_like)"
        f" AND ({x}.description_like IS NULL OR {t}.n_desc LIKE {x}.description_like)"
        f" AND ({x}.account_like IS NULL OR {t}.account_id LIKE {x}.account_like)"
        f" AND ({x}.type_in IS NULL"
        f" OR instr(',' || {x}.type_in || ',', ',' || {t}.type || ',') > 0)"
        f" AND ({x}.direction IS NULL OR ({x}.direction = 'in' AND {t}.amount_cents > 0)"
        f" OR ({x}.direction = 'out' AND {t}.amount_cents < 0))"
        f" AND ({x}.amount_min_cents IS NULL OR {t}.amount_cents >= {x}.amount_min_cents)"
        f" AND ({x}.amount_max_cents IS NULL OR {t}.amount_cents <= {x}.amount_max_cents)"
    )


_T_CTE = (
    "t AS MATERIALIZED (SELECT account_id, id, booking_date, amount_cents, currency, status,"
    " type, counterparty, description, norm(counterparty) AS n_cp, norm(description) AS n_desc"
    " FROM main.transactions)"
)


def resolution_sql(rules: str, ctes: str = "") -> str:
    return (
        f"WITH {ctes}{_T_CTE}"  # noqa: S608
        " SELECT t.account_id, t.id, t.booking_date, t.amount_cents, t.currency, t.status,"
        " t.type, t.counterparty, t.description,"
        " CASE WHEN o.kind IS NOT NULL THEN o.kind WHEN r.id IS NOT NULL THEN r.kind"
        " WHEN t.amount_cents > 0 THEN 'income' ELSE 'expense' END AS kind,"
        " CASE WHEN o.kind IS NOT NULL THEN o.category WHEN r.id IS NOT NULL THEN r.category"
        " ELSE 'Uncategorized' END AS category,"
        " CASE WHEN o.kind IS NOT NULL THEN COALESCE(o.merchant, t.counterparty)"
        " WHEN r.id IS NOT NULL THEN COALESCE(r.merchant, t.counterparty)"
        " ELSE t.counterparty END AS merchant,"
        " CASE WHEN o.kind IS NOT NULL THEN o.spread_months"
        " WHEN r.id IS NOT NULL THEN r.spread_months END AS spread_months,"
        " CASE WHEN o.kind IS NOT NULL THEN 'override'"
        " WHEN r.id IS NOT NULL THEN 'rule:' || r.id ELSE 'none' END AS source"
        " FROM t LEFT JOIN categorization.overrides o"
        " ON o.account_id = t.account_id AND o.transaction_id = t.id"
        f" LEFT JOIN {rules} r ON o.kind IS NULL AND r.id = ("
        f"SELECT x.id FROM {rules} x WHERE x.active = 1 AND {predicate()}"
        " ORDER BY x.priority, x.id LIMIT 1)"
    )


def applied_counts(conn: sqlite3.Connection) -> dict[str, int]:
    cur = conn.execute("SELECT source, COUNT(*) FROM categorized GROUP BY source")
    return {r[0]: r[1] for r in cur}


def list_rules_impl(conn: sqlite3.Connection, active_only: bool) -> dict[str, Any]:
    counts = applied_counts(conn)
    where = " WHERE active = 1" if active_only else ""
    rows = conn.execute(f"SELECT * FROM categorization.rules{where} ORDER BY priority, id")  # noqa: S608
    return {
        "rules": [{**rule_out(dict(r)), "applied": counts.get(f"rule:{r['id']}", 0)} for r in rows]
    }


def get_categorized(conn: sqlite3.Connection, aid: str, tid: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM categorized WHERE account_id = ? AND id = ?", (aid, tid)
    ).fetchone()
    return dict(row) if row else None


def _cand_row(prefix: str) -> str:
    cols = ", ".join(f":{c} AS {c}" if c != "id" else ":cid AS id" for c in _CAND_COLS)
    return f"{prefix}{cols}"


def test_rule_impl(
    conn: sqlite3.Connection, rule: dict[str, Any], rule_id: int | None
) -> dict[str, Any]:
    if rule_id is not None:
        if conn.execute("SELECT 1 FROM categorization.rules WHERE id = ?", (rule_id,)).fetchone():
            cid = rule_id
        else:
            raise ToolError(f"Unknown rule id {rule_id}.")
    else:
        cid = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM categorization.rules").fetchone()[
            0
        ]
    params = {**rule, "cid": cid, "src": f"rule:{cid}"}
    cols = ", ".join(_CAND_COLS)
    cand = (
        f"cand AS MATERIALIZED (SELECT {cols} FROM categorization.rules WHERE id != :cid"  # noqa: S608
        f" UNION ALL {_cand_row('SELECT ')}), "
    )
    sim = resolution_sql("cand", cand)
    matches = conn.execute(
        f"WITH x AS ({_cand_row('SELECT ')}), {_T_CTE}"  # noqa: S608
        f" SELECT COUNT(*) FROM t, x WHERE {predicate()}",
        params,
    ).fetchone()[0]
    diff = "(s.kind != c.kind OR s.category IS NOT c.category)"
    join = f"FROM ({sim}) s JOIN categorized c ON c.account_id = s.account_id AND c.id = s.id"
    would_apply, changed = conn.execute(
        f"SELECT COUNT(*), COALESCE(SUM({diff}), 0) {join} WHERE s.source = :src",
        params,
    ).fetchone()
    examples = conn.execute(
        "SELECT s.account_id, s.id, s.booking_date, s.amount_cents, s.counterparty,"
        " s.description, c.kind AS current_kind, c.category AS current_category,"
        " c.source AS current_source, s.kind AS new_kind, s.category AS new_category"
        f" {join} WHERE s.source = :src AND {diff}"
        f" ORDER BY s.booking_date DESC, s.account_id, s.id LIMIT {EXAMPLES}",
        params,
    ).fetchall()
    return {
        "rule": rule_out(rule),
        "matches": matches,
        "would_apply": would_apply,
        "changed": changed,
        "examples": [dict(r) for r in examples],
    }


def _check_writable(rules_db: Path) -> None:
    if not rules_db.parent.is_dir():
        raise ConfigError(f"Rules directory {rules_db.parent} does not exist.")
    if not os.access(rules_db.parent, os.W_OK):
        raise ConfigError(f"Rules directory {rules_db.parent} is not writable.")


def _write_authorizer(action: int, arg1: str | None, *_: object) -> int:
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_PRAGMA):
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE) and (
        arg1 not in ("rules", "overrides", "audit_log")
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def open_rw(rules_db: Path) -> sqlite3.Connection:
    fd = os.open(rules_db, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    conn = sqlite3.connect(rules_db, isolation_level=None, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA synchronous = FULL")
        _migrate(conn, "main")
    except BaseException:
        conn.close()
        raise
    conn.set_authorizer(_write_authorizer)
    return conn


def init_db(rules_db: Path) -> None:
    _check_writable(rules_db)
    open_rw(rules_db).close()


def _dump(row: sqlite3.Row | None) -> str | None:
    return json.dumps(dict(row), sort_keys=True, ensure_ascii=False) if row else None


def _audit(
    conn: sqlite3.Connection,
    tool: str,
    source: str,
    entity: str,
    key: str,
    old: sqlite3.Row | None,
    new: sqlite3.Row | None,
) -> None:
    conn.execute(
        "INSERT INTO audit_log (at, tool, source, entity, entity_key, old, new)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (now_iso(), tool, source, entity, key, _dump(old), _dump(new)),
    )


def _rule_row(conn: sqlite3.Connection, rule_id: int) -> sqlite3.Row:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM rules WHERE id = ?", (rule_id,)
    ).fetchone()
    if row is None:
        raise ToolError(f"Unknown rule id {rule_id}.")
    return row


def _guarded(rules_db: Path, fn: Callable[[sqlite3.Connection], T]) -> T:
    with closing(open_rw(rules_db)) as conn:
        try:
            return fn(conn)
        except sqlite3.Error as exc:
            raise ToolError(f"Rules database error: {exc}") from exc


def upsert_rule(
    rules_db: Path, rule: dict[str, Any], rule_id: int | None, source: str
) -> dict[str, Any]:
    now = now_iso()

    def fn(conn: sqlite3.Connection) -> dict[str, Any]:
        with transaction(conn):
            if rule_id is None:
                cols = ", ".join(RULE_COLS)
                marks = ", ".join(f":{c}" for c in RULE_COLS)
                cur = conn.execute(
                    f"INSERT INTO rules ({cols}, created_at, updated_at, created_by)"  # noqa: S608
                    f" VALUES ({marks}, :now, :now, :source)",
                    {**rule, "now": now, "source": source},
                )
                key, old = cur.lastrowid, None
            else:
                old = _rule_row(conn, rule_id)
                sets = ", ".join(f"{c} = :{c}" for c in RULE_COLS)
                conn.execute(
                    f"UPDATE rules SET {sets}, updated_at = :now WHERE id = :id",  # noqa: S608
                    {**rule, "now": now, "id": rule_id},
                )
                key = rule_id
            if key is None:
                raise ToolError("Could not store the rule.")
            new = _rule_row(conn, key)
            _audit(conn, "categorization_upsert_rule", source, "rule", str(key), old, new)
        return dict(new)

    return _guarded(rules_db, fn)


def deactivate_rule(rules_db: Path, rule_id: int, source: str) -> tuple[dict[str, Any], bool]:
    def fn(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
        with transaction(conn):
            old = _rule_row(conn, rule_id)
            if not old["active"]:
                return dict(old), False
            conn.execute(
                "UPDATE rules SET active = 0, updated_at = ? WHERE id = ?", (now_iso(), rule_id)
            )
            new = _rule_row(conn, rule_id)
            _audit(conn, "categorization_deactivate_rule", source, "rule", str(rule_id), old, new)
        return dict(new), True

    return _guarded(rules_db, fn)


def _override_key(aid: str, tid: str) -> str:
    return json.dumps([aid, tid], ensure_ascii=False)


def _override_row(conn: sqlite3.Connection, aid: str, tid: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT * FROM overrides WHERE account_id = ? AND transaction_id = ?", (aid, tid)
    ).fetchone()
    return row


def set_override(
    rules_db: Path, aid: str, tid: str, outcome: dict[str, Any], source: str
) -> dict[str, Any]:
    now = now_iso()

    def fn(conn: sqlite3.Connection) -> dict[str, Any]:
        with transaction(conn):
            old = _override_row(conn, aid, tid)
            params = {**outcome, "aid": aid, "tid": tid, "now": now, "source": source}
            if old is None:
                conn.execute(
                    "INSERT INTO overrides (account_id, transaction_id, kind, category, merchant,"
                    " spread_months, note, created_at, updated_at, created_by)"
                    " VALUES (:aid, :tid, :kind, :category, :merchant, :spread_months, :note,"
                    " :now, :now, :source)",
                    params,
                )
            else:
                conn.execute(
                    "UPDATE overrides SET kind = :kind, category = :category,"
                    " merchant = :merchant, spread_months = :spread_months, note = :note,"
                    " updated_at = :now WHERE account_id = :aid AND transaction_id = :tid",
                    params,
                )
            new = _override_row(conn, aid, tid)
            _audit(
                conn,
                "categorization_set_override",
                source,
                "override",
                _override_key(aid, tid),
                old,
                new,
            )
        return dict(new) if new else {}

    return _guarded(rules_db, fn)


def delete_override(rules_db: Path, aid: str, tid: str, source: str) -> None:
    def fn(conn: sqlite3.Connection) -> None:
        with transaction(conn):
            old = _override_row(conn, aid, tid)
            if old is None:
                raise ToolError(f"No override for {aid} / {tid}.")
            conn.execute(
                "DELETE FROM overrides WHERE account_id = ? AND transaction_id = ?", (aid, tid)
            )
            _audit(
                conn,
                "categorization_delete_override",
                source,
                "override",
                _override_key(aid, tid),
                old,
                None,
            )

    _guarded(rules_db, fn)
