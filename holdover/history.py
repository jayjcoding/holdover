"""Looking back: finding events, and telling the full story of one."""

import json
from dataclasses import dataclass
from datetime import datetime

from psycopg import AsyncConnection

from . import impact

PAGE = 25
MOST_ATTEMPTS = 100
LONGEST_SHOWN = 200_000  # characters
MASKED = {"authorization", "cookie", "proxy-authorization", "x-api-key"}

EVENT_COLUMNS = """
    e.id, e.type, e.received_at, e.times_received, e.customer_email, e.customer_name,
    e.order_ref, e.amount_minor, e.currency, s.name AS source
"""
# One event's journeys to the apps we still have, or to the one app being asked about.
_LEG = """
    SELECT FROM deliveries v JOIN destinations d ON d.id = v.destination_id
    WHERE v.event_id = e.id AND d.removed_at IS NULL
      AND (%(app)s::bigint IS NULL OR d.id = %(app)s)
"""
STATUS = {
    "gave_up": f"EXISTS ({_LEG} AND v.state = 'gave_up')",
    "waiting": f"EXISTS ({_LEG} AND v.state IN ('pending', 'sending'))",
    "delivered": f"EXISTS ({_LEG}) AND NOT EXISTS ({_LEG} AND v.state <> 'delivered')",
    # Left unsent for some app, or never sent to any.
    "not_sent": f"""(EXISTS ({_LEG} AND v.state = 'cancelled') OR NOT EXISTS (
        SELECT FROM deliveries v JOIN destinations d ON d.id = v.destination_id
        WHERE v.event_id = e.id AND (v.state = 'delivered'
              OR (v.state <> 'cancelled' AND d.removed_at IS NULL))))""",
}
_MATCHES = f"""
    e.workspace_id = %(workspace)s
    AND (%(source)s::bigint IS NULL OR e.source_id = %(source)s)
    AND (%(app)s::bigint IS NULL OR EXISTS ({_LEG}))
    AND (%(q)s = '' OR e.id::text = %(q)s OR e.sender_id = %(q)s
         OR e.order_ref = ltrim(%(q)s, '#')
         OR position(lower(%(q)s) IN
                     lower(concat_ws(' ', e.customer_name, e.customer_email, e.type))) > 0)
"""


@dataclass(frozen=True)
class Filter:
    q: str = ""
    status: str = ""  # a key of STATUS, or empty for all
    app: int | None = None
    source: int | None = None

    def values(self, workspace_id: int) -> dict:
        clean = self.q.replace("\x00", "").strip()
        return {"workspace": workspace_id, "q": clean, "app": self.app, "source": self.source}

    @property
    def matches(self) -> str:
        return f"{_MATCHES} AND {STATUS[self.status]}" if self.status else _MATCHES


async def counts(conn: AsyncConnection, workspace_id: int, wanted: Filter) -> dict:
    """How many events the filter matches in each state, and the newest one it covers.

    These are the same conditions as STATUS, worked out in one pass because this runs every
    couple of seconds. test_counts_agree_with_lists keeps the two in step.
    """
    found = await conn.execute(
        f"""
        WITH matching AS MATERIALIZED (SELECT e.id FROM events e WHERE {_MATCHES}),
        legs AS (
            SELECT v.event_id, v.state, d.removed_at IS NOT NULL AS removed,
                   d.removed_at IS NULL AND (%(app)s::bigint IS NULL OR d.id = %(app)s) AS shown
            FROM deliveries v JOIN destinations d ON d.id = v.destination_id
            WHERE d.workspace_id = %(workspace)s
        ),
        summed AS (
            SELECT event_id,
                   bool_or(shown AND state = 'gave_up') AS gave_up,
                   bool_or(shown AND state IN ('pending', 'sending')) AS waiting,
                   bool_or(shown AND state = 'cancelled') AS left_unsent,
                   bool_or(shown) AND bool_and(NOT shown OR state = 'delivered') AS delivered,
                   bool_or(state = 'delivered' OR (state <> 'cancelled' AND NOT removed)) AS sent
            FROM legs GROUP BY event_id
        )
        SELECT count(*) AS total, coalesce(max(m.id), 0) AS newest,
               count(*) FILTER (WHERE gave_up) AS gave_up,
               count(*) FILTER (WHERE waiting) AS waiting,
               count(*) FILTER (WHERE delivered) AS delivered,
               count(*) FILTER (WHERE left_unsent OR sent IS NOT TRUE) AS not_sent
        FROM matching m LEFT JOIN summed ON summed.event_id = m.id
        """,
        wanted.values(workspace_id),
    )
    return await found.fetchone()


async def events(
    conn: AsyncConnection,
    workspace_id: int,
    wanted: Filter,
    before: int | None = None,
    limit: int = PAGE,
) -> list[dict]:
    """Newest first. `before` is the last event of the page above, so new arrivals shift nothing."""
    found = await conn.execute(
        f"""
        SELECT {EVENT_COLUMNS} FROM events e JOIN sources s ON s.id = e.source_id
        WHERE {wanted.matches} AND (%(before)s::bigint IS NULL OR e.id < %(before)s)
        ORDER BY e.id DESC LIMIT %(limit)s
        """,
        wanted.values(workspace_id) | {"before": before, "limit": limit},
    )
    rows = [describe(row) for row in await found.fetchall()]
    legs = await _legs(conn, [row["id"] for row in rows])
    return [row | {"legs": legs.get(row["id"], [])} for row in rows]


async def ids(
    conn: AsyncConnection, workspace_id: int, wanted: Filter, up_to: int
) -> list[int]:  # fmt: skip
    """Every match no newer than `up_to`: exactly what the person was looking at."""
    found = await conn.execute(
        f"SELECT e.id FROM events e WHERE {wanted.matches} AND e.id <= %(up_to)s",
        wanted.values(workspace_id) | {"up_to": up_to},
    )
    return [row["id"] for row in await found.fetchall()]


async def newer(conn: AsyncConnection, workspace_id: int, wanted: Filter, after: int) -> int:
    found = await conn.execute(
        f"SELECT count(*) AS n FROM events e WHERE {wanted.matches} AND e.id > %(after)s",
        wanted.values(workspace_id) | {"after": after},
    )
    return (await found.fetchone())["n"]


async def find(conn: AsyncConnection, workspace_id: int, q: str) -> str:
    """Where a search should lead: straight to the one thing it can mean, or to a list."""
    values = Filter(q).values(workspace_id)
    found = await conn.execute(
        f"""
        SELECT e.id, e.customer_email,
               e.id::text = %(q)s OR e.sender_id = %(q)s AS is_this_event
        FROM events e WHERE {_MATCHES} ORDER BY e.id DESC LIMIT 200
        """,
        values,
    )
    rows = await found.fetchall()
    if len(rows) == 1 or (rows and all(row["is_this_event"] for row in rows)):
        return f"/events/{rows[0]['id']}"
    people = {row["customer_email"] for row in rows}
    if len(people) == 1 and None not in people:
        return f"/customers/{people.pop()}"
    return ""


async def event(conn: AsyncConnection, workspace_id: int, event_id: int) -> dict | None:
    found = await conn.execute(
        f"""
        SELECT {EVENT_COLUMNS}, e.headers, e.body, e.sender_id
        FROM events e JOIN sources s ON s.id = e.source_id
        WHERE e.id = %s AND e.workspace_id = %s
        """,
        (event_id, workspace_id),
    )
    row = await found.fetchone()
    if row is None:
        return None
    text, note = readable(bytes(row["body"]))
    headers = [
        (name, "Hidden, because it can hold a password" if name.lower() in MASKED else value)
        for name, value in row["headers"]
    ]
    return describe(row) | {
        "legs": await journeys(conn, event_id),
        "headers": headers,
        "sender_id": row["sender_id"],
        "body": text,
        "body_note": note,
        "size": len(row["body"]),
    }


async def journeys(conn: AsyncConnection, event_id: int) -> list[dict]:
    """Each app this event was meant for, with every request we made to it."""
    legs = (await _legs(conn, [event_id])).get(event_id, [])
    found = await conn.execute(
        """
        SELECT a.delivery_id, a.trigger, a.url, a.started_at AS at, a.outcome, a.status,
               a.detail, a.response_body,
               (extract(epoch FROM a.finished_at - a.started_at) * 1000)::int AS ms
        FROM attempts a JOIN deliveries v ON v.id = a.delivery_id
        WHERE v.event_id = %s ORDER BY a.id DESC LIMIT %s
        """,
        (event_id, MOST_ATTEMPTS),
    )
    attempts = list(reversed(await found.fetchall()))
    for attempt in attempts:
        attempt["reply"] = readable(bytes(attempt.pop("response_body") or b""))[0]
    for leg in legs:
        leg["attempts"] = [a for a in attempts if a["delivery_id"] == leg["id"]]
        leg["not_shown"] = max(0, leg["attempts_made"] - len(leg["attempts"]))
    return legs


async def _legs(conn: AsyncConnection, event_ids: list[int]) -> dict[int, list[dict]]:
    found = await conn.execute(
        """
        SELECT v.id, v.event_id, v.destination_id AS app_id, d.name AS app, v.state,
               v.first_delivered_at AS arrived_at, v.attempts_made, v.next_attempt_at,
               d.down_since, d.paused_at, d.removed_at,
               (SELECT a.outcome = 'refused' FROM attempts a
                WHERE a.delivery_id = v.id AND a.finished_at IS NOT NULL
                ORDER BY a.id DESC LIMIT 1) AS refused
        FROM deliveries v JOIN destinations d ON d.id = v.destination_id
        WHERE v.event_id = ANY(%s) ORDER BY d.id
        """,
        (event_ids,),
    )
    legs: dict[int, list[dict]] = {}
    for row in await found.fetchall():
        row["state"] = _state(row)
        row["gave_up"] = row["state"] == "gave_up"
        legs.setdefault(row["event_id"], []).append(row)
    return legs


def _state(leg: dict) -> str:
    """The stored state, plus what the app's own state says about it.

    "Held" is worked out here and never stored, so the two cannot disagree.
    """
    if leg["removed_at"] and leg["state"] != "delivered":
        return "cancelled"
    if leg["state"] == "pending":
        return "held" if leg["down_since"] or leg["paused_at"] else "waiting"
    return leg["state"]


def describe(row: dict) -> dict:
    email, name = row["customer_email"], row["customer_name"]
    amount = row["amount_minor"] and row["currency"]
    return {
        "id": row["id"],
        "source": row["source"],
        "type": row["type"],
        "received_at": row["received_at"],
        "times_received": row["times_received"],
        "customer": {"email": email, "name": name or email} if email or name else None,
        "order": row["order_ref"],
        "amount": impact.money(row["amount_minor"], row["currency"]) if amount else None,
    }


def trouble(events: list[dict], now: datetime, late_s: int = 60) -> list[impact.Rating]:
    """What went wrong for one customer, worst first: not arrived, or arrived late."""
    legs = [
        impact.Leg(
            event_id=event["id"],
            event_type=event["type"],
            app=leg["app"],
            customer=event["customer"] and event["customer"]["email"],
            received_at=event["received_at"],
            arrived_at=leg["arrived_at"],
            gave_up=leg["gave_up"],
        )
        for event in events
        for leg in event["legs"]
        if leg["state"] != "cancelled"
    ]
    people, _ = impact.affected(legs, now)
    return [
        rating
        for person in people
        for rating in person.ratings
        if rating.is_open
        or (rating.leg.arrived_at - rating.leg.received_at).total_seconds() > late_s
    ]


def unsent(event: dict) -> bool:
    """Whether some app we still have was not sent this event, or no app ever was."""
    current = [leg for leg in event["legs"] if not leg["removed_at"]]
    return any(leg["state"] == "cancelled" for leg in current) or not any(
        leg["state"] != "cancelled" for leg in event["legs"]
    )


def readable(body: bytes) -> tuple[str, str | None]:
    """Text to show for some bytes, and a note when it is not simply the bytes themselves."""
    if not body:
        return "", None
    try:
        text = body.decode()
    except UnicodeDecodeError:
        return body[:1024].hex(" "), "Not text, so the first bytes are shown as numbers."
    note = None
    if len(text) <= LONGEST_SHOWN:
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
            note = "Spaced out for reading. The apps get the exact bytes that arrived."
        except (ValueError, RecursionError):
            pass
    if len(text) > LONGEST_SHOWN:
        text, note = text[:LONGEST_SHOWN], "Very long, so only the start is shown."
    # JSON can spell characters that cannot be written out again.
    return text.encode("utf-8", "replace").decode(), note
