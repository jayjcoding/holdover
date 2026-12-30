"""Sending events again because a person asked, one or hundreds at a time.

Nothing is sent from here. Deliveries are put back in the queue, so all the usual rules apply:
an app that is down gets nothing until it is back, and no app gets more at once than it allows.
"""

from uuid import UUID

from psycopg import AsyncConnection


async def send_again(
    conn: AsyncConnection,
    workspace_id: int,
    once: UUID,
    event_ids: list[int],
    app_id: int | None = None,
    to_every_app: bool = False,
) -> int:
    """Queue these events for the apps that lack them, or for every app. Returns the recovery.

    `once` is made with the form. Pressing the button twice, or in two tabs, does this once.
    """
    made = await conn.execute(
        "INSERT INTO recoveries (workspace_id, once) VALUES (%s, %s)"
        " ON CONFLICT DO NOTHING RETURNING id",
        (workspace_id, once),
    )
    recovery = await made.fetchone()
    if recovery is None:
        earlier = await conn.execute(
            "SELECT id FROM recoveries WHERE workspace_id = %s AND once = %s", (workspace_id, once)
        )
        return (await earlier.fetchone())["id"]

    values = {
        "recovery": recovery["id"],
        "workspace": workspace_id,
        "events": event_ids,
        "app": app_id,
        "states": ["gave_up", "cancelled", *(["delivered"] if to_every_app else [])],
    }
    # Already on their way: only bring the next try forward. They are not part of this
    # recovery, so stopping it does not strand them.
    hurried = await conn.execute(
        """
        UPDATE deliveries v SET next_attempt_at = now(), asked_at = now()
        FROM events e, destinations d
        WHERE e.id = v.event_id AND d.id = v.destination_id AND v.state = 'pending'
          AND e.workspace_id = %(workspace)s AND e.id = ANY(%(events)s)
          AND d.removed_at IS NULL AND (%(app)s::bigint IS NULL OR d.id = %(app)s)
        """,
        values,
    )
    revived = await conn.execute(
        """
        UPDATE deliveries v
        SET state = 'pending', tries = 0, next_attempt_at = now(), finished_at = NULL,
            asked_at = now(), recovery_id = %(recovery)s
        FROM events e JOIN sources s ON s.id = e.source_id, destinations d
        WHERE e.id = v.event_id AND d.id = v.destination_id AND v.state = ANY(%(states)s)
          -- Before samples had senders of their own, one could have gone to a real app.
          AND (NOT s.is_sample
               OR EXISTS (SELECT FROM sample_apps m WHERE m.destination_id = d.id))
          AND e.workspace_id = %(workspace)s AND e.id = ANY(%(events)s)
          AND d.removed_at IS NULL AND (%(app)s::bigint IS NULL OR d.id = %(app)s)
        """,
        values,
    )
    # The routes used here keep made-up events away from real apps, as they do on arrival.
    # Apps connected after the event arrived have no delivery for it yet.
    added = await conn.execute(
        """
        INSERT INTO deliveries (event_id, destination_id, asked_at, recovery_id)
        SELECT e.id, d.id, now(), %(recovery)s
        FROM events e
        JOIN routes r ON r.source_id = e.source_id
        JOIN destinations d ON d.id = r.destination_id AND d.removed_at IS NULL
        WHERE e.workspace_id = %(workspace)s AND e.id = ANY(%(events)s)
          AND (%(app)s::bigint IS NULL OR d.id = %(app)s)
        ON CONFLICT DO NOTHING
        """,
        values,
    )
    await conn.execute(
        "UPDATE recoveries SET started = %s, already_waiting = %s WHERE id = %s",
        (revived.rowcount + added.rowcount, hurried.rowcount, recovery["id"]),
    )
    return recovery["id"]


async def leave(
    conn: AsyncConnection, workspace_id: int, event_ids: list[int], app_id: int | None = None
) -> None:
    """Stop counting events that gave up as needing a person. They can still be sent later."""
    await conn.execute(
        """
        UPDATE deliveries v SET state = 'cancelled'
        FROM events e, destinations d
        WHERE e.id = v.event_id AND d.id = v.destination_id AND v.state = 'gave_up'
          AND e.workspace_id = %s AND e.id = ANY(%s) AND (%s::bigint IS NULL OR d.id = %s)
        """,
        (workspace_id, event_ids, app_id, app_id),
    )


async def stop(conn: AsyncConnection, workspace_id: int, recovery_id: int) -> None:
    """Take back whatever has not gone out yet, leaving each event as it was before."""
    await conn.execute(
        """
        WITH stopped AS (
            UPDATE recoveries SET stopped_at = coalesce(stopped_at, now())
            WHERE id = %s AND workspace_id = %s RETURNING id
        )
        UPDATE deliveries v
        SET finished_at = now(), asked_at = NULL,
            state = CASE WHEN first_delivered_at IS NOT NULL THEN 'delivered'
                         WHEN attempts_made = 0 THEN 'cancelled'
                         ELSE 'gave_up' END
        FROM stopped WHERE v.recovery_id = stopped.id AND v.state = 'pending'
        """,
        (recovery_id, workspace_id),
    )


async def progress(conn: AsyncConnection, workspace_id: int, recovery_id: int) -> dict | None:
    found = await conn.execute(
        """
        SELECT r.id, r.started, r.already_waiting, r.stopped_at,
               count(v.id) FILTER (WHERE v.state = 'delivered') AS arrived,
               count(v.id) FILTER (WHERE v.state = 'gave_up') AS gave_up,
               count(v.id) FILTER (WHERE v.state IN ('pending', 'sending')) AS to_go,
               count(v.id) FILTER (WHERE v.state = 'pending'
                   AND (d.down_since IS NOT NULL OR d.paused_at IS NOT NULL)) AS held,
               array_agg(DISTINCT d.name) FILTER (WHERE v.state = 'pending'
                   AND (d.down_since IS NOT NULL OR d.paused_at IS NOT NULL)) AS held_by
        FROM recoveries r
        LEFT JOIN deliveries v ON v.recovery_id = r.id
        LEFT JOIN destinations d ON d.id = v.destination_id
        WHERE r.id = %s AND r.workspace_id = %s GROUP BY r.id
        """,
        (recovery_id, workspace_id),
    )
    return await found.fetchone()
