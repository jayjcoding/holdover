"""Outages: when an app stopped accepting events, which events were caught, and who was affected.

An incident is opened and closed in the same transaction that decides the app is down or back,
so the two can never disagree. Nothing about harm is stored: it is worked out when asked for.
"""

from dataclasses import replace
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from . import history, impact
from .impact import Level

REOPEN_WITHIN = timedelta(minutes=5)  # failing again this soon is the same trouble
STILL_NEWS = timedelta(hours=12)
MOST_LISTED = 100
MOST_RATED = 5000

_SUMMARY = """
    SELECT i.*, d.name AS app, d.removed_at, d.paused_at, now() AS now,
           greatest(0, ceil(extract(epoch FROM d.next_check_at - now())))::int AS check_in_s,
           caught.*
    FROM incidents i JOIN destinations d ON d.id = i.destination_id
    CROSS JOIN LATERAL (
        SELECT count(*) AS held,
               count(*) FILTER (WHERE v.state = 'delivered') AS arrived,
               count(*) FILTER (WHERE v.state = 'gave_up') AS gave_up,
               count(*) FILTER (WHERE v.state IN ('pending', 'sending')) AS going,
               count(*) FILTER (WHERE v.state = 'cancelled') AS cancelled,
               count(DISTINCT e.customer_email) AS people,
               max(v.first_delivered_at) AS last_arrived_at,
               max(v.finished_at) FILTER (WHERE v.state = 'gave_up') AS last_gave_up_at
        FROM deliveries v JOIN events e ON e.id = v.event_id WHERE v.incident_id = i.id
    ) caught
"""


# Opening and closing


async def begin(
    conn: AsyncConnection, app_id: int, since: datetime, outcome: str, status: int | None
) -> None:
    """The app has just been found to be down. Its queue is caught up in the incident."""
    found = await conn.execute(
        """
        UPDATE incidents
        SET back_at = NULL, reopened = reopened + 1,
            -- She was told it was over, and it is not. Start again, waiting as long as before.
            watch_from = CASE WHEN told_back_at IS NULL THEN watch_from ELSE %(since)s END,
            told_at = CASE WHEN told_back_at IS NULL THEN told_at END,
            told_back_at = NULL
        WHERE id = (SELECT id FROM incidents WHERE destination_id = %(app)s
                    ORDER BY id DESC LIMIT 1)
          AND back_at > now() - %(within)s
        RETURNING id
        """,
        {"app": app_id, "since": since, "within": REOPEN_WITHIN},
    )
    incident = await found.fetchone()
    if incident is None:
        made = await conn.execute(
            "INSERT INTO incidents (destination_id, began_at, watch_from, outcome, status)"
            " VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (app_id, since, since, outcome, status),
        )
        incident = await made.fetchone()
    await _catch(conn, app_id, incident["id"])


async def end(conn: AsyncConnection, app_id: int) -> None:
    found = await conn.execute(
        "UPDATE incidents SET back_at = now() WHERE destination_id = %s AND back_at IS NULL"
        " RETURNING id",
        (app_id,),
    )
    if incident := await found.fetchone():
        # Events are caught as they arrive. This finds any that was being stored at the very
        # moment the incident began.
        await _catch(conn, app_id, incident["id"])


async def _catch(conn: AsyncConnection, app_id: int, incident_id: int) -> None:
    await conn.execute(
        "UPDATE deliveries SET incident_id = %s WHERE destination_id = %s"
        " AND state IN ('pending', 'sending') AND incident_id IS NULL",
        (incident_id, app_id),
    )


# Looking back


async def listed(conn: AsyncConnection, workspace_id: int) -> list[dict]:
    found = await conn.execute(
        f"{_SUMMARY} WHERE d.workspace_id = %s ORDER BY i.id DESC LIMIT %s",
        (workspace_id, MOST_LISTED),
    )
    return await found.fetchall()


async def news(conn: AsyncConnection, workspace_id: int) -> dict | None:
    """The one incident worth mentioning on the first page, if there is one."""
    found = await conn.execute(
        f"""
        {_SUMMARY}
        WHERE d.workspace_id = %s AND d.removed_at IS NULL
          AND (i.back_at IS NULL OR i.back_at > now() - %s)
        ORDER BY i.back_at IS NULL DESC, i.id DESC LIMIT 1
        """,
        (workspace_id, STILL_NEWS),
    )
    incident = await found.fetchone()
    if incident and incident["held"] > incident["arrived"]:
        incident |= await harm(conn, incident)
    return incident


async def one(conn: AsyncConnection, workspace_id: int, incident_id: int) -> dict | None:
    found = await conn.execute(
        f"{_SUMMARY} WHERE d.workspace_id = %s AND i.id = %s", (workspace_id, incident_id)
    )
    incident = await found.fetchone()
    if incident is None:
        return None
    incident |= await harm(conn, incident)
    incident["answer"] = await _last_answer(conn, incident_id) if incident["gave_up"] else None
    incident["why"] = why(incident["outcome"], incident["status"])
    incident["story"] = story(incident)
    return incident


async def harm(conn: AsyncConnection, incident: dict) -> dict:
    """Everyone affected, worst first, with the events behind each rating."""
    found = await conn.execute(
        f"""
        SELECT {history.EVENT_COLUMNS}, v.first_delivered_at, v.state
        FROM deliveries v JOIN events e ON e.id = v.event_id JOIN sources s ON s.id = e.source_id
        WHERE v.incident_id = %s ORDER BY v.id LIMIT %s
        """,
        (incident["id"], MOST_RATED),
    )
    rows = await found.fetchall()
    legs = [
        impact.Leg(
            event_id=row["id"],
            event_type=row["type"],
            app=incident["app"],
            customer=row["customer_email"],
            received_at=row["received_at"],
            arrived_at=row["first_delivered_at"],
            gave_up=row["state"] == "gave_up",
        )
        for row in rows
        if row["state"] != "cancelled"
    ]
    affected, nameless = impact.affected(legs, incident["now"])
    return {
        "affected": affected,
        "nameless": nameless,
        "levels": {
            level: sum(person.level is level for person in affected) for level in reversed(Level)
        },
        "events": {row["id"]: history.describe(row) for row in rows},
        "not_rated": incident["held"] - len(rows),
    }


async def stuck(conn: AsyncConnection, workspace_id: int, incident_id: int) -> tuple:
    """The app, and the events it never accepted. For sending them again."""
    found = await conn.execute(
        """
        SELECT i.destination_id, array_remove(array_agg(v.event_id), NULL) AS events
        FROM incidents i JOIN destinations d ON d.id = i.destination_id
        LEFT JOIN deliveries v ON v.incident_id = i.id AND v.state = 'gave_up'
        WHERE i.id = %s AND d.workspace_id = %s GROUP BY i.id
        """,
        (incident_id, workspace_id),
    )
    row = await found.fetchone()
    return (row["destination_id"], row["events"]) if row else (None, [])


async def _last_answer(conn: AsyncConnection, incident_id: int) -> dict | None:
    found = await conn.execute(
        """
        SELECT a.outcome, a.status, a.response_body FROM attempts a
        JOIN deliveries v ON v.id = a.delivery_id
        WHERE v.incident_id = %s AND v.state = 'gave_up' AND a.finished_at IS NOT NULL
        ORDER BY a.id DESC LIMIT 1
        """,
        (incident_id,),
    )
    row = await found.fetchone()
    if row is None:
        return None
    text = " ".join(bytes(row["response_body"] or b"").decode("utf-8", "replace").split())
    return {"status": row["status"], "text": text if len(text) <= 120 else text[:119] + "…"}


# In words


def why(outcome: str | None, status: int | None) -> str:
    match outcome:
        case "failed":
            return f"It was answering {status}."
        case "timed_out":
            return "It was not answering in time."
        case "unreachable":
            return "We could not connect to it."
        case "redirected":
            return f"It was pointing us to another address ({status})."
    return ""


def story(incident: dict) -> list[tuple[datetime, str]]:
    app, back = incident["app"], incident["back_at"]
    lines = [
        (incident["began_at"], f"{app} failed for the first time."),
        (
            incident["noticed_at"],
            "It kept failing, so we stopped sending and began holding its events.",
        ),
    ]
    if incident["told_at"]:
        lines.append((incident["told_at"], "Sent you an alert."))
    if back and incident["removed_at"] and incident["removed_at"] <= back:
        lines.append((back, f"You removed {app}."))
    elif back:
        again = f" It had come back {_times(incident['reopened'])} before and failed again."
        lines.append((back, f"{app} was back." + (again if incident["reopened"] else "")))
    if incident["last_gave_up_at"]:
        n = incident["gave_up"]
        events = "event" if n == 1 else "events"
        words = f"Stopped trying {n:,} {events} that {app} did not accept."
        lines.append((incident["last_gave_up_at"], words))
    if back and incident["last_arrived_at"] and not incident["going"]:
        n = incident["arrived"]
        lines.append(
            (incident["last_arrived_at"], f"The last of {n:,} late events arrived.")
            if n > 1
            else (incident["last_arrived_at"], "The late event arrived.")
        )
    return sorted(lines, key=lambda line: line[0])


def _times(n: int) -> str:
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


def was(person: impact.Affected) -> Level:
    """The worst it got for someone, including just before each of their events arrived."""
    return max(
        rating.level
        if rating.is_open
        else impact.rate(replace(rating.leg, arrived_at=None), rating.leg.arrived_at).level
        for rating in person.ratings
    )
