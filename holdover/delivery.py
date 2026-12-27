"""Moving an event to an app: claiming work, making the request, recording what came back.

Every step is written so that the process can die on any line without losing an event. The
price is that an app may occasionally get the same event twice.
"""

import asyncio
import random
from dataclasses import dataclass, field
from enum import StrEnum

import httpx
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import senders
from .vault import Unreadable, Vault

SECOND, MINUTE, HOUR = 1, 60, 3600

# Waits between tries: 15 tries over about 16 hours. Steps stay at 5 minutes or less for the
# first 20 minutes, so a short outage is made good soon after it ends.
RETRY_WAITS = [
    10 * SECOND, 30 * SECOND, 1 * MINUTE, 2 * MINUTE, 5 * MINUTE, 5 * MINUTE, 5 * MINUTE,
    10 * MINUTE, 15 * MINUTE, 30 * MINUTE, 1 * HOUR, 2 * HOUR, 4 * HOUR, 8 * HOUR,
]  # fmt: skip
MAX_TRIES = len(RETRY_WAITS) + 1
MAX_TRIES_WHEN_REFUSED = 3  # a clear "no" rarely turns into a yes
JITTER = 0.1

LEASE_MARGIN_S = 15  # how long past its timeout a request may run before we presume it lost
RESPONSE_LIMIT = 16 * 1024

# Headers about one connection, or added by proxies on the way in. Not part of the event.
NOT_FORWARDED = {
    "accept-encoding", "cdn-loop", "connection", "content-length", "cookie", "expect",
    "forwarded", "host", "keep-alive", "proxy-authorization", "proxy-connection", "rndr-id",
    "te", "trailer", "transfer-encoding", "true-client-ip", "upgrade", "via",
}  # fmt: skip
NOT_FORWARDED_PREFIXES = ("cf-", "x-forwarded-", "x-render-", "render-", "holdover-")


class Outcome(StrEnum):
    ACCEPTED = "accepted"  # 2xx
    REFUSED = "refused"  # other 4xx: the app is up and does not want this event
    REDIRECTED = "redirected"  # 3xx: the URL is wrong
    FAILED = "failed"  # 5xx, 408, 429
    UNREACHABLE = "unreachable"  # no connection
    TIMED_OUT = "timed_out"  # no answer; the app may still have processed it
    INTERRUPTED = "interrupted"  # we stopped mid-request; outcome unknown


@dataclass(frozen=True)
class Job:
    delivery_id: int
    attempt_id: int
    lease_token: str
    tries: int  # including this one
    url: str
    timeout_s: int
    event_id: int
    source_kind: str
    sealed_secret: bytes | None
    headers: list[list[str]]
    body: bytes


@dataclass(frozen=True)
class Reply:
    outcome: Outcome
    status: int | None = None
    headers: list[list[str]] = field(default_factory=list)
    body: bytes = b""
    detail: str | None = None


# Claiming


async def claim(pool: AsyncConnectionPool, limit: int) -> list[Job]:
    """Take up to `limit` due deliveries and record that each attempt has started.

    Each app has its own number of slots, so a slow app can only fill its own. When there is
    more work than room, apps take turns. The claim is committed before any request is made: if
    we die after this, the lease runs out and `release_expired` puts the work back.
    """
    async with pool.connection() as conn:
        claimed = await conn.execute(
            """
            WITH waiting AS (
                SELECT DISTINCT destination_id FROM deliveries
                WHERE state = 'pending' AND next_attempt_at <= now()
            ),
            picked AS (
                SELECT turn.id
                FROM waiting
                JOIN destinations app ON app.id = waiting.destination_id
                CROSS JOIN LATERAL (
                    SELECT due.id, row_number() OVER (ORDER BY due.next_attempt_at, due.id) AS turn
                    FROM (
                        SELECT id, next_attempt_at FROM deliveries
                        WHERE destination_id = app.id
                          AND state = 'pending' AND next_attempt_at <= now()
                        ORDER BY next_attempt_at, id
                        LIMIT greatest(0, app.max_in_flight - (
                            SELECT count(*) FROM deliveries busy
                            WHERE busy.destination_id = app.id AND busy.state = 'sending'
                        ))
                        FOR UPDATE SKIP LOCKED
                    ) due
                ) turn
                ORDER BY turn.turn, turn.id
                LIMIT %(limit)s
            ),
            leased AS (
                UPDATE deliveries d
                SET state = 'sending',
                    tries = d.tries + 1,
                    lease_token = gen_random_uuid(),
                    lease_until = now() + make_interval(secs => app.timeout_s + %(margin)s)
                FROM picked, destinations app
                WHERE d.id = picked.id AND app.id = d.destination_id AND d.state = 'pending'
                RETURNING d.id, d.event_id, d.tries, d.lease_token, app.url, app.timeout_s
            ),
            started AS (
                INSERT INTO attempts (delivery_id, number, lease_token, url)
                SELECT id, tries, lease_token, url FROM leased
                RETURNING id, delivery_id
            )
            SELECT leased.*, started.id AS attempt_id, e.headers, e.body, s.kind, s.secret
            FROM leased
            JOIN started ON started.delivery_id = leased.id
            JOIN events e ON e.id = leased.event_id
            JOIN sources s ON s.id = e.source_id
            ORDER BY leased.id
            """,
            {"limit": limit, "margin": LEASE_MARGIN_S},
        )
        rows = await claimed.fetchall()
    return [
        Job(
            delivery_id=row["id"],
            attempt_id=row["attempt_id"],
            lease_token=str(row["lease_token"]),
            tries=row["tries"],
            url=row["url"],
            timeout_s=row["timeout_s"],
            event_id=row["event_id"],
            source_kind=row["kind"],
            sealed_secret=row["secret"],
            headers=row["headers"],
            body=bytes(row["body"]),
        )
        for row in rows
    ]


async def release_expired(pool: AsyncConnectionPool) -> int:
    """Put back deliveries whose worker vanished mid-request."""
    async with pool.connection() as conn:
        released = await conn.execute(
            """
            WITH lost AS (
                SELECT id, lease_token FROM deliveries
                WHERE state = 'sending' AND lease_until < now()
                FOR UPDATE SKIP LOCKED
            ),
            marked AS (
                UPDATE attempts a SET finished_at = now(), outcome = %s
                FROM lost
                WHERE a.delivery_id = lost.id AND a.lease_token = lost.lease_token
                  AND a.finished_at IS NULL
            )
            UPDATE deliveries d
            SET state = 'pending', next_attempt_at = now(), lease_token = NULL, lease_until = NULL
            FROM lost WHERE d.id = lost.id
            """,
            (Outcome.INTERRUPTED,),
        )
        return released.rowcount


# Sending


def outgoing_headers(job: Job, vault: Vault) -> list[tuple[str, str]]:
    """The sender's own headers, plus ours, plus a fresh signature where age matters."""
    replaced = {}
    if job.source_kind == "stripe" and job.sealed_secret is not None:
        replaced = senders.sign("stripe", vault.unlock(job.sealed_secret), job.body)
    # Stripe signs the time, and its libraries reject anything over 5 minutes old. Without a
    # fresh signature, the app would refuse every event we held for it during an outage.
    kept = [
        (name, value)
        for name, value in job.headers
        if name.lower() not in NOT_FORWARDED
        and not name.lower().startswith(NOT_FORWARDED_PREFIXES)
        and name.lower() not in replaced
    ]
    return [
        *kept,
        *replaced.items(),
        ("holdover-event-id", str(job.event_id)),
        ("holdover-attempt", str(job.tries)),
        ("accept-encoding", "identity"),
    ]


async def send(client: httpx.AsyncClient, vault: Vault, job: Job) -> Reply:
    """Make one request. The timeout covers the whole exchange, not each read."""
    try:
        named = outgoing_headers(job, vault)
    except Unreadable:
        return Reply(Outcome.FAILED, detail="We could not read this source's signing secret")
    try:
        async with asyncio.timeout(job.timeout_s):
            headers = [(n.encode("latin-1"), v.encode("latin-1")) for n, v in named]
            async with client.stream(
                "POST", job.url, content=job.body, headers=headers, follow_redirects=False
            ) as response:
                body = await _read_start(response)
                return Reply(
                    outcome=classify(response.status_code),
                    status=response.status_code,
                    headers=[[n, v] for n, v in response.headers.multi_items()],
                    body=body,
                )
    except (TimeoutError, httpx.TimeoutException):
        return Reply(Outcome.TIMED_OUT, detail=f"No answer within {job.timeout_s} seconds")
    except httpx.RemoteProtocolError as error:
        return Reply(Outcome.UNREACHABLE, detail=f"The connection closed early: {error}")
    except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
        return Reply(Outcome.UNREACHABLE, detail=str(error) or type(error).__name__)


async def _read_start(response: httpx.Response) -> bytes:
    body = b""
    async for chunk in response.aiter_raw():
        body += chunk
        if len(body) >= RESPONSE_LIMIT:
            break
    return body[:RESPONSE_LIMIT]


def classify(status: int) -> Outcome:
    if 200 <= status < 300:
        return Outcome.ACCEPTED
    if 300 <= status < 400:
        return Outcome.REDIRECTED
    if 400 <= status < 500 and status not in (408, 429):
        return Outcome.REFUSED
    return Outcome.FAILED


# Recording


def next_wait(outcome: Outcome, tries: int) -> float | None:
    """Seconds until the next try, or None when it is time to stop and tell someone."""
    refused = outcome in (Outcome.REFUSED, Outcome.REDIRECTED)
    if tries >= (MAX_TRIES_WHEN_REFUSED if refused else MAX_TRIES):
        return None
    return RETRY_WAITS[tries - 1] * random.uniform(1 - JITTER, 1 + JITTER)


async def record(pool: AsyncConnectionPool, job: Job, reply: Reply) -> None:
    """Save the reply and decide what happens next.

    If our lease ran out and someone else took over, we may only add good news: an accepted
    event is accepted, whoever hears about it.
    """
    accepted = reply.outcome is Outcome.ACCEPTED
    wait = None if accepted else next_wait(reply.outcome, job.tries)
    state = "delivered" if accepted else "gave_up" if wait is None else "pending"
    async with pool.connection() as conn:
        await conn.execute(
            """
            UPDATE attempts
            SET finished_at = now(), outcome = %s, status = %s,
                response_headers = %s, response_body = %s, detail = %s
            WHERE id = %s
            """,
            (
                reply.outcome,
                reply.status,
                Jsonb([[n, v.replace("\x00", "")] for n, v in reply.headers]),
                reply.body,
                reply.detail,
                job.attempt_id,
            ),
        )
        await conn.execute(
            """
            UPDATE deliveries
            SET state = %(state)s,
                next_attempt_at = now() + make_interval(secs => %(wait)s),
                finished_at = CASE WHEN %(state)s <> 'pending' THEN now() END,
                lease_token = NULL, lease_until = NULL
            WHERE id = %(id)s
              AND (lease_token = %(lease)s OR (%(accepted)s AND state <> 'delivered'))
            """,
            {
                "state": state,
                "wait": wait or 0,
                "id": job.delivery_id,
                "lease": job.lease_token,
                "accepted": accepted,
            },
        )
