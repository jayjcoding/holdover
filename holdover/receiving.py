"""Taking an event in. The promise: if we answered 200, the event is stored."""

from dataclasses import dataclass

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import senders
from .vault import Vault


class UnknownSource(Exception):
    pass


class BadSignature(Exception):
    pass


@dataclass(frozen=True)
class Stored:
    event_id: int
    duplicate: bool


async def receive(
    pool: AsyncConnectionPool,
    vault: Vault,
    url_key: str,
    raw_headers: list[tuple[str, str]],
    body: bytes,
) -> Stored:
    """Store the event and queue one delivery per app, in a single transaction.

    Returning means the transaction has committed. Any failure raises, so the caller cannot
    answer 200 for something we did not keep.
    """
    headers = {name.lower(): value for name, value in raw_headers}
    async with pool.connection() as conn:
        found = await conn.execute(
            "SELECT id, workspace_id, kind, secret FROM sources WHERE url_key = %s", (url_key,)
        )
        source = await found.fetchone()
        if source is None:
            raise UnknownSource
        if source["secret"] is not None:
            secret = vault.unlock(source["secret"])
            if not senders.is_authentic(source["kind"], secret, headers, body):
                raise BadSignature

        sender_id, event_type = senders.identify(source["kind"], headers, body)
        inserted = await conn.execute(
            """
            INSERT INTO events (workspace_id, source_id, sender_id, type, headers, body)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_id, sender_id) DO NOTHING
            RETURNING id
            """,
            (
                source["workspace_id"],
                source["id"],
                sender_id,
                event_type,
                Jsonb(_storable(raw_headers)),
                body,
            ),
        )
        event = await inserted.fetchone()
        if event is None:
            seen = await conn.execute(
                """
                UPDATE events SET times_received = times_received + 1
                WHERE source_id = %s AND sender_id = %s
                RETURNING id
                """,
                (source["id"], sender_id),
            )
            return Stored((await seen.fetchone())["id"], duplicate=True)

        await conn.execute(
            """
            INSERT INTO deliveries (event_id, destination_id)
            SELECT %s, destination_id FROM routes WHERE source_id = %s
            """,
            (event["id"], source["id"]),
        )
        return Stored(event["id"], duplicate=False)


def _storable(raw_headers: list[tuple[str, str]]) -> list[list[str]]:
    # Postgres text cannot hold NUL, and a stray one must not cost us the event.
    return [[name, value.replace("\x00", "")] for name, value in raw_headers]
