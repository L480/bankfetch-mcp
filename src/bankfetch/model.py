import hashlib
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

Json = dict[str, Any]

COLUMNS = (
    "id",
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


@dataclass
class Txn:
    id: str = ""
    booking_date: str = ""
    value_date: str = ""
    amount: str = ""
    currency: str = ""
    status: str = "booked"
    type: str = ""
    counterparty: str = ""
    description: str = ""
    category: str = ""
    original_amount: str = ""
    original_currency: str = ""
    isin: str = ""
    quantity: str = ""

    def to_row(self) -> list[str]:
        return [getattr(self, c) for c in COLUMNS]


@dataclass
class AccountData:
    slug: str
    name: str
    txns: list[Txn]


def fmt_amount(value: Decimal | str | int, *, negate: bool = False) -> str:
    d = Decimal(str(value))
    if negate:
        d = -d
    if d == 0:
        d = abs(d)
    return format(d, "f")


def parse_iso(text: str) -> date | None:
    try:
        return date.fromisoformat(text[:10]) if text else None
    except ValueError:
        return None


_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def slugify(text: str) -> str:
    text = text.lower().translate(_UMLAUTS)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def hash_id(account: str, t: Txn, occurrence: int) -> str:
    raw = "\x1f".join(
        [account, t.booking_date, t.amount, t.counterparty, t.description, str(occurrence)]
    )
    return "h:" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def hash_key(t: Txn) -> tuple[str, ...]:
    return (t.booking_date, t.amount, t.counterparty, t.description)


def assign_ids(account: str, txns: list[Txn]) -> list[Txn]:
    seen: dict[tuple[str, ...], int] = {}
    for t in txns:
        if t.id:
            continue
        key = hash_key(t)
        idx = seen.get(key, 0)
        seen[key] = idx + 1
        t.id = hash_id(account, t, idx)
    return txns
