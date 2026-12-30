"""The line drawn for each app: every event placed at the moment it arrived here.

A dark bar reached the app in time, a grey one reached it late, and a coloured one has not reached
it yet. An outage shows up as a coloured stretch that fades to grey as it heals.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from psycopg import AsyncConnection

COLUMNS = 72
LATE_AFTER = timedelta(minutes=1)
KINDS = {"arrived": "arrived", "late": "arrived late", "held": "held here",
         "gave_up": "not accepted"}  # fmt: skip
SMALLEST = 0.18  # so that a single event can still be seen
FULL_HEIGHT = 4  # a bar is never full height for fewer events than this

CALM = timedelta(hours=1)
LEAST_AROUND, MOST_AROUND = timedelta(minutes=1), timedelta(minutes=20)


@dataclass(frozen=True)
class Bar:
    kind: str
    left: float  # everything is a share of the whole, from 0 to 1
    bottom: float
    height: float


def bars(counts: Counter, columns: int, tallest: int) -> list[Bar]:
    """Stack {(column, kind): events}. Pass the same `tallest` for every app so they compare."""
    drawn = []
    for column in sorted({column for column, _ in counts}):
        bottom = 0.0
        for kind in KINDS:
            if number := counts[column, kind]:
                height = min(max(number / tallest, SMALLEST), 1 - bottom)
                drawn.append(Bar(kind, column / columns, bottom, height))
                bottom += height
    return drawn


def share(at: datetime, start: datetime, end: datetime) -> float:
    return min(max((at - start) / (end - start), 0.0), 1.0)


def window(
    now: datetime, down: datetime | None = None, back: datetime | None = None
) -> tuple[datetime, datetime]:
    """What to show: an outage with as much again on each side, or else the last hour."""
    if down is None:
        return now - CALM, now
    around = min(max((back or now) - down, LEAST_AROUND), MOST_AROUND)
    return down - around, min(now, back + around) if back else now


async def draw(
    conn: AsyncConnection,
    workspace_id: int,
    now: datetime,
    down: datetime | None = None,
    back: datetime | None = None,
    app_id: int | None = None,
) -> dict | None:
    """One row per app we still have, plus `app_id`. None when nothing arrived in that time."""
    start, end = window(now, down, back)
    values = {
        "workspace": workspace_id, "start": start, "end": end, "app": app_id, "late": LATE_AFTER,
        "columns": COLUMNS, "span": (end - start).total_seconds() / COLUMNS,
    }  # fmt: skip
    found = await conn.execute(
        """
        SELECT d.id, d.name,
               ARRAY(SELECT ARRAY[i.began_at, coalesce(i.back_at, %(end)s)] FROM incidents i
                     WHERE i.destination_id = d.id AND i.began_at < %(end)s
                       AND coalesce(i.back_at, %(end)s) > %(start)s) AS outages
        FROM destinations d
        WHERE d.workspace_id = %(workspace)s AND (d.removed_at IS NULL OR d.id = %(app)s)
        ORDER BY d.id
        """,
        values,
    )
    apps = await found.fetchall()
    found = await conn.execute(
        """
        SELECT v.destination_id AS app_id, count(*) AS n,
               least(floor(extract(epoch FROM e.received_at - %(start)s) / %(span)s)::int,
                     %(columns)s - 1) AS col,
               CASE WHEN v.first_delivered_at - e.received_at > %(late)s THEN 'late'
                    WHEN v.first_delivered_at IS NOT NULL THEN 'arrived'
                    WHEN v.state = 'gave_up' THEN 'gave_up' ELSE 'held' END AS kind
        FROM events e JOIN deliveries v ON v.event_id = e.id
        WHERE e.workspace_id = %(workspace)s AND v.state <> 'cancelled'
          AND e.received_at BETWEEN %(start)s AND %(end)s
        GROUP BY app_id, col, kind
        """,
        values,
    )
    counts = {app["id"]: Counter() for app in apps}
    for row in await found.fetchall():
        if row["app_id"] in counts:
            counts[row["app_id"]][row["col"], row["kind"]] = row["n"]
    if not any(counts.values()):
        return None
    columns = Counter()
    for app, of_app in counts.items():
        for (column, _), n in of_app.items():
            columns[app, column] += n
    tallest = max(FULL_HEIGHT, *columns.values())
    return {
        "start": start,
        "down": down,
        "back": back,
        "down_at": down and share(down, start, end),
        "back_at": back and share(back, start, end),
        "rows": [
            {
                "app": app["name"],
                "bars": bars(counts[app["id"]], COLUMNS, tallest),
                "gaps": [tuple(share(at, start, end) for at in gap) for gap in app["outages"]],
                "words": _in_words(counts[app["id"]]),
            }
            for app in apps
        ],
    }


def _in_words(counts: Counter) -> str:
    totals = Counter()
    for (_, kind), n in counts.items():
        totals[kind] += n
    return ", ".join(f"{totals[k]} {words}" for k, words in KINDS.items() if totals[k]) or "none"
