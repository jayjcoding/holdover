"""Who was affected by an outage, and how badly.

Fixed rules rather than a score, so that every rating can be explained in one sentence and
argued with. A rating describes harm right now: it falls as events arrive.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum

PAYMENT_OVERDUE = timedelta(minutes=15)
VERY_LATE = timedelta(hours=1)

PAYMENTS = {
    "payment_intent.succeeded", "charge.succeeded", "checkout.session.completed",
    "invoice.paid", "invoice.payment_succeeded", "orders/paid",
}  # fmt: skip
MONEY_BACK = ("charge.refunded", "charge.dispute.", "refund.", "refunds/", "disputes/")
CHANGES = (
    "orders/", "fulfillments/", "customer.subscription.", "payment_intent.payment_failed",
    "invoice.payment_failed", "charge.failed",
)  # fmt: skip

NO_DECIMALS = {"BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND",
               "VUV", "XAF", "XOF", "XPF"}  # fmt: skip


class Level(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3

    @property
    def word(self) -> str:
        return self.name.capitalize()


@dataclass(frozen=True)
class Leg:
    """One event's journey to one app, as far as harm is concerned."""

    event_id: int
    event_type: str | None
    app: str
    customer: str | None  # lower-cased email
    received_at: datetime
    arrived_at: datetime | None = None
    gave_up: bool = False


@dataclass(frozen=True)
class Rating:
    level: Level
    reason: str
    leg: Leg

    @property
    def is_open(self) -> bool:
        return self.leg.arrived_at is None


def rate(leg: Leg, now: datetime) -> Rating:
    level, reason = _judge(leg, now)
    return Rating(level, reason, leg)


def _judge(leg: Leg, now: datetime) -> tuple[Level, str]:
    kind = _kind(leg.event_type)
    if leg.arrived_at is not None:
        if kind == "payment" and leg.arrived_at - leg.received_at > VERY_LATE:
            return Level.MEDIUM, "A payment that arrived over an hour late"
        return Level.LOW, "It has arrived"
    if leg.customer is None:
        return Level.LOW, "No customer is involved"
    if kind == "payment":
        if leg.gave_up:
            return Level.HIGH, f"They paid, and {leg.app} did not accept the event"
        if now - leg.received_at > PAYMENT_OVERDUE:
            return Level.HIGH, f"They paid over 15 minutes ago and {leg.app} does not know"
        return Level.MEDIUM, f"They paid in the last 15 minutes and {leg.app} does not know"
    if kind == "money back":
        if leg.gave_up:
            return Level.HIGH, f"A refund or dispute that {leg.app} did not accept"
        return Level.MEDIUM, f"A refund or dispute that {leg.app} does not know about"
    if kind == "change":
        return Level.MEDIUM, f"A change that {leg.app} does not know about"
    return Level.MEDIUM, "We do not know this type of event, so we do not call it Low"


def _kind(event_type: str | None) -> str:
    if event_type in PAYMENTS:
        return "payment"
    if event_type and event_type.startswith(MONEY_BACK):
        return "money back"
    if event_type and event_type.startswith(CHANGES):
        return "change"
    return "unknown"


@dataclass(frozen=True)
class Affected:
    customer: str
    ratings: list[Rating]  # worst first

    @property
    def worst(self) -> Rating:
        return self.ratings[0]

    @property
    def level(self) -> Level:
        return self.worst.level


def affected(legs: Iterable[Leg], now: datetime) -> tuple[list[Affected], int]:
    """Customers, worst first, and how many events name no customer at all.

    Within a level: turned away before still waiting, then whoever has waited longest. Money
    does not rank people. Amounts in different currencies cannot be compared, and a small order
    matters just as much to the person who placed it.
    """
    by_customer: dict[str, list[Rating]] = {}
    nameless = set()
    for leg in legs:
        if leg.customer is None:
            nameless.add(leg.event_id)
        else:
            by_customer.setdefault(leg.customer, []).append(rate(leg, now))
    people = [Affected(who, sorted(ratings, key=_urgency)) for who, ratings in by_customer.items()]
    return sorted(people, key=lambda person: _urgency(person.worst)), len(nameless)


def _urgency(rating: Rating):
    leg = rating.leg
    return (-rating.level, not rating.is_open, not leg.gave_up, leg.received_at, leg.event_id)


def money(amount_minor: int, currency: str) -> str:
    currency = currency.upper()
    if currency in NO_DECIMALS:
        return f"{amount_minor:,} {currency}"
    return f"{amount_minor / 100:,.2f} {currency}"
