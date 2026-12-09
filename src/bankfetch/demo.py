import random
import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from . import db
from .model import Txn, assign_ids, fmt_amount

DEFAULT_SEED = 2416
ISIN = "IE00BK5BQT80"
ETF = "Vanguard FTSE All-World"

GIRO = "c24/giro-0042"
HOLIDAY = "c24/pocket-holiday"
HOUSEHOLD = "c24/pocket-household"
CARD = "hanseatic/credit-card-1234"
AMEX = "amex/card-12345"
BROKER = "scalable/cash-account"
OVERNIGHT = "scalable/overnight"

ACCOUNTS = (
    (GIRO, "C24 checking account", "Main checking account, salary comes in here"),
    (HOLIDAY, "C24 pocket Holiday", "Savings pocket for travel"),
    (HOUSEHOLD, "C24 pocket Household", "Shared household account with my partner"),
    (CARD, "Hanseatic credit card 1234", "Everyday credit card"),
    (AMEX, "AMEX card 12345", "Amex Gold, travel and online shopping"),
    (BROKER, "Scalable broker cash account", "Broker cash account, ETF savings plan"),
    (OVERNIGHT, "Scalable overnight money", ""),
)

GROCERS = ("REWE Markt", "EDEKA Center", "dm-drogerie markt")
DISCOUNTERS = ("Aldi Nord", "Lidl")
RESTAURANTS = ("Restaurant Zur Linde", "Pizzeria Da Marco", "Cafe Beispiel", "Lieferando")
FUNDING = "C24 checking account"


def _money(rng: random.Random, low: int, high: int) -> Decimal:
    return Decimal(rng.randint(low * 100, high * 100)) / 100


def _txn(
    day: date,
    amount: Decimal | str,
    counterparty: str,
    kind: str,
    category: str = "",
    description: str = "",
    status: str = "booked",
    **extra: str,
) -> Txn:
    return Txn(
        booking_date=day.isoformat(),
        value_date=day.isoformat(),
        amount=fmt_amount(amount),
        currency="EUR",
        status=status,
        type=kind,
        counterparty=counterparty,
        description=description or counterparty,
        category=category,
        **extra,
    )


def _clamp(day: date, start: date, end: date) -> date:
    return min(max(day, start), end)


class _Ledger:
    def __init__(self) -> None:
        self.rows: dict[str, list[Txn]] = defaultdict(list)
        self.card_spend: dict[str, dict[tuple[int, int], Decimal]] = {
            CARD: defaultdict(Decimal),
            AMEX: defaultdict(Decimal),
        }

    def add(self, aid: str, txn: Txn) -> None:
        self.rows[aid].append(txn)
        if aid in self.card_spend and txn.status == "booked" and Decimal(txn.amount) < 0:
            d = date.fromisoformat(txn.booking_date)
            self.card_spend[aid][d.year, d.month] += -Decimal(txn.amount)

    def transfer(
        self, day: date, src: str, dst: str, amount: str, src_label: str, dst_label: str
    ) -> None:
        cat = "Savings" if dst in (HOLIDAY, BROKER, OVERNIGHT) else ""
        self.add(src, _txn(day, f"-{amount}", dst_label, "Transfer", cat, f"To {dst_label}"))
        self.add(dst, _txn(day, amount, src_label, "Transfer", cat, f"From {src_label}"))


def _monthly(led: _Ledger, day: date, rng: random.Random, month_index: int, first: bool) -> None:
    dom = day.day
    fixed = {
        1: (GIRO, "-1250.00", "Hausverwaltung Beispiel", "Standing order", "Rent", "Rent"),
        3: (GIRO, "-29.90", "FitnessWerk Beispiel", "Direct debit", "Health", "Gym membership"),
        5: (
            GIRO,
            "-89.00",
            "Stadtwerke Musterstadt",
            "Direct debit",
            "Utilities",
            "Electricity and gas, advance payment",
        ),
        8: (
            GIRO,
            "-39.95",
            "Telekom Deutschland GmbH",
            "Direct debit",
            "Utilities",
            "Mobile and internet",
        ),
        12: (CARD, "-13.99", "Netflix", "Card payment", "Subscriptions", "Netflix subscription"),
        14: (CARD, "-10.99", "Spotify", "Card payment", "Subscriptions", "Spotify Premium"),
    }
    if dom in fixed:
        aid, amount, who, kind, cat, desc = fixed[dom]
        led.add(aid, _txn(day, amount, who, kind, cat, desc))
    if dom == 2:
        led.transfer(day, GIRO, BROKER, "250.00", FUNDING, "Scalable Capital")
    if dom == 4:
        price = Decimal(128) + Decimal(month_index) * Decimal("1.35") + _money(rng, 0, 3)
        qty = (Decimal(250) / price).quantize(Decimal("0.0001"), ROUND_HALF_EVEN)
        led.add(
            BROKER,
            _txn(
                day,
                "-250.00",
                ETF,
                "Savings plan",
                "Investing",
                f"Savings plan {ETF}",
                isin=ISIN,
                quantity=str(qty),
            ),
        )
    if dom == 27:
        salary = Decimal("3900.00") + _money(rng, 0, 12)
        led.add(GIRO, _txn(day, salary, "Musterfirma GmbH", "Transfer", "Income", "Salary"))
    if dom == 28:
        led.transfer(day, GIRO, HOLIDAY, "300.00", FUNDING, "C24 pocket Holiday")
        led.transfer(day, GIRO, HOUSEHOLD, "200.00", FUNDING, "C24 pocket Household")
        led.add(
            HOUSEHOLD,
            _txn(day, "400.00", "Partner Beispiel", "Transfer", "", "Household contribution"),
        )
    if dom == 1 and not first:
        led.add(
            OVERNIGHT,
            _txn(day, _money(rng, 9, 14), "Scalable Capital", "Interest", "Income", "Interest"),
        )
    if first:
        led.add(
            OVERNIGHT,
            _txn(day, "5000.00", FUNDING, "Transfer", "Savings", f"From {FUNDING}"),
        )


def _weekly(led: _Ledger, day: date, rng: random.Random, month_index: int) -> None:
    dom, wd = day.day, day.weekday()
    if wd == 5:
        shop = GROCERS[rng.randrange(len(GROCERS))]
        cat = "Health" if shop.startswith("dm") else "Groceries"
        amount = -_money(rng, 28, 96)
        led.add(GIRO, _txn(day, amount, shop, "Card payment", cat, f"Card payment {shop}"))
    if wd == 2:
        shop = DISCOUNTERS[rng.randrange(len(DISCOUNTERS))]
        amount = -_money(rng, 18, 64)
        led.add(
            HOUSEHOLD, _txn(day, amount, shop, "Card payment", "Groceries", f"Card payment {shop}")
        )
    if wd == 4 and rng.random() < 0.8:
        place = RESTAURANTS[rng.randrange(len(RESTAURANTS))]
        amount = -_money(rng, 14, 68)
        led.add(CARD, _txn(day, amount, place, "Card payment", "Dining", f"Card payment {place}"))
    if dom in (9, 22):
        amount = -_money(rng, 19, 79)
        led.add(
            CARD, _txn(day, amount, "Deutsche Bahn", "Card payment", "Transport", "Train ticket")
        )
    if dom in (6, 17, 24) and rng.random() < 0.7:
        amount = -_money(rng, 9, 149)
        led.add(AMEX, _txn(day, amount, "Amazon.de", "Card payment", "Shopping", "Online order"))
    if dom == 19 and month_index % 3 == 0:
        amount = -_money(rng, 8, 35)
        led.add(GIRO, _txn(day, amount, "Apotheke am Markt", "Card payment", "Health", "Pharmacy"))


def _summer(led: _Ledger, rng: random.Random, start: date, today: date) -> None:
    summer = date(today.year, 7, 10)
    if summer > today:
        summer = date(today.year - 1, 7, 10)
    for days, name, amount in (
        (-22, "Lufthansa", "-412.80"),
        (0, "Hotel Seeblick Beispiel", "-684.00"),
    ):
        when = _clamp(summer + timedelta(days=days), start, today)
        led.add(AMEX, _txn(when, amount, name, "Card payment", "Travel", name))
    for days, place, low, high, cat in (
        (1, "Strandcafe Beispiel", 18, 46, "Dining"),
        (3, "Bootsverleih Beispiel", 30, 64, "Travel"),
        (5, "Restaurant Seeblick", 52, 118, "Dining"),
    ):
        when = _clamp(summer + timedelta(days=days), start, today)
        led.add(HOLIDAY, _txn(when, -_money(rng, low, high), place, "Card payment", cat, place))


def _settlements(led: _Ledger, today: date) -> None:
    for aid, dom, label in ((CARD, 15, "Hanseatic Bank"), (AMEX, 20, "American Express")):
        for (year, month), spent in sorted(led.card_spend[aid].items()):
            ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
            when = date(ny, nm, dom)
            if when > today:
                continue
            led.add(
                GIRO,
                _txn(
                    when,
                    -spent,
                    label,
                    "Direct debit",
                    "Credit card settlement",
                    f"{label} monthly settlement",
                ),
            )
            led.add(aid, _txn(when, spent, "Payment received", "Transfer", "", "Payment received"))


def _pending(led: _Ledger, rng: random.Random, today: date) -> None:
    yesterday = today - timedelta(days=1)
    for aid, day, who, cat, low, high in (
        (GIRO, yesterday, "REWE Markt", "Groceries", 20, 60),
        (CARD, today, "Lieferando", "Dining", 15, 40),
        (AMEX, yesterday, "Amazon.de", "Shopping", 20, 90),
        (HOUSEHOLD, today, "Lidl", "Groceries", 10, 30),
    ):
        led.rows[aid].append(
            _txn(day, -_money(rng, low, high), who, "Card payment", cat, who, status="pending")
        )


def _generate(today: date, rng: random.Random) -> dict[str, list[Txn]]:
    start = today - timedelta(days=364)
    led = _Ledger()
    day, month_index = start, 0
    while day <= today:
        if day.day == 1 and day != start:
            month_index += 1
        _monthly(led, day, rng, month_index, first=day == start)
        _weekly(led, day, rng, month_index)
        day += timedelta(days=1)
    _summer(led, rng, start, today)
    led.add(
        AMEX,
        _txn(
            _clamp(today - timedelta(days=41), start, today),
            "-18.43",
            "Example Cloud Inc.",
            "Card payment",
            "Subscriptions",
            "Card payment Example Cloud Inc.",
            original_amount="-20.00",
            original_currency="USD",
        ),
    )
    _settlements(led, today)
    _pending(led, rng, today)
    lo, hi = start.isoformat(), today.isoformat()
    return {
        aid: sorted((t for t in rows if lo <= t.booking_date <= hi), key=lambda t: t.booking_date)
        for aid, rows in led.rows.items()
    }


def build(conn: sqlite3.Connection, today: date, seed: int = DEFAULT_SEED) -> dict[str, int]:
    rows = _generate(today, random.Random(seed))  # noqa: S311
    counts: dict[str, int] = {}
    with db.transaction(conn):
        for aid, name, description in ACCOUNTS:
            bank, slug = aid.split("/", 1)
            db.upsert_account(conn, bank, slug, name)
            txns = assign_ids(aid, rows.get(aid, []))
            counts[aid] = db.merge_account(conn, aid, txns).total
            if description:
                db.describe_account(conn, aid, description)
    return counts
