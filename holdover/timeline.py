"""The line drawn for each app: every event placed at the moment it arrived here.

A dark bar reached the app in time, a grey one reached it late, and a coloured one has not reached
it yet. An outage shows up as a coloured stretch that fades to grey as it heals.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

LATE_AFTER = timedelta(minutes=1)
KINDS = ("arrived", "late", "held", "gave_up")  # drawn from the bottom up
SMALLEST = 0.18  # so that a single event can still be seen


@dataclass(frozen=True)
class Bar:
    kind: str
    left: float  # everything is a share of the whole, from 0 to 1
    bottom: float
    height: float


def kind_of(received_at: datetime, arrived_at: datetime | None, gave_up: bool) -> str:
    if arrived_at is not None:
        return "late" if arrived_at - received_at > LATE_AFTER else "arrived"
    return "gave_up" if gave_up else "held"


def bars(
    marks: Iterable[tuple[datetime, str]],
    start: datetime,
    end: datetime,
    columns: int,
    tallest: int | None = None,
) -> list[Bar]:
    """Stack events into columns. Pass the same `tallest` for every app so they compare."""
    counts = count(marks, start, end, columns)
    tallest = tallest or max(Counter(c for c, _ in counts.elements()).values(), default=1)
    drawn = []
    for column in sorted({column for column, _ in counts}):
        bottom = 0.0
        for kind in KINDS:
            if number := counts[column, kind]:
                height = min(max(number / tallest, SMALLEST), 1 - bottom)
                drawn.append(Bar(kind, column / columns, bottom, height))
                bottom += height
    return drawn


def count(marks, start: datetime, end: datetime, columns: int) -> Counter:
    span = (end - start) / columns
    return Counter(
        (min(int((at - start) / span), columns - 1), kind)
        for at, kind in marks
        if start <= at <= end
    )


def share(at: datetime, start: datetime, end: datetime) -> float:
    return min(max((at - start) / (end - start), 0.0), 1.0)
