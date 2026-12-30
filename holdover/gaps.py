"""Admitting to the times when we ourselves were off, because events sent then are not here."""

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

BEAT_EVERY_S = 20
GAP_AFTER_S = 90


async def beat(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            """
            WITH missed AS (
                INSERT INTO gaps (began_at, ended_at)
                SELECT seen_at, now() FROM heartbeats
                WHERE name = 'web' AND seen_at < now() - make_interval(secs => %s)
            )
            INSERT INTO heartbeats VALUES ('web', now())
            ON CONFLICT (name) DO UPDATE SET seen_at = now()
            """,
            (GAP_AFTER_S,),
        )


async def recent(conn: AsyncConnection, workspace_id: int) -> list[dict]:
    """Those of the last day that this workspace was there to miss something in."""
    found = await conn.execute(
        """
        SELECT g.began_at, g.ended_at FROM gaps g JOIN workspaces w ON w.id = %s
        WHERE g.ended_at > now() - interval '1 day' AND g.began_at > w.created_at
        ORDER BY g.id DESC LIMIT 3
        """,
        (workspace_id,),
    )
    return await found.fetchall()
