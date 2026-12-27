"""Deciding whether an app is up, down, or needs us to go gently.

Pure functions: given what we believed and what just happened, what do we believe now?

While an app is down we stop sending and hold its events. One held event at a time is used to
check on it. When a check gets through, the rest are released, a few at first and then more, so
that an app which has just got back up is not knocked over by its own backlog.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

# An app is down after this many failures in a row. They must come from several different
# events, so that one event the app chokes on can never stop the others.
FAILURES_WHEN_DOWN = 5
EVENTS_WHEN_DOWN = 3

# How often to check on an app that is down: (for the first ..., every ...).
CHECK_EVERY = [
    (timedelta(minutes=10), timedelta(seconds=30)),
    (timedelta(hours=1), timedelta(minutes=1)),
    (timedelta.max, timedelta(minutes=5)),
]

LONGEST_HOLD = timedelta(hours=1)


@dataclass(frozen=True)
class Health:
    down_since: datetime | None = None
    failing_since: datetime | None = None
    failures: int = 0
    failing_events: tuple[int, ...] = ()
    next_check_at: datetime | None = None
    hold_until: datetime | None = None
    slots_now: int | None = None  # None means all of them

    @property
    def is_down(self) -> bool:
        return self.down_since is not None


def answered(health: Health, max_slots: int) -> Health:
    """The app gave a proper answer, even if that answer was no to this one event."""
    if health.is_down:
        return Health(slots_now=1 if max_slots > 1 else None)
    slots = None if health.slots_now is None else health.slots_now + 1
    return Health(
        hold_until=health.hold_until,
        slots_now=None if slots is None or slots >= max_slots else slots,
    )


def failed(health: Health, now: datetime, event_id: int, max_slots: int) -> Health:
    """The app could not be reached, broke, or did not answer in time."""
    if health.is_down:
        return health  # a request from before we noticed; it tells us nothing new
    events = health.failing_events
    if event_id not in events and len(events) < EVENTS_WHEN_DOWN:
        events = (*events, event_id)
    since = health.failing_since or now
    failures = health.failures + 1
    if failures >= FAILURES_WHEN_DOWN and len(events) >= EVENTS_WHEN_DOWN:
        return Health(down_since=since, next_check_at=now + check_wait(now - since))
    return replace(
        health,
        failing_since=since,
        failures=failures,
        failing_events=events,
        # Only when already easing in: one failure from a healthy app is no reason to slow down.
        slots_now=None if health.slots_now is None else max(1, health.slots_now // 2),
    )


def check_failed(health: Health, now: datetime) -> Health:
    """We checked on an app that is down, and it still is."""
    if not health.is_down:
        return health  # another answer got through while this check was running
    return replace(health, next_check_at=now + check_wait(now - health.down_since))


def asked_to_wait(health: Health, now: datetime, wait: timedelta, max_slots: int) -> Health:
    """The app is up but told us to slow down."""
    until = now + min(max(wait, timedelta(0)), LONGEST_HOLD)
    slots = health.slots_now or max_slots
    return Health(
        hold_until=max(until, health.hold_until or until),
        slots_now=max(1, slots // 2) if max_slots > 1 else None,
    )


def check_wait(down_for: timedelta) -> timedelta:
    return next(every for within, every in CHECK_EVERY if down_for < within)
