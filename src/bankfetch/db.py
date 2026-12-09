import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from .errors import BankfetchError
from .model import Txn, parse_iso

DB_NAME = "bankfetch.db"

MIGRATIONS = [
    """
    CREATE TABLE accounts (
        id TEXT PRIMARY KEY,
        bank TEXT NOT NULL,
        slug TEXT NOT NULL,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    );
    CREATE TABLE transactions (
        account_id TEXT NOT NULL REFERENCES accounts(id),
        id TEXT NOT NULL,
        booking_date TEXT NOT NULL,
        value_date TEXT,
        amount TEXT NOT NULL,
        amount_cents INTEGER NOT NULL,
        currency TEXT NOT NULL,
        status TEXT NOT NULL,
        type TEXT,
        counterparty TEXT,
        description TEXT,
        category TEXT,
        original_amount TEXT,
        original_currency TEXT,
        isin TEXT,
        quantity TEXT,
        first_seen TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account_id, id)
    ) WITHOUT ROWID;
    CREATE INDEX transactions_account_booking ON transactions (account_id, booking_date);
    CREATE INDEX transactions_booking ON transactions (booking_date);
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        banks TEXT NOT NULL,
        summary TEXT
    );
    """,
]

_TXN_COLUMNS = (
    "booking_date",
    "value_date",
    "amount",
    "currency",
    "status",
    "type",
    "counterparty",
    "description",
    "category",
    "original_amount",
    "original_currency",
    "isin",
    "quantity",
)
_OPTIONAL = frozenset(_TXN_COLUMNS) - {"booking_date", "amount", "currency", "status"}


class DbError(BankfetchError):
    pass


def db_path(output_dir: str | Path) -> Path:
    return Path(output_dir).expanduser() / DB_NAME


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def account_id(bank: str, slug: str) -> str:
    return f"{bank}/{slug}"


def amount_cents(amount: str) -> int:
    try:
        cents = Decimal(amount) * 100
    except InvalidOperation:
        raise DbError(f"Invalid amount {amount!r}.") from None
    if not cents.is_finite():
        raise DbError(f"Invalid amount {amount!r}.")
    return int(cents.to_integral_value(ROUND_HALF_EVEN))


def _migrate(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > len(MIGRATIONS):
        raise DbError(f"Database schema v{version} is newer than this bankfetch.")
    for i in range(version, len(MIGRATIONS)):
        conn.executescript(f"BEGIN;{MIGRATIONS[i]}PRAGMA user_version = {i + 1};COMMIT;")


def connect(output_dir: str | Path) -> sqlite3.Connection:
    path = db_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        _migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def connect_existing(output_dir: str | Path) -> sqlite3.Connection:
    if not db_path(output_dir).is_file():
        raise DbError(f"No database at {db_path(output_dir)}.")
    return connect(output_dir)


def connect_readonly(output_dir: str | Path) -> sqlite3.Connection:
    path = db_path(output_dir)
    if not path.is_file():
        raise DbError(f"No database at {path}.")
    conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def upsert_account(conn: sqlite3.Connection, bank: str, slug: str, name: str) -> str:
    aid = account_id(bank, slug)
    conn.execute(
        "INSERT INTO accounts (id, bank, slug, name, updated_at) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at",
        (aid, bank, slug, name, now_iso()),
    )
    return aid


def ensure_account(conn: sqlite3.Connection, bank: str, slug: str, name: str) -> str:
    aid = account_id(bank, slug)
    conn.execute(
        "INSERT OR IGNORE INTO accounts (id, bank, slug, name, updated_at) VALUES (?, ?, ?, ?, ?)",
        (aid, bank, slug, name, now_iso()),
    )
    return aid


def _to_txn(row: sqlite3.Row) -> Txn:
    return Txn(id=row["id"], **{c: row[c] or "" for c in _TXN_COLUMNS})


def _params(t: Txn) -> list[str | None]:
    return [(getattr(t, c) or None) if c in _OPTIONAL else getattr(t, c) for c in _TXN_COLUMNS]


def read_account(conn: sqlite3.Connection, aid: str) -> list[Txn]:
    cur = conn.execute(
        "SELECT * FROM transactions WHERE account_id = ? ORDER BY booking_date, id", (aid,)
    )
    return [_to_txn(r) for r in cur]


def compute_since(
    conn: sqlite3.Connection,
    aid: str,
    overlap_days: int,
    full: bool = False,
    override: date | None = None,
) -> date | None:
    if override is not None:
        return override
    if full:
        return None
    row = conn.execute(
        "SELECT MAX(booking_date) FROM transactions WHERE account_id = ? AND status = 'booked'",
        (aid,),
    ).fetchone()
    newest = parse_iso(row[0] or "")
    return newest - timedelta(days=overlap_days) if newest else None


@dataclass
class MergeResult:
    new: int
    updated: int
    total: int
    newest: str | None


def merge_account(conn: sqlite3.Connection, aid: str, fetched: list[Txn]) -> MergeResult:
    incoming = {t.id: t for t in fetched}
    for t in incoming.values():
        amount_cents(t.amount)
    now = now_iso()
    new = updated = 0
    cols = ", ".join(_TXN_COLUMNS)
    marks = ", ".join("?" for _ in _TXN_COLUMNS)
    sets = ", ".join(f"{c} = ?" for c in _TXN_COLUMNS)
    with transaction(conn):
        conn.execute("DELETE FROM transactions WHERE account_id = ? AND status = 'pending'", (aid,))
        existing = {
            r["id"]: _to_txn(r)
            for r in conn.execute("SELECT * FROM transactions WHERE account_id = ?", (aid,))
        }
        for tid, t in incoming.items():
            old = existing.get(tid)
            if old is None:
                conn.execute(
                    f"INSERT INTO transactions (account_id, id, {cols}, amount_cents,"  # noqa: S608
                    f" first_seen, updated_at) VALUES (?, ?, {marks}, ?, ?, ?)",
                    [aid, tid, *_params(t), amount_cents(t.amount), now, now],
                )
                new += 1
            elif t.status == "pending" or old == t:
                continue
            else:
                conn.execute(
                    f"UPDATE transactions SET {sets}, amount_cents = ?, updated_at = ?"  # noqa: S608
                    " WHERE account_id = ? AND id = ?",
                    [*_params(t), amount_cents(t.amount), now, aid, tid],
                )
                updated += 1
        total, newest = conn.execute(
            "SELECT COUNT(*), MAX(CASE WHEN status = 'booked' THEN booking_date END)"
            " FROM transactions WHERE account_id = ?",
            (aid,),
        ).fetchone()
    return MergeResult(new, updated, total, newest)


def start_run(conn: sqlite3.Connection, banks: list[str]) -> int:
    cur = conn.execute(
        "INSERT INTO runs (started_at, banks) VALUES (?, ?)", (now_iso(), ",".join(banks))
    )
    if cur.lastrowid is None:
        raise DbError("Could not record the run.")
    return cur.lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, summary: str) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = ?, summary = ? WHERE id = ?", (now_iso(), summary, run_id)
    )


def list_accounts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT a.id, a.bank, a.name, a.description, COUNT(t.id) AS rows,"
        " MIN(t.booking_date) AS first, MAX(t.booking_date) AS last"
        " FROM accounts a LEFT JOIN transactions t ON t.account_id = a.id"
        " GROUP BY a.id ORDER BY a.id"
    ).fetchall()


def describe_account(conn: sqlite3.Connection, aid: str, text: str) -> None:
    cur = conn.execute("UPDATE accounts SET description = ? WHERE id = ?", (text, aid))
    if cur.rowcount == 0:
        raise DbError(f"Unknown account '{aid}'.")
