from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from holdover import impact
from holdover.impact import Leg, Level

NOW = datetime(2027, 1, 1, 9, 0, tzinfo=UTC)


def leg(event_type="payment_intent.succeeded", ago=30, **changes):
    values = {
        "event_id": 1, "app": "Storefront", "customer": "maya@example.com",
        "received_at": NOW - timedelta(minutes=ago),
    }  # fmt: skip
    return Leg(event_type=event_type, **(values | changes))


@pytest.mark.parametrize(
    ("given", "level"),
    [
        (leg(ago=16), Level.HIGH),
        (leg(ago=14), Level.MEDIUM),
        (leg(ago=1, gave_up=True), Level.HIGH),
        (leg("orders/paid", ago=16), Level.HIGH),
        (leg("charge.refunded", gave_up=True), Level.HIGH),
        (leg("charge.dispute.created", gave_up=True), Level.HIGH),
        (leg("charge.refunded", ago=600), Level.MEDIUM),
        (leg("orders/cancelled", gave_up=True), Level.MEDIUM),
        (leg("payment_intent.payment_failed"), Level.MEDIUM),
        (leg("something.new"), Level.MEDIUM),
        (leg(None), Level.MEDIUM),
        (leg("push", customer=None, gave_up=True), Level.LOW),
        (leg(ago=90, arrived_at=NOW - timedelta(minutes=31)), Level.LOW),
        (leg(ago=90, arrived_at=NOW - timedelta(minutes=29)), Level.MEDIUM),
        (leg("orders/updated", ago=900, arrived_at=NOW), Level.LOW),
    ],
)
def test_levels(given, level):
    rating = impact.rate(given, NOW)
    assert rating.level is level
    assert rating.reason


def test_the_worst_app_decides():
    ok = leg(app="Ledger", arrived_at=NOW)
    people, _ = impact.affected([ok, leg()], NOW)
    assert people[0].worst.leg.app == "Storefront" and people[0].level is Level.HIGH


def test_one_row_per_person_however_many_events():
    legs = [leg(), leg("orders/paid", event_id=2), leg("orders/updated", event_id=3)]
    people, nameless = impact.affected([*legs, leg("push", event_id=4, customer=None)], NOW)
    assert len(people) == 1 and len(people[0].ratings) == 3
    assert nameless == 1


def test_order_is_level_then_turned_away_then_longest_wait():
    base = leg()
    legs = [
        replace(leg("orders/updated"), customer="medium"),
        replace(base, customer="recent"),
        replace(leg(ago=50), customer="longest"),
        replace(leg(ago=20, gave_up=True), customer="turned away"),
        replace(leg(arrived_at=NOW), customer="fine"),
    ]
    people, _ = impact.affected(legs, NOW)
    assert [p.customer for p in people] == ["turned away", "longest", "recent", "medium", "fine"]


def test_money():
    assert impact.money(8400, "usd") == "84.00 USD"
    assert impact.money(1234567, "eur") == "12,345.67 EUR"
    assert impact.money(8400, "jpy") == "8,400 JPY"
