"""Moving an event to an app: claiming work, making the request, recording what came back.

Every step is written so that the process can die on any line without losing an event. The
price is that an app may occasionally get the same event twice.
"""

import asyncio
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum

import httpx
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from . import health, incidents, senders
from .health import Health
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

# Answers about this one event. Any other 4xx is more likely about the whole app: a broken
# deploy answers 404 to everything, an expired key 401. Those are outages, not bad events.
REFUSALS = {400, 409, 413, 415, 422}
JITTER = 0.1

KEPT_FOR_FIRST = 16  # slots that only an app with nothing in the air may use

LEASE_MARGIN_S = 15  # how long past its timeout a request may run before we presume it lost
RESPONSE_LIMIT = 4 * 1024

# Headers about one connection, or added by proxies on the way in. Not part of the event.
NOT_FORWARDED = {
    "accept-encoding", "cdn-loop", "connection", "content-length", "cookie", "expect",
    "forwarded", "host", "keep-alive", "proxy-authorization", "proxy-connection", "rndr-id",
    "te", "trailer", "transfer-encoding", "true-client-ip", "upgrade", "via",
}  # fmt: skip
NOT_FORWARDED_PREFIXES = ("cf-", "x-forwarded-", "x-render-", "render-", "holdover-")


class Outcome(StrEnum):
    ACCEPTED = "accepted"  # 2xx
    REFUSED = "refused"  # the app is up and does not want this event
    ASKED_TO_WAIT = "asked_to_wait"  # 429 or 503 with Retry-After
    REDIRECTED = "redirected"  # 3xx: the URL is probably wrong
    FAILED = "failed"  # any other answer
    UNREACHABLE = "unreachable"  # no connection
    TIMED_OUT = "timed_out"  # no answer; the app may still have processed it
    NOT_SENT = "not_sent"  # our fault: we could not prepare the request
    INTERRUPTED = "interrupted"  # we stopped mid-request; outcome unknown


@dataclass(frozen=True)
class Job:
    delivery_id: int
    attempt_id: int
    lease_token: str
    destination_id: int
    is_check: bool  # finding out whether an app that is down has come back
    tries: int  # how much of the budget is used, including this one unless it is a check
    attempts_made: int  # every request so far, including this one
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
    wait: timedelta | None = None  # only when asked to wait


# Claiming


async def claim(pool: AsyncConnectionPool, limit: int) -> list[Job]:
    """Take up to `limit` due deliveries and record that each attempt has started.

    Each app has its own number of slots, so a slow app can only fill its own. The next slot goes
    to the app using the fewest, and the last few are kept for apps using none. There are more of
    those than a workspace can have apps, so its slow apps can never shut out a healthy one.

    An app that is down gets nothing except, when a check is due, the one event that has waited
    longest since it was last tried. Rotating like this means a bad event cannot keep an app
    looking down.

    The claim is committed before any request is made: if we die after this, the lease runs out
    and `release_expired` puts the work back.
    """
    async with pool.connection() as conn:
        claimed = await conn.execute(
            """
            WITH waiting AS MATERIALIZED (
                SELECT * FROM destinations d
                WHERE d.paused_at IS NULL AND d.removed_at IS NULL
                  AND (d.limited_until IS NULL OR d.limited_until <= now()) AND EXISTS (
                    SELECT FROM deliveries p WHERE p.destination_id = d.id AND p.state = 'pending'
                )
            ),
            queue AS (
                SELECT next.id, next.is_check, next.turn,
                       row_number() OVER (ORDER BY next.turn, next.id) AS place
                FROM waiting app
                CROSS JOIN LATERAL (
                    SELECT count(*) AS busy FROM deliveries s
                    WHERE s.destination_id = app.id AND s.state = 'sending'
                ) now_sending
                CROSS JOIN LATERAL (
                    SELECT due.id, false AS is_check,
                           busy + row_number() OVER (ORDER BY due.next_attempt_at, due.id)
                               AS turn
                    FROM (
                        SELECT id, next_attempt_at FROM deliveries
                        WHERE destination_id = app.id AND app.down_since IS NULL
                          AND (app.hold_until IS NULL OR app.hold_until <= now())
                          AND state = 'pending' AND next_attempt_at <= now()
                        ORDER BY next_attempt_at, id
                        LIMIT greatest(0, coalesce(app.slots_now, app.max_in_flight) - busy)
                        FOR UPDATE SKIP LOCKED
                    ) due
                    UNION ALL
                    SELECT longest.id, true, 0
                    FROM (
                        SELECT id FROM deliveries
                        WHERE destination_id = app.id AND app.down_since IS NOT NULL
                          AND app.next_check_at <= now() AND busy = 0
                          AND state = 'pending'
                        ORDER BY last_attempt_at NULLS FIRST, id
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    ) longest
                ) next
            ),
            picked AS (
                SELECT id, is_check FROM queue
                WHERE place <= %(limit)s AND (turn <= 1 OR place <= %(limit)s - %(kept)s)
            ),
            leased AS (
                UPDATE deliveries d
                SET state = 'sending',
                    asked_at = NULL,
                    tries = d.tries + CASE WHEN picked.is_check THEN 0 ELSE 1 END,
                    attempts_made = d.attempts_made + 1,
                    last_attempt_at = now(),
                    lease_token = gen_random_uuid(),
                    lease_until = now() + make_interval(secs => app.timeout_s + %(margin)s)
                FROM picked, destinations app, deliveries before
                WHERE d.id = picked.id AND app.id = d.destination_id AND d.state = 'pending'
                  AND before.id = d.id
                RETURNING d.id, d.event_id, d.destination_id, picked.is_check, d.tries,
                          before.asked_at IS NOT NULL AS was_asked,
                          d.attempts_made, d.lease_token, app.url, app.timeout_s
            ),
            started AS (
                INSERT INTO attempts (delivery_id, number, trigger, lease_token, url)
                SELECT id, attempts_made, CASE WHEN is_check THEN 'check'
                                                WHEN was_asked THEN 'manual' ELSE 'auto' END,
                       lease_token, url
                FROM leased
                RETURNING id, delivery_id
            )
            SELECT leased.*, started.id AS attempt_id, e.headers, e.body, s.kind, s.secret
            FROM leased
            JOIN started ON started.delivery_id = leased.id
            JOIN events e ON e.id = leased.event_id
            JOIN sources s ON s.id = e.source_id
            ORDER BY leased.id
            """,
            {"limit": limit, "kept": KEPT_FOR_FIRST, "margin": LEASE_MARGIN_S},
        )
        rows = await claimed.fetchall()
    return [
        Job(
            delivery_id=row["id"],
            attempt_id=row["attempt_id"],
            lease_token=str(row["lease_token"]),
            destination_id=row["destination_id"],
            is_check=row["is_check"],
            tries=row["tries"],
            attempts_made=row["attempts_made"],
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
        ("holdover-attempt", str(job.attempts_made)),
        ("accept-encoding", "identity"),
    ]


async def send(client: httpx.AsyncClient, vault: Vault, job: Job) -> Reply:
    """Make one request. The timeout covers the whole exchange, not each read."""
    try:
        named = outgoing_headers(job, vault)
    except Unreadable:
        return Reply(Outcome.NOT_SENT, detail="We could not read this source's signing secret")
    try:
        async with asyncio.timeout(job.timeout_s):
            headers = [(n.encode("latin-1"), v.encode("latin-1")) for n, v in named]
            async with client.stream(
                "POST", job.url, content=job.body, headers=headers, follow_redirects=False
            ) as response:
                body = await _read_start(response)
                wait = retry_after(response.headers.get("retry-after"))
                outcome = classify(response.status_code, wait)
                return Reply(
                    outcome=outcome,
                    status=response.status_code,
                    headers=[[n, v] for n, v in response.headers.multi_items()],
                    body=body,
                    wait=wait if outcome is Outcome.ASKED_TO_WAIT else None,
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


def classify(status: int, wait: timedelta | None = None) -> Outcome:
    if 200 <= status < 300:
        return Outcome.ACCEPTED
    if 300 <= status < 400:
        return Outcome.REDIRECTED
    if status in REFUSALS:
        return Outcome.REFUSED
    if status in (429, 503) and wait is not None:
        return Outcome.ASKED_TO_WAIT
    return Outcome.FAILED


def retry_after(value: str | None) -> timedelta | None:
    """Read a Retry-After header, which may hold seconds or a date."""
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return timedelta(seconds=min(int(value[:9]), health.LONGEST_HOLD.total_seconds()))
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(when - datetime.now(UTC), timedelta(0))


# Recording


def next_wait(outcome: Outcome, tries: int) -> float | None:
    """Seconds until the next try, or None when it is time to stop and tell someone."""
    if tries >= (MAX_TRIES_WHEN_REFUSED if outcome is Outcome.REFUSED else MAX_TRIES):
        return None
    return RETRY_WAITS[tries - 1] * random.uniform(1 - JITTER, 1 + JITTER)


def next_health(before: Health, now: datetime, max_slots: int, job: Job, reply: Reply) -> Health:
    match reply.outcome:
        case Outcome.ACCEPTED | Outcome.REFUSED:
            return health.answered(before, max_slots)
        case Outcome.ASKED_TO_WAIT:
            return health.asked_to_wait(before, now, reply.wait or timedelta(0), max_slots)
        case _ if job.is_check:
            return health.check_failed(before, now)
        case Outcome.NOT_SENT:
            return before  # not the app's doing
        case _:
            return health.failed(before, now, job.event_id, max_slots)


async def record(pool: AsyncConnectionPool, job: Job, reply: Reply) -> None:
    """Save the reply, update what we believe about the app, and decide what happens next.

    If our lease ran out and someone else took over, we may only add good news: an accepted
    event is accepted, whoever hears about it.
    """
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
        app_is_down = await _update_health(conn, job, reply)

        accepted = reply.outcome is Outcome.ACCEPTED
        # A check costs the event nothing, unless the app came back and refused this very event.
        tries = job.tries + (job.is_check and reply.outcome is Outcome.REFUSED)
        if accepted:
            state, wait = "delivered", 0
        elif app_is_down or (job.is_check and reply.outcome is not Outcome.REFUSED):
            state, wait = "pending", 0  # held; the app's own state decides when it goes
        else:
            wait = next_wait(reply.outcome, tries)
            state, wait = ("gave_up", 0) if wait is None else ("pending", wait)
        await conn.execute(
            """
            UPDATE deliveries
            SET state = %(state)s,
                tries = %(tries)s,
                next_attempt_at = now() + make_interval(secs => %(wait)s),
                finished_at = CASE WHEN %(state)s <> 'pending' THEN now() END,
                first_delivered_at = coalesce(first_delivered_at,
                                              CASE WHEN %(accepted)s THEN now() END),
                lease_token = NULL, lease_until = NULL
            WHERE id = %(id)s
              AND (lease_token = %(lease)s OR (%(accepted)s AND state <> 'delivered'))
            """,
            {
                "state": state,
                "tries": tries,
                "wait": wait,
                "id": job.delivery_id,
                "lease": job.lease_token,
                "accepted": accepted,
            },
        )


async def _update_health(conn: AsyncConnection, job: Job, reply: Reply) -> bool:
    """Apply health.py to the stored state. Returns whether the app is now down."""
    found = await conn.execute(
        """
        SELECT down_since, failing_since, failures, failing_events, next_check_at, hold_until,
               slots_now, max_in_flight, now() AS now
        FROM destinations WHERE id = %s
        FOR NO KEY UPDATE  -- the plain kind would make new events wait for us
        """,
        (job.destination_id,),
    )
    row = await found.fetchone()
    now, max_slots = row.pop("now"), row.pop("max_in_flight")
    before = Health(**row | {"failing_events": tuple(row["failing_events"])})
    after = next_health(before, now, max_slots, job, reply)
    if after != before:
        await conn.execute(
            """
            UPDATE destinations
            SET down_since = %s, failing_since = %s, failures = %s, failing_events = %s,
                next_check_at = %s, hold_until = %s, slots_now = %s
            WHERE id = %s
            """,
            (
                after.down_since,
                after.failing_since,
                after.failures,
                list(after.failing_events),
                after.next_check_at,
                after.hold_until,
                after.slots_now,
                job.destination_id,
            ),
        )
    if after.is_down and not before.is_down:
        await incidents.begin(
            conn, job.destination_id, after.down_since, reply.outcome, reply.status
        )
    if before.is_down and not after.is_down:
        await incidents.end(conn, job.destination_id)
        # Everything held is due now. Equal times leave the oldest event first.
        await conn.execute(
            "UPDATE deliveries SET next_attempt_at = now()"
            " WHERE destination_id = %s AND state = 'pending'",
            (job.destination_id,),
        )
    return after.is_down
