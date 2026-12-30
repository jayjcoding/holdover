"""Telling Riya when something needs her, and when it no longer does.

First we decide what is worth saying. The decision and the message are stored together, so
nothing is said twice or forgotten. Sending happens afterwards and is tried again if it fails.
Messages carry counts and app names, never customers: they show up on locked screens.
"""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from . import impact, incidents, outbound, push
from .impact import Level
from .vault import Unreadable, Vault

DOWN_FOR = timedelta(minutes=10)
DOWN_FOR_WHEN_PAID = timedelta(minutes=5)  # somebody has paid and is waiting
DOWN_FOR_SAMPLE = timedelta(minutes=1)  # sample apps, so that alerts can be tried out
SETTLE = timedelta(minutes=5)  # how long an all-clear waits for the last events to arrive
GATHER = timedelta(seconds=20)  # so that ten events giving up make one alert, not ten
QUIET_AFTER = timedelta(minutes=15)

MOST_CHANNELS = 10
TRY_AGAIN_S = [30, 120, 600, 3600, 0]  # after each try; the last is never used
ANSWER_WITHIN_S = 10

HAS_CHANNEL = """EXISTS (SELECT FROM channels c
    WHERE c.workspace_id = d.workspace_id AND c.stopped_at IS NULL)"""


@dataclass(frozen=True)
class Alert:
    topic: str
    title: str
    words: str
    link: str


@dataclass
class Teller:
    pool: AsyncConnectionPool
    vault: Vault
    client: httpx.AsyncClient
    signer: push.Signer
    base_url: str

    async def run_once(self) -> None:
        async with self.pool.connection() as conn:
            for look in (_apps_down, _apps_back, _events_stuck, _senders_refused, _no_room):
                async with conn.transaction():
                    await look(conn)
        await self.send_due()

    async def send_due(self) -> None:
        """Take what is due and send it. The next try is booked first, in case we stop here."""
        async with self.pool.connection() as conn:
            found = await conn.execute(
                """
                WITH due AS (
                    SELECT s.alert_id, s.channel_id FROM alert_sends s
                    JOIN channels c ON c.id = s.channel_id AND c.stopped_at IS NULL
                    WHERE s.sent_at IS NULL AND s.next_try_at <= now() AND s.tries < %(most)s
                    ORDER BY s.next_try_at LIMIT 20 FOR UPDATE OF s SKIP LOCKED
                )
                UPDATE alert_sends s
                SET tries = s.tries + 1,
                    next_try_at = now() + make_interval(secs => (%(waits)s::int[])[s.tries + 1])
                FROM due, alerts a, channels c
                WHERE s.alert_id = due.alert_id AND s.channel_id = due.channel_id
                  AND a.id = s.alert_id AND c.id = s.channel_id
                RETURNING s.alert_id, s.channel_id, c.kind, c.address,
                          a.topic, a.title, a.words, a.link
                """,
                {"most": len(TRY_AGAIN_S), "waits": TRY_AGAIN_S},
            )
            due = await found.fetchall()
        await asyncio.gather(*map(self._send, due))

    async def _send(self, row: dict) -> None:
        problem, gone = await self._post(row)
        async with self.pool.connection() as conn:
            if problem is None:
                await conn.execute(
                    "UPDATE alert_sends SET sent_at = now()"
                    " WHERE alert_id = %s AND channel_id = %s",
                    (row["alert_id"], row["channel_id"]),
                )
            await conn.execute(
                """
                UPDATE channels
                SET problem = %(problem)s,
                    last_ok_at = CASE WHEN %(problem)s::text IS NULL THEN now() ELSE last_ok_at END,
                    stopped_at = CASE WHEN %(gone)s THEN now() END
                WHERE id = %(id)s
                """,
                {"problem": problem, "gone": gone, "id": row["channel_id"]},
            )

    async def _post(self, row: dict) -> tuple[str | None, bool]:
        """Returns what went wrong, if anything, and whether the address is gone for good."""
        alert = Alert(row["topic"], row["title"], row["words"], row["link"])
        try:
            address = json.loads(self.vault.unlock(row["address"]))
            url, headers, body = (
                self._for_browser(address, alert)
                if row["kind"] == "push"
                else self._for_webhook(address, alert)
            )
            async with asyncio.timeout(ANSWER_WITHIN_S):
                async with self.client.stream(
                    "POST", url, content=body, headers=headers, follow_redirects=False
                ) as answer:
                    status = answer.status_code
        except Unreadable:
            return "We can no longer read this address. Add it again", True
        except (TimeoutError, httpx.TimeoutException):
            return "It did not answer in time", False
        except (httpx.HTTPError, httpx.InvalidURL, OSError):
            return "We could not connect to it", False
        if 200 <= status < 300:
            return None, False
        if status in (404, 410):
            return "It no longer takes alerts. Add it again", True
        return f"It answered {status}", False

    def _for_browser(self, address: dict, alert: Alert) -> tuple[str, dict, bytes]:
        message = {"title": alert.title, "body": alert.words, "link": alert.link,
                   "topic": alert.topic}  # fmt: skip
        headers = {
            "authorization": self.signer.authorization(address["url"], self.base_url),
            "content-encoding": "aes128gcm",
            "content-type": "application/octet-stream",
            "ttl": str(push.KEEP_FOR_S),
            "urgency": "high",
        }
        sealed = push.encrypt(json.dumps(message).encode(), address["p256dh"], address["auth"])
        return address["url"], headers, sealed

    def _for_webhook(self, address: dict, alert: Alert) -> tuple[str, dict, bytes]:
        link = self.base_url + alert.link
        body = webhook_body(address["url"], alert, link)
        return address["url"], {"content-type": "application/json"}, json.dumps(body).encode()


def webhook_body(url: str, alert: Alert, link: str) -> dict:
    host = urlsplit(url).hostname or ""
    if host == "hooks.slack.com":
        title, words = map(_slack_text, (alert.title, alert.words))
        return {"text": f"*{title}*\n{words}\n<{link}|Open Holdover>"}
    if host in ("discord.com", "discordapp.com"):
        # An app may be named @everyone. That must not wake everyone.
        return {
            "content": f"**{alert.title}**\n{alert.words}\n{link}",
            "allowed_mentions": {"parse": []},
        }
    return {"title": alert.title, "text": alert.words, "link": link}


def _slack_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# Deciding what to say. Each of these runs in a transaction of its own.


async def _apps_down(conn: AsyncConnection) -> None:
    found = await conn.execute(
        f"""
        SELECT i.id, d.workspace_id, i.watch_from
        FROM incidents i JOIN destinations d ON d.id = i.destination_id
        WHERE i.back_at IS NULL AND i.told_at IS NULL
          AND d.paused_at IS NULL AND d.removed_at IS NULL AND {HAS_CHANNEL}
          AND i.watch_from <= now() - CASE
              WHEN EXISTS (SELECT FROM sample_apps m WHERE m.destination_id = d.id)
                  THEN %(sample)s
              WHEN EXISTS (SELECT FROM deliveries v JOIN events e ON e.id = v.event_id
                           WHERE v.incident_id = i.id AND e.customer_email IS NOT NULL
                             AND v.first_delivered_at IS NULL AND e.type = ANY(%(payments)s))
                  THEN %(paid)s
              ELSE %(usual)s END
        FOR UPDATE OF i SKIP LOCKED
        """,
        {
            "sample": DOWN_FOR_SAMPLE,
            "paid": DOWN_FOR_WHEN_PAID,
            "usual": DOWN_FOR,
            "payments": list(impact.PAYMENTS),
        },
    )
    for row in await found.fetchall():
        incident = await incidents.one(conn, row["workspace_id"], row["id"])
        lasted = incident["now"] - incident["began_at"]
        words = [
            f"No events accepted for {_minutes(lasted)}.",
            f"{_count(incident['going'], 'event is', 'events are')} safe and waiting.",
            _levels(incident["levels"]),
        ]
        await _say(conn, row["workspace_id"], _about(incident, "is down", words))
        await conn.execute("UPDATE incidents SET told_at = now() WHERE id = %s", (row["id"],))


async def _apps_back(conn: AsyncConnection) -> None:
    """Only after an alert, and once we can say how it ended."""
    found = await conn.execute(
        """
        SELECT i.id, d.workspace_id, i.destination_id
        FROM incidents i JOIN destinations d ON d.id = i.destination_id
        WHERE i.told_at IS NOT NULL AND i.back_at IS NOT NULL AND i.told_back_at IS NULL
          AND d.removed_at IS NULL
          AND (i.back_at < now() - %s OR NOT EXISTS (
              SELECT FROM deliveries v
              WHERE v.incident_id = i.id AND v.state IN ('pending', 'sending')))
        FOR UPDATE OF i SKIP LOCKED
        """,
        (SETTLE,),
    )
    for row in await found.fetchall():
        incident = await incidents.one(conn, row["workspace_id"], row["id"])
        held, arrived, stuck = incident["held"], incident["arrived"], incident["gave_up"]
        if arrived == held:
            words = [f"{_count(held, 'event', 'events')} arrived late.", "Nothing to do."]
        else:
            words = [f"{arrived:,} of {held:,} events have arrived."]
            if stuck:
                words.append(f"{_count(stuck, 'needs', 'need')} you.")
            elif incident["going"]:
                words.append("The rest follow.")
            if left := incident["cancelled"]:
                words.append(f"{left:,} {'was' if left == 1 else 'were'} left unsent.")
        await _say(conn, row["workspace_id"], _about(incident, "is back", words))
        await conn.execute("UPDATE incidents SET told_back_at = now() WHERE id = %s", (row["id"],))
        if stuck:  # said just now, so do not say it again below
            await conn.execute(
                "UPDATE destinations SET told_gave_up_at = now() WHERE id = %s",
                (row["destination_id"],),
            )


async def _events_stuck(conn: AsyncConnection) -> None:
    found = await conn.execute(
        f"""
        SELECT d.id, d.name, d.workspace_id,
               (SELECT count(*) FROM deliveries v
                WHERE v.destination_id = d.id AND v.state = 'gave_up') AS stuck
        FROM destinations d
        WHERE d.removed_at IS NULL AND {HAS_CHANNEL}
          AND (d.told_gave_up_at IS NULL OR d.told_gave_up_at < now() - %(quiet)s)
          AND EXISTS (SELECT FROM deliveries v
                      WHERE v.destination_id = d.id AND v.state = 'gave_up'
                        AND v.finished_at > coalesce(d.told_gave_up_at, '-infinity')
                        AND v.finished_at < now() - %(gather)s)
        FOR UPDATE OF d SKIP LOCKED
        """,
        {"quiet": QUIET_AFTER, "gather": GATHER},
    )
    for row in await found.fetchall():
        one = row["stuck"] == 1
        await _say(
            conn,
            row["workspace_id"],
            Alert(
                f"stuck-{row['id']}",
                f"{_count(row['stuck'], 'event needs', 'events need')} you",
                f"{row['name']} did not accept {'it' if one else 'them'}, so we stopped trying."
                f" {'It is' if one else 'They are'} safe in Holdover.",
                f"/events?status=gave_up&app={row['id']}",
            ),
        )
        await conn.execute(
            "UPDATE destinations SET told_gave_up_at = now() WHERE id = %s", (row["id"],)
        )


async def _senders_refused(conn: AsyncConnection) -> None:
    """Once, until the secret is changed. Setup keeps the count."""
    found = await conn.execute(
        f"""
        SELECT d.id, d.name, d.workspace_id FROM sources d
        WHERE d.refused > 0 AND d.told_refused_at IS NULL AND {HAS_CHANNEL}
        FOR UPDATE OF d SKIP LOCKED
        """
    )
    for row in await found.fetchall():
        await _say(
            conn,
            row["workspace_id"],
            Alert(
                f"refused-{row['id']}",
                f"{row['name']} events are being refused",
                "The signing secret does not match. Save the right one in Setup to let them in.",
                "/setup#senders",
            ),
        )
        await conn.execute("UPDATE sources SET told_refused_at = now() WHERE id = %s", (row["id"],))


async def _no_room(conn: AsyncConnection) -> None:
    found = await conn.execute(
        """
        SELECT w.id FROM workspaces w
        WHERE w.full_since IS NOT NULL AND w.told_full_at IS NULL AND EXISTS (
            SELECT FROM channels c WHERE c.workspace_id = w.id AND c.stopped_at IS NULL)
        FOR UPDATE OF w SKIP LOCKED
        """
    )
    for row in await found.fetchall():
        alert = Alert(
            "full",
            "Holdover is full",
            "New events are being refused. Send or clear the ones that are stuck to make room.",
            "/events?status=gave_up",
        )
        await _say(conn, row["id"], alert)
        await conn.execute("UPDATE workspaces SET told_full_at = now() WHERE id = %s", (row["id"],))


def _about(incident: dict, what: str, words: list[str]) -> Alert:
    return Alert(
        topic=f"incident-{incident['id']}",
        title=f"{incident['app']} {what}",
        words=" ".join(filter(None, words)),
        link=f"/incidents/{incident['id']}",
    )


def _levels(levels: dict[Level, int]) -> str:
    worst = next((level for level in reversed(Level) if levels[level]), Level.LOW)
    if worst is Level.LOW:
        return ""
    return f"{_count(levels[worst], 'customer', 'customers')} at {worst.word}."


def _count(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _minutes(lasted: timedelta) -> str:
    minutes = int(lasted.total_seconds() // 60)
    if minutes < 60:
        return _count(max(minutes, 1), "minute", "minutes")
    return f"{minutes // 60} h {minutes % 60} min"


async def _say(
    conn: AsyncConnection, workspace_id: int, alert: Alert, channel_id: int | None = None
) -> None:
    await conn.execute(
        """
        WITH said AS (
            INSERT INTO alerts (workspace_id, topic, title, words, link)
            VALUES (%(workspace)s, %(topic)s, %(title)s, %(words)s, %(link)s) RETURNING id
        )
        INSERT INTO alert_sends (alert_id, channel_id)
        SELECT said.id, c.id FROM said, channels c
        WHERE c.workspace_id = %(workspace)s AND c.stopped_at IS NULL
          AND (%(channel)s::bigint IS NULL OR c.id = %(channel)s)
        """,
        {
            "workspace": workspace_id, "channel": channel_id, "topic": alert.topic,
            "title": alert.title, "words": alert.words, "link": alert.link,
        },
    )  # fmt: skip


# Channels


def address_hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


async def add_channel(
    conn: AsyncConnection, vault: Vault, workspace_id: int, kind: str, name: str, address: dict
) -> bool:
    """Adding the same address again repairs it. Returns False when the workspace is full."""
    await conn.execute("SELECT FROM workspaces WHERE id = %s FOR UPDATE", (workspace_id,))
    added = await conn.execute(
        """
        INSERT INTO channels (workspace_id, kind, name, address, address_hash)
        SELECT %(workspace)s, %(kind)s, %(name)s, %(address)s, %(hash)s
        WHERE (SELECT count(*) FROM channels
               WHERE workspace_id = %(workspace)s AND address_hash <> %(hash)s) < %(most)s
        ON CONFLICT (workspace_id, address_hash) DO UPDATE
        SET name = excluded.name, address = excluded.address, problem = NULL, stopped_at = NULL
        RETURNING id
        """,
        {
            "workspace": workspace_id, "kind": kind, "name": name,
            "address": vault.lock(json.dumps(address)), "hash": address_hash(address["url"]),
            "most": MOST_CHANNELS,
        },
    )  # fmt: skip
    channel = await added.fetchone()
    if channel is None:
        return False
    await test_channel(conn, workspace_id, channel["id"])
    return True


async def test_channel(conn: AsyncConnection, workspace_id: int, channel_id: int) -> None:
    hello = Alert("test", "Alerts are on", "This is what one looks like.", "/setup#alerts")
    await _say(conn, workspace_id, hello, channel_id)


async def remove_channel(conn: AsyncConnection, workspace_id: int, channel_id: int) -> None:
    await conn.execute(
        "DELETE FROM channels WHERE id = %s AND workspace_id = %s", (channel_id, workspace_id)
    )


async def overview(conn: AsyncConnection, workspace_id: int) -> dict:
    found = await conn.execute(
        "SELECT id, kind, name, problem, stopped_at, last_ok_at, address_hash FROM channels"
        " WHERE workspace_id = %s ORDER BY id",
        (workspace_id,),
    )
    channels = await found.fetchall()
    found = await conn.execute(
        """
        SELECT a.title, a.words, a.link, a.created_at,
               count(s.channel_id) FILTER (WHERE s.sent_at IS NOT NULL) AS sent,
               count(s.channel_id) FILTER (WHERE s.sent_at IS NULL) AS unsent
        FROM alerts a LEFT JOIN alert_sends s ON s.alert_id = a.id
        WHERE a.workspace_id = %s GROUP BY a.id ORDER BY a.id DESC LIMIT 10
        """,
        (workspace_id,),
    )
    return {"channels": channels, "alerts": await found.fetchall()}


async def webhook_problem(url: str, base_url: str) -> str | None:
    if not url.startswith("https://"):
        return "The address needs to start with https://."
    return await outbound.problem_with(url, base_url)


def webhook_name(url: str) -> str:
    host = urlsplit(url).hostname or "Webhook"
    known = {"hooks.slack.com": "Slack", "discord.com": "Discord", "discordapp.com": "Discord"}
    return known.get(host, host)


def browser_name(user_agent: str) -> str:
    """Good enough to tell two of her own devices apart."""
    browsers = [("Edg", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("FxiOS", "Firefox"),
                ("CriOS", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari")]  # fmt: skip
    devices = [("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
               ("Mac OS X", "Mac"), ("Windows", "Windows"), ("Linux", "Linux")]  # fmt: skip
    browser = next((name for mark, name in browsers if mark in user_agent), "A browser")
    device = next((name for mark, name in devices if mark in user_agent), None)
    return f"{browser} on {device}" if device else browser
