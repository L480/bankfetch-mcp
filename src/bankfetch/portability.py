import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import db
from .csvio import write_rows


@dataclass
class ExportRow:
    account: str
    total: int


def export_csv(conn: sqlite3.Connection, dest: Path) -> list[ExportRow]:
    out: list[ExportRow] = []
    for acct in db.list_accounts(conn):
        rows = db.read_account(conn, acct["id"])
        bank, slug = str(acct["id"]).split("/", 1)
        write_rows(dest / bank / f"{slug}.csv", rows)
        out.append(ExportRow(acct["id"], len(rows)))
    return out
