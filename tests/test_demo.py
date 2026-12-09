import sqlite3
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal

import pytest

from bankfetch import cli, db, demo

TODAY = date(2026, 12, 9)


@pytest.fixture
def demo_dir(tmp_path):
    with closing(db.connect(tmp_path)) as conn:
        demo.build(conn, TODAY, demo.DEFAULT_SEED)
    return tmp_path


def rows(path, sql, *args):
    with closing(sqlite3.connect(db.db_path(path))) as conn:
        return conn.execute(sql, args).fetchall()


def test_accounts_and_descriptions(demo_dir):
    got = {r[0]: r[1] for r in rows(demo_dir, "SELECT id, description FROM accounts")}
    assert set(got) == {
        "c24/giro-0042",
        "c24/pocket-holiday",
        "c24/pocket-household",
        "hanseatic/credit-card-1234",
        "amex/card-12345",
        "scalable/cash-account",
        "scalable/overnight",
    }
    assert got["c24/giro-0042"] == "Main checking account, salary comes in here"
    assert got["scalable/overnight"] == ""


def test_dates_window_and_content(demo_dir):
    lo, hi, n = rows(
        demo_dir, "SELECT MIN(booking_date), MAX(booking_date), COUNT(*) FROM transactions"
    )[0]
    assert lo >= (TODAY - timedelta(days=364)).isoformat() and hi <= TODAY.isoformat()
    assert n > 400
    salary = rows(
        demo_dir, "SELECT amount FROM transactions WHERE counterparty = 'Musterfirma GmbH'"
    )
    assert len(salary) >= 11 and all(
        Decimal("3900") <= Decimal(a) <= Decimal("3912") for (a,) in salary
    )
    assert rows(demo_dir, "SELECT COUNT(*) FROM transactions WHERE status = 'pending'")[0][0] == 4
    assert rows(
        demo_dir,
        "SELECT original_amount, original_currency FROM transactions"
        " WHERE original_currency = 'USD'",
    ) == [("-20.00", "USD")]
    isin = rows(demo_dir, "SELECT DISTINCT isin FROM transactions WHERE isin IS NOT NULL")
    assert isin == [("IE00BK5BQT80",)]
    cats = {c for (c,) in rows(demo_dir, "SELECT DISTINCT category FROM transactions")}
    assert {
        "Groceries",
        "Rent",
        "Utilities",
        "Transport",
        "Travel",
        "Dining",
        "Shopping",
        "Subscriptions",
        "Income",
        "Savings",
        "Investing",
        "Health",
    } <= cats


def test_deterministic_and_idempotent(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        with closing(db.connect(d)) as conn:
            demo.build(conn, TODAY, 7)
    q = "SELECT account_id, id, booking_date, amount FROM transactions ORDER BY 1, 2"
    assert rows(a, q) == rows(b, q)
    with closing(db.connect(a)) as conn:
        counts = demo.build(conn, TODAY, 7)
    assert sum(counts.values()) == rows(a, "SELECT COUNT(*) FROM transactions")[0][0]


@pytest.mark.parametrize("today", [date(2026, 7, 1), date(2026, 8, 20), date(2027, 1, 1)])
def test_other_today_values(tmp_path, today):
    with closing(db.connect(tmp_path)) as conn:
        counts = demo.build(conn, today, 1)
    assert counts["c24/giro-0042"] > 20


def test_cli_demo_writes_and_refuses_overwrite(tmp_path, capsys):
    out = str(tmp_path / "d")
    assert cli.main(["demo", "--output-dir", out]) == 0
    assert db.db_path(out).is_file()
    before = db.db_path(out).read_bytes()
    assert cli.main(["demo", "--output-dir", out]) == 1
    assert "already exists" in capsys.readouterr().err
    assert db.db_path(out).read_bytes() == before
