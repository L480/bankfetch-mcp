import csv
from contextlib import closing

import pytest

from bankfetch import cli, db, portability
from bankfetch.csvio import write_rows
from bankfetch.model import Txn, assign_ids


def row(**kw):
    base = {"booking_date": "2026-01-10", "amount": "-5.00", "currency": "EUR", "status": "booked"}
    return Txn(**{**base, **kw})


def seed(out):
    with closing(db.connect(out)) as conn:
        db.upsert_account(conn, "hanseatic", "credit-card-1234", "Card")
        db.upsert_account(conn, "amex", "card-12345", "Card")
        db.merge_account(
            conn,
            "hanseatic/credit-card-1234",
            assign_ids("hanseatic/credit-card-1234", [row(description="coffee"), row()]),
        )
        db.merge_account(conn, "amex/card-12345", [row(id="a1")])


def test_export_writes_one_csv_per_account(tmp_path):
    seed(tmp_path / "out")
    with closing(db.connect(tmp_path / "out")) as conn:
        res = portability.export_csv(conn, tmp_path / "exp")
    assert {r.account: r.total for r in res} == {
        "amex/card-12345": 1,
        "hanseatic/credit-card-1234": 2,
    }
    with (tmp_path / "exp" / "amex" / "card-12345.csv").open() as fh:
        assert next(csv.reader(fh, delimiter=";"))[0] == "id"


def test_csv_write_failure_leaves_no_temp_file(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("os.fsync", boom)
    with pytest.raises(OSError, match="disk full"):
        write_rows(tmp_path / "x" / "a.csv", [row(id="1")])
    assert list((tmp_path / "x").iterdir()) == []


def test_cli_commands(tmp_path, capsys):
    out = str(tmp_path / "out")
    seed(tmp_path / "out")
    assert (
        cli.main(
            [
                "account",
                "describe",
                "amex/card-12345",
                "shared household account",
                "--output-dir",
                out,
            ]
        )
        == 0
    )
    assert cli.main(["account", "list", "--output-dir", out]) == 0
    listing = capsys.readouterr().out
    assert "amex/card-12345" in listing and "shared household account" in listing
    assert cli.main(["account", "describe", "x/y", "t", "--output-dir", out]) == 2
    assert cli.main(["export", "csv", str(tmp_path / "e"), "--output-dir", out]) == 0
    assert "total 2" in capsys.readouterr().out
    assert (tmp_path / "e" / "hanseatic" / "credit-card-1234.csv").is_file()
    assert cli.main(["account", "list", "--output-dir", str(tmp_path / "none")]) == 2


def test_cli_output_dir_from_env(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BANKFETCH_OUTPUT_DIR", str(tmp_path))
    with closing(db.connect(tmp_path)) as conn:
        db.upsert_account(conn, "b", "x", "X")
    assert cli.main(["account", "list"]) == 0
    assert "b/x" in capsys.readouterr().out


def test_import_csv_is_gone(capsys):
    with pytest.raises(SystemExit):
        cli.main(["db", "import-csv", "/nowhere"])
    capsys.readouterr()
