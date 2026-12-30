"""Taking an event in. The promise: if we answered 200, the event is stored."""

from dataclasses import dataclass
from datetime import datetime

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import senders, subject
from .vault import Vault


class UnknownSource(Exception):
    pass


class BadSignature(Exception):
    pass


class Full(Exception):
    """This workspace has no room left, and nothing in it is safe to delete."""


MOST_KEPT_ASIDE = 100  # per sender
LARGEST_KEPT_ASIDE = 100 * 1024
MOST_BYTES_ASIDE = 2 * 1024 * 1024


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
    async with pool.connection() as conn:
        found = await conn.execute(
            """
            SELECT s.id, s.workspace_id, s.kind, s.secret, w.full_since
            FROM sources s JOIN workspaces w ON w.id = s.workspace_id WHERE s.url_key = %s
            """,
            (url_key,),
        )
        source = await found.fetchone()
        if source is None:
            raise UnknownSource
        if source["secret"] is not None:
            secret = vault.unlock(source["secret"])
            if not senders.is_authentic(source["kind"], secret, _by_name(raw_headers), body):
                raise BadSignature(source["id"])
        if source["full_since"] is not None:
            raise Full
        return await _store(conn, source, raw_headers, body)


async def _store(
    conn: AsyncConnection,
    source: dict,
    raw_headers: list[tuple[str, str]],
    body: bytes,
    received_at: datetime | None = None,
) -> Stored:
    sender_id, event_type = senders.identify(source["kind"], _by_name(raw_headers), body)
    about = subject.read(source["kind"], body)
    inserted = await conn.execute(
        """
        INSERT INTO events (workspace_id, source_id, sender_id, type, headers, body,
                            customer_email, customer_name, order_ref, amount_minor, currency,
                            received_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, coalesce(%s, now()))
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
            about.customer_email,
            about.customer_name,
            about.order_ref,
            about.amount_minor,
            about.currency,
            received_at,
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
        INSERT INTO deliveries (event_id, destination_id, incident_id)
        SELECT %s, r.destination_id, i.id
        FROM routes r
        LEFT JOIN incidents i ON i.destination_id = r.destination_id AND i.back_at IS NULL
        WHERE r.source_id = %s
        """,
        (event["id"], source["id"]),
    )
    return Stored(event["id"], duplicate=False)


# Requests we did not take


async def keep_aside(
    pool: AsyncConnectionPool, source_id: int, raw_headers: list[tuple[str, str]], body: bytes
) -> None:
    """A wrong signature usually means a wrong secret. Keep the request until that is fixed."""
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE sources SET refused = refused + 1, last_refused_at = now() WHERE id = %s",
            (source_id,),
        )
        if len(body) <= LARGEST_KEPT_ASIDE:
            await conn.execute(
                """
                INSERT INTO refused_requests (source_id, headers, body)
                SELECT %(source)s, %(headers)s, %(body)s
                FROM (SELECT count(*) AS n, coalesce(sum(octet_length(body)), 0) AS bytes
                      FROM refused_requests WHERE source_id = %(source)s) kept
                WHERE kept.n < %(most)s AND kept.bytes < %(bytes)s
                """,
                {
                    "source": source_id, "headers": Jsonb(_storable(raw_headers)), "body": body,
                    "most": MOST_KEPT_ASIDE, "bytes": MOST_BYTES_ASIDE,
                },
            )  # fmt: skip


async def change_secret(
    conn: AsyncConnection, vault: Vault, workspace_id: int, source_id: int, secret: str
) -> int:
    """Save a new secret, and let in whatever it proves genuine. Returns how many that was."""
    changed = await conn.execute(
        """
        UPDATE sources
        SET secret = %s, secret_is_ours = false, refused = 0, last_refused_at = NULL,
            told_refused_at = NULL
        WHERE id = %s AND workspace_id = %s AND kind <> 'generic' AND NOT is_sample
        RETURNING id, workspace_id, kind
        """,
        (vault.lock(secret), source_id, workspace_id),
    )
    source = await changed.fetchone()
    if source is None:
        return 0
    found = await conn.execute(
        "SELECT * FROM refused_requests WHERE source_id = %s ORDER BY id FOR UPDATE", (source_id,)
    )
    let_in = []
    for request in await found.fetchall():
        raw_headers = [(name, value) for name, value in request["headers"]]
        body, at = bytes(request["body"]), request["received_at"]
        # Stripe signs the time. What counts is how old it was when it reached us.
        if senders.is_authentic(
            source["kind"], secret, _by_name(raw_headers), body, now=at.timestamp()
        ):
            await _store(conn, source, raw_headers, body, received_at=at)
            let_in.append(request["id"])
    await conn.execute("DELETE FROM refused_requests WHERE id = ANY(%s)", (let_in,))
    return len(let_in)


async def turned_back(pool: AsyncConnectionPool, url_key: str, reason: str, times: int) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO turned_back (source_id, reason, times)
            SELECT id, %s, %s FROM sources WHERE url_key = %s
            ON CONFLICT (source_id, reason)
            DO UPDATE SET times = turned_back.times + excluded.times, last_at = now()
            """,
            (reason, times, url_key),
        )


def _by_name(raw_headers: list[tuple[str, str]]) -> dict[str, str]:
    return {name.lower(): value for name, value in raw_headers}


def _storable(raw_headers: list[tuple[str, str]]) -> list[list[str]]:
    # Postgres text cannot hold NUL, and a stray one must not cost us the event.
    return [[name, value.replace("\x00", "")] for name, value in raw_headers]
