"""The apps that events go to: adding, changing, pausing and removing them."""

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from . import incidents

MOST_APPS = 10  # this is a public demo; each app multiplies what we send
MOST_AT_ONCE = 10  # requests to one app


async def add(
    conn: AsyncConnection, workspace_id: int, name: str, url: str, source_ids: list[int]
) -> int | None:
    """Returns None when the workspace is full."""
    # Locking the workspace stops two requests from both seeing room for one more.
    await conn.execute("SELECT FROM workspaces WHERE id = %s FOR UPDATE", (workspace_id,))
    made = await conn.execute(
        """
        INSERT INTO destinations (workspace_id, name, url)
        SELECT %(workspace)s, %(name)s, %(url)s
        WHERE (SELECT count(*) FROM destinations
               WHERE workspace_id = %(workspace)s AND removed_at IS NULL) < %(most)s
        RETURNING id
        """,
        {"workspace": workspace_id, "name": name, "url": url, "most": MOST_APPS},
    )
    app = await made.fetchone()
    if app is None:
        return None
    await _connect(conn, workspace_id, app["id"], source_ids)
    return app["id"]


async def change(
    conn: AsyncConnection,
    workspace_id: int,
    app_id: int,
    *,
    name: str,
    url: str,
    timeout_s: int,
    max_in_flight: int,
    source_ids: list[int],
) -> None:
    changed = await conn.execute(
        """
        UPDATE destinations d
        SET name = %(name)s, url = %(url)s, timeout_s = %(timeout)s, max_in_flight = %(slots)s,
            slots_now = CASE WHEN d.slots_now < %(slots)s THEN d.slots_now END,
            -- A new address deserves an answer now, not at the next regular check.
            next_check_at = CASE WHEN d.url <> %(url)s AND d.down_since IS NOT NULL
                                 THEN now() ELSE d.next_check_at END
        WHERE id = %(app)s AND workspace_id = %(workspace)s AND removed_at IS NULL
        """,
        {
            "name": name, "url": url, "timeout": timeout_s, "slots": max_in_flight,
            "app": app_id, "workspace": workspace_id,
        },
    )  # fmt: skip
    if changed.rowcount:
        await _connect(conn, workspace_id, app_id, source_ids)


async def _connect(
    conn: AsyncConnection, workspace_id: int, app_id: int, source_ids: list[int]
) -> None:
    """Choose the app's real senders. Sample senders are tied to the sample apps for good."""
    await conn.execute(
        "DELETE FROM routes r USING sources s"
        " WHERE s.id = r.source_id AND NOT s.is_sample"
        " AND r.destination_id = %s AND r.source_id <> ALL(%s)",
        (app_id, source_ids),
    )
    await conn.execute(
        """
        INSERT INTO routes (source_id, destination_id)
        SELECT id, %s FROM sources WHERE workspace_id = %s AND id = ANY(%s) AND NOT is_sample
        ON CONFLICT DO NOTHING
        """,
        (app_id, workspace_id, source_ids),
    )


async def pause(conn: AsyncConnection, workspace_id: int, app_id: int) -> None:
    """Stop sending. Events keep arriving here and are held for it."""
    await conn.execute(
        "UPDATE destinations SET paused_at = coalesce(paused_at, now())"
        " WHERE id = %s AND workspace_id = %s AND removed_at IS NULL",
        (app_id, workspace_id),
    )


async def resume(conn: AsyncConnection, workspace_id: int, app_id: int) -> None:
    resumed = await conn.execute(
        """
        UPDATE destinations
        SET paused_at = NULL,
            next_check_at = CASE WHEN down_since IS NOT NULL THEN now() END
        WHERE id = %s AND workspace_id = %s AND paused_at IS NOT NULL
        """,
        (app_id, workspace_id),
    )
    if resumed.rowcount:
        await conn.execute(
            "UPDATE deliveries SET next_attempt_at = now()"
            " WHERE destination_id = %s AND state = 'pending'",
            (app_id,),
        )


async def remove(conn: AsyncConnection, workspace_id: int, app_id: int) -> None:
    """Stop for good. What the app has already received stays on record."""
    # This lock waits for any event being stored for the app right now, so that its delivery
    # is among those cancelled below.
    found = await conn.execute(
        "SELECT id FROM destinations"
        " WHERE id = %s AND workspace_id = %s AND removed_at IS NULL FOR UPDATE",
        (app_id, workspace_id),
    )
    if await found.fetchone() is None:
        return
    await conn.execute("UPDATE destinations SET removed_at = now() WHERE id = %s", (app_id,))
    await conn.execute("DELETE FROM routes WHERE destination_id = %s", (app_id,))
    await incidents.end(conn, app_id)
    # Dropping the lease means a request still in the air can report success, but not failure.
    await conn.execute(
        """
        UPDATE deliveries
        SET state = 'cancelled', finished_at = now(), lease_token = NULL, lease_until = NULL
        WHERE destination_id = %s AND state IN ('pending', 'sending')
        """,
        (app_id,),
    )


async def check_now(pool: AsyncConnectionPool, workspace_id: int, app_id: int) -> None:
    """Look at an app that is down straight away, instead of at the next regular check."""
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE destinations SET next_check_at = now()"
            " WHERE id = %s AND workspace_id = %s AND down_since IS NOT NULL",
            (app_id, workspace_id),
        )
