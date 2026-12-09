import sqlite3
import stat
from datetime import date
from decimal import Decimal

import pytest

from bankfetch import db
from bankfetch.errors import BankfetchError
from bankfetch.model import Txn, assign_ids, fmt_amount, slugify

ACCT = "b/x"


def t(id="", d="2026-01-10", amount="-5.00", status="booked", **kw):
    return Txn(id=id, booking_date=d, amount=amount, status=status, currency="EUR", **kw)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path)
    db.upsert_account(c, "b", "x", "X")
    yield c
    c.close()


def ids(conn, status=None):
    sql = "SELECT id FROM transactions WHERE account_id = ?"
    if status:
        sql += f" AND status = '{status}'"
    return [r[0] for r in conn.execute(sql + " ORDER BY booking_date, id", (ACCT,))]


def merge(conn, rows):
    return db.merge_account(conn, ACCT, rows)


def test_new_and_update(conn):
    merge(conn, [t("a"), t("b", description="old")])
    res = merge(conn, [t("b", description="new"), t("c", d="2026-01-11")])
    assert (res.new, res.updated, res.total) == (1, 1, 3)
    assert ids(conn) == ["a", "b", "c"]
    assert next(r for r in db.read_account(conn, ACCT) if r.id == "b").description == "new"


def test_unchanged_not_counted(conn):
    merge(conn, [t("a")])
    res = merge(conn, [t("a")])
    assert (res.new, res.updated) == (0, 0)


def test_first_seen_kept_on_update(conn):
    merge(conn, [t("a", description="x")])
    conn.execute("UPDATE transactions SET first_seen = '2020-01-01T00:00:00+00:00'")
    merge(conn, [t("a", description="y")])
    row = conn.execute("SELECT first_seen, description FROM transactions").fetchone()
    assert row["first_seen"].startswith("2020") and row["description"] == "y"


def test_pending_dropped_and_replaced_by_booked_with_other_id(conn):
    merge(conn, [t("p1", status="pending"), t("a")])
    res = merge(conn, [t("b1")])
    assert ids(conn) == ["a", "b1"] and res.new == 1


def test_pending_dropped_even_if_not_returned(conn):
    merge(conn, [t("p1", status="pending")])
    merge(conn, [])
    assert ids(conn) == []


def test_new_pending_added(conn):
    merge(conn, [t("p", status="pending")])
    assert ids(conn, "pending") == ["p"]


def test_pending_never_overwrites_booked(conn):
    merge(conn, [t("a")])
    res = merge(conn, [t("a", status="pending")])
    assert ids(conn, "booked") == ["a"] and res.updated == 0


def test_rows_outside_window_and_vanished_rows_kept(conn):
    merge(conn, [t("old", d="2020-01-01"), t("a")])
    merge(conn, [t("b", d="2026-02-01")])
    assert set(ids(conn)) == {"old", "a", "b"}


def test_order_by_date_then_id(conn):
    merge(conn, [t("z", d="2026-01-01"), t("b", d="2026-01-02"), t("a", d="2026-01-02")])
    assert ids(conn) == ["z", "a", "b"]


def test_failed_merge_rolls_back(conn):
    merge(conn, [t("a"), t("p", status="pending")])
    with pytest.raises(BankfetchError, match="Invalid amount"):
        merge(conn, [t("n"), t("bad", amount="x1")])
    assert ids(conn) == ["a", "p"]


def test_roundtrip_empty_fields_and_text(conn):
    row = t("a", description='semi;colon "q"\nnewline', counterparty="Müller")
    merge(conn, [row])
    assert db.read_account(conn, ACCT) == [row]
    raw = conn.execute("SELECT value_date, isin FROM transactions").fetchone()
    assert tuple(raw) == (None, None)


def test_overlap_window(conn):
    merge(
        conn,
        [
            t("a", d="2026-03-20"),
            t("b", d="2026-03-30", status="pending"),
            t("c", d="2026-03-25"),
        ],
    )
    assert db.compute_since(conn, ACCT, 14) == date(2026, 3, 11)
    assert db.compute_since(conn, "b/none", 14) is None
    assert db.compute_since(conn, ACCT, 14, full=True) is None
    assert db.compute_since(conn, ACCT, 14, override=date(2025, 1, 1)) == date(2025, 1, 1)
    conn.execute("DELETE FROM transactions WHERE status = 'booked'")
    assert db.compute_since(conn, ACCT, 14) is None


def test_amount_cents():
    assert db.amount_cents("-12.50") == -1250
    assert db.amount_cents("100") == 10000
    assert db.amount_cents("0.10") == 10
    assert db.amount_cents("1.500") == 150
    assert db.amount_cents("-199.8878") == -19989
    assert db.amount_cents("0.005") == 0
    assert db.amount_cents("0.015") == 2
    for bad in ("abc", "NaN", "Infinity"):
        with pytest.raises(BankfetchError):
            db.amount_cents(bad)


def test_account_upsert_keeps_description(conn):
    db.describe_account(conn, ACCT, "mine")
    db.upsert_account(conn, "b", "x", "Renamed")
    row = conn.execute("SELECT name, description FROM accounts").fetchone()
    assert tuple(row) == ("Renamed", "mine")
    with pytest.raises(BankfetchError, match="Unknown account"):
        db.describe_account(conn, "b/none", "x")


def test_db_settings_and_migration(tmp_path):
    c = db.connect(tmp_path)
    assert stat.S_IMODE(db.db_path(tmp_path).stat().st_mode) == 0o600
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert c.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert c.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    c.close()
    db.connect(tmp_path).close()
    c = sqlite3.connect(db.db_path(tmp_path))
    c.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")
    c.close()
    with pytest.raises(BankfetchError, match="newer"):
        db.connect(tmp_path)


def test_connect_existing_missing(tmp_path):
    with pytest.raises(BankfetchError, match="No database"):
        db.connect_existing(tmp_path)


def test_runs(conn):
    rid = db.start_run(conn, ["c24", "amex"])
    db.finish_run(conn, rid, "ok")
    row = conn.execute("SELECT banks, summary, finished_at FROM runs").fetchone()
    assert row["banks"] == "c24,amex" and row["summary"] == "ok" and row["finished_at"]


def test_list_accounts(conn):
    merge(conn, [t("a", d="2026-01-01"), t("b", d="2026-02-01")])
    (a,) = db.list_accounts(conn)
    assert (a["rows"], a["first"], a["last"]) == (2, "2026-01-01", "2026-02-01")


def test_identical_tuple_hash_ids():
    rows = assign_ids(
        "b/x", [t(description="coffee"), t(description="coffee"), t(description="tea")]
    )
    got = [r.id for r in rows]
    assert len(set(got)) == 3 and all(i.startswith("h:") and len(i) == 18 for i in got)
    again = assign_ids(
        "b/x", [t(description="coffee"), t(description="coffee"), t(description="tea")]
    )
    assert [r.id for r in again] == got
    assert assign_ids("b/y", [t(description="coffee")])[0].id != got[0]


def test_bank_id_kept():
    assert assign_ids("b", [t("keep")])[0].id == "keep"


def test_sign_formatting():
    assert fmt_amount(Decimal("12.50"), negate=True) == "-12.50"
    assert fmt_amount(Decimal("-12.50"), negate=True) == "12.50"
    assert fmt_amount(Decimal("0.00"), negate=True) == "0.00"
    assert fmt_amount("1E+2") == "100"
    assert fmt_amount(Decimal("0.1") + Decimal("0.2")) == "0.3"


def test_slugify():
    assert slugify("Rücklagen & Urlaub!") == "ruecklagen-urlaub"


def test_connect_enforces_0600_on_existing_db(tmp_path):
    path = db.db_path(tmp_path)
    sqlite3.connect(path).close()
    path.chmod(0o644)
    db.connect(tmp_path).close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_failed_commit_rolls_back_and_next_merge_works(conn, tmp_path):
    reader = sqlite3.connect(db.db_path(tmp_path), isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM accounts").fetchall()
    conn.execute("PRAGMA busy_timeout = 100")
    with pytest.raises(sqlite3.OperationalError):
        merge(conn, [t("a")])
    assert not conn.in_transaction
    reader.execute("ROLLBACK")
    reader.close()
    assert merge(conn, [t("b")]).new == 1
    assert ids(conn) == ["b"]


def test_failed_merge_leaves_no_account(tmp_path):
    from bankfetch import runner
    from bankfetch.model import AccountData

    c = db.connect(tmp_path)
    with pytest.raises(BankfetchError):
        runner.write_account(c, "b", AccountData("new", "New", [t("a", amount="oops")]))
    assert c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    assert not c.in_transaction
    c.close()
