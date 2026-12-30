"""Making room. The database is small and free, so nothing is kept for ever.

Delivered events go after two weeks. An event that never arrived is kept for a month, because it
may be the only copy. Events caught in an incident go together with it, so that its numbers stay
true for as long as it is shown.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger("holdover.cleaning")

KEEP = timedelta(days=14)
KEEP_WHEN_TIGHT = timedelta(days=3)
KEEP_STUCK = timedelta(days=30)
KEEP_WORKSPACE = timedelta(days=60)  # after the last visit

MOST_EVENTS = 20_000  # per workspace
MOST_BYTES = 50 * 1024 * 1024
MOST_BYTES_WHEN_TIGHT = 10 * 1024 * 1024
TIGHT_BYTES = 300 * 1024 * 1024  # of the 500 MB that come free, as deleted rows leave gaps
ROW_BYTES = 1500  # what an event takes besides its own content: rows and indexes, for two apps
MOST_SENT_A_DAY = 5_000  # per workspace, to real apps
AT_ONCE = 2000

# Every app has the event, or was removed before it got it.
SETTLED = """NOT EXISTS (SELECT FROM deliveries v
    WHERE v.event_id = e.id AND v.state IN ('pending', 'sending', 'gave_up'))"""
FREE = f"{SETTLED} AND NOT EXISTS (SELECT FROM deliveries v WHERE v.event_id = e.id" \
       " AND v.incident_id IS NOT NULL)"  # fmt: skip
SETTLED_INCIDENT = """i.back_at IS NOT NULL AND NOT EXISTS (SELECT FROM deliveries v
    WHERE v.incident_id = i.id AND v.state IN ('pending', 'sending', 'gave_up'))"""


@dataclass(frozen=True)
class Allowance:
    """What a workspace may keep. It shrinks for everybody when the database fills up."""

    keep: timedelta
    most_bytes: int


async def allowance(conn: AsyncConnection) -> Allowance:
    found = await conn.execute("SELECT bytes FROM storage")
    if (await found.fetchone())["bytes"] > TIGHT_BYTES:
        return Allowance(KEEP_WHEN_TIGHT, MOST_BYTES_WHEN_TIGHT)
    return Allowance(KEEP, MOST_BYTES)


async def clean(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        await _measure(conn)
        allowed = await allowance(conn)
    for step in (_old, _small_things, _workspaces, _limit_sending):
        async with pool.connection() as conn:
            await step(conn, allowed.keep)
    async with pool.connection() as conn:
        crowded = await _crowded(conn, allowed)
    for workspace_id in crowded:
        await _make_room(pool, workspace_id, allowed)


async def _measure(conn: AsyncConnection) -> None:
    """Counts what is stored. The size on disk would not do: it stays up after a clean."""
    await conn.execute(
        f"""
        UPDATE storage SET bytes =
            (SELECT coalesce(sum(bytes + events * %s), 0) FROM ({_USED} GROUP BY 1) u)
            + (SELECT coalesce(sum(octet_length(body)), 0) FROM refused_requests)
        """,
        (ROW_BYTES,),
    )


async def _old(conn: AsyncConnection, keep: timedelta) -> None:
    await conn.execute(
        f"""
        DELETE FROM incidents i
        WHERE i.back_at < now() - %s OR (i.back_at < now() - %s AND {SETTLED_INCIDENT})
        """,
        (KEEP_STUCK, keep),
    )
    gone = await _delete_events(
        conn,
        f"e.received_at < now() - %(stuck)s OR (e.received_at < now() - %(keep)s AND {FREE})",
        {"stuck": KEEP_STUCK, "keep": keep},
        AT_ONCE,
    )
    if gone:
        log.info("Deleted %d old events", gone)


async def _delete_events(conn: AsyncConnection, which: str, values: dict, most: int) -> int:
    deleted = await conn.execute(
        f"""
        DELETE FROM events WHERE id IN (
            SELECT e.id FROM events e WHERE {which} ORDER BY e.id LIMIT %(most)s
            FOR UPDATE SKIP LOCKED
        ) RETURNING id
        """,
        values | {"most": most},
    )
    ids = [str(row["id"]) for row in await deleted.fetchall()]
    if ids:
        # The sample apps keep their own count. Forget the same events there, or the two sides
        # would seem to disagree.
        await conn.execute("DELETE FROM sample_receipts WHERE event_id = ANY(%s)", (ids,))
    return len(ids)


async def _small_things(conn: AsyncConnection, keep: timedelta) -> None:
    for table, column, age in [
        ("refused_requests", "received_at", keep),
        ("turned_back", "last_at", timedelta(days=7)),
        ("alerts", "created_at", KEEP_STUCK),
        ("recoveries", "created_at", KEEP_STUCK),
        ("gaps", "ended_at", KEEP_STUCK),
    ]:
        await conn.execute(f"DELETE FROM {table} WHERE {column} < now() - %s", (age,))


async def _workspaces(conn: AsyncConnection, keep: timedelta) -> None:
    await conn.execute(
        """
        DELETE FROM workspaces WHERE id IN (
            SELECT w.id FROM workspaces w
            WHERE w.last_seen_at < now() - %s
              AND NOT EXISTS (SELECT FROM events e WHERE e.workspace_id = w.id)
            LIMIT 100
        )
        """,
        (KEEP_WORKSPACE,),
    )


async def _limit_sending(conn: AsyncConnection, keep: timedelta) -> None:
    """Holds a workspace's events when it has made too many requests to other people's servers.

    Looked at every two minutes, so it can run over by a little. It lifts as the day moves on.
    """
    await conn.execute(
        """
        WITH heavy AS (
            SELECT d.workspace_id FROM attempts a
            JOIN deliveries v ON v.id = a.delivery_id
            JOIN destinations d ON d.id = v.destination_id
            WHERE a.started_at > now() - interval '1 day'
              AND NOT EXISTS (SELECT FROM sample_apps m WHERE m.destination_id = d.id)
            GROUP BY d.workspace_id HAVING count(*) >= %s
        )
        UPDATE destinations d SET limited_until = now() + interval '1 hour'
        FROM heavy WHERE heavy.workspace_id = d.workspace_id
          AND (d.limited_until IS NULL OR d.limited_until < now())
          AND NOT EXISTS (SELECT FROM sample_apps m WHERE m.destination_id = d.id)
        """,
        (MOST_SENT_A_DAY,),
    )


# Room for each workspace

_USED = """
    SELECT e.workspace_id, count(*) AS events,
           sum(octet_length(e.body) + pg_column_size(e.headers)
               + coalesce(replies.bytes, 0))::bigint AS bytes
    FROM events e
    LEFT JOIN LATERAL (
        SELECT sum(coalesce(pg_column_size(a.response_body), 0)
                   + coalesce(pg_column_size(a.response_headers), 0)) AS bytes
        FROM deliveries v JOIN attempts a ON a.delivery_id = v.id WHERE v.event_id = e.id
    ) replies ON true
"""


async def used(conn: AsyncConnection, workspace_id: int) -> dict:
    found = await conn.execute(
        f"{_USED} WHERE e.workspace_id = %s GROUP BY e.workspace_id", (workspace_id,)
    )
    return await found.fetchone() or {"events": 0, "bytes": 0}


async def _crowded(conn: AsyncConnection, allowed: Allowance) -> list[int]:
    """Workspaces over their share, and those marked full, to see whether they still are."""
    found = await conn.execute(
        f"""
        SELECT workspace_id FROM ({_USED} GROUP BY e.workspace_id) u
        WHERE events > %s OR bytes > %s
        UNION SELECT id FROM workspaces WHERE full_since IS NOT NULL
        """,
        (MOST_EVENTS, allowed.most_bytes),
    )
    return [row["workspace_id"] for row in await found.fetchall()]


async def _make_room(pool: AsyncConnectionPool, workspace_id: int, allowed: Allowance) -> None:
    """Delete the oldest delivered events, then the oldest finished incidents. Never an event
    that has not arrived: when only those are left, we refuse new ones and say so."""
    full = False
    for _ in range(50):
        async with pool.connection() as conn:
            now = await used(conn, workspace_id)
            if now["events"] <= MOST_EVENTS and now["bytes"] <= allowed.most_bytes:
                break
            over = max(now["events"] - MOST_EVENTS, now["events"] // 10, 1)
            values = {"workspace": workspace_id}
            gone = await _delete_events(
                conn, f"e.workspace_id = %(workspace)s AND {FREE}", values, min(over, AT_ONCE)
            )
            if not gone and not await _forget_an_incident(conn, workspace_id):
                full = True
                break
    async with pool.connection() as conn:
        await conn.execute(
            """
            UPDATE workspaces
            SET full_since = CASE WHEN %(full)s THEN coalesce(full_since, now()) END,
                told_full_at = CASE WHEN %(full)s THEN told_full_at END
            WHERE id = %(workspace)s
            """,
            {"full": full, "workspace": workspace_id},
        )


async def _forget_an_incident(conn: AsyncConnection, workspace_id: int) -> bool:
    forgotten = await conn.execute(
        f"""
        DELETE FROM incidents WHERE id = (
            SELECT i.id FROM incidents i JOIN destinations d ON d.id = i.destination_id
            WHERE d.workspace_id = %s AND {SETTLED_INCIDENT} ORDER BY i.id LIMIT 1
        )
        """,
        (workspace_id,),
    )
    return forgotten.rowcount > 0
