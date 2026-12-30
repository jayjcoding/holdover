"""Who is told what, and when. The other end is a stand-in that remembers what it was sent."""

import asyncio
import json
import re

import httpx
import pytest
from test_delivery import add_events, claim
from test_incidents import NO, bring_back, drain, pay
from test_outage import answer, take_down
from test_push import AUTH, BROWSER
from test_recovery import refuse_all
from test_screens import get, post, sign_in

from holdover import alerts, outbound, push
from holdover.alerts import Alert

SLACK = "https://hooks.slack.com/services/T0/B0/made-up"
PHONE = "https://web.push.apple.com/made-up"


class World:
    """The outside world: records requests, and answers as told."""

    def __init__(self, space):
        self.space, self.requests, self.status = space, [], 200
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))
        self.teller = alerts.Teller(space.pool, space.vault, client, push.Signer("test-secret"),
                                    "http://holdover.test")  # fmt: skip

    def _answer(self, request):
        if isinstance(self.status, Exception):
            raise self.status
        self.requests.append(request)
        return httpx.Response(self.status)

    async def tick(self):
        """One round. Returns the Slack messages it caused."""
        before = len(self.requests)
        await self.teller.run_once()
        return [json.loads(r.content)["text"] for r in self.requests[before:]
                if r.url.host == "hooks.slack.com"]  # fmt: skip

    async def add_slack(self):
        # The worker serves every workspace, so stop it telling those of earlier tests.
        await self.space.rows("DELETE FROM channels WHERE workspace_id <> %s", self.space.id)
        async with self.space.pool.connection() as conn:
            assert await alerts.add_channel(
                conn, self.space.vault, self.space.id, "webhook", "Slack", {"url": SLACK}
            )
        assert "Alerts are on" in (await self.tick())[0]

    async def earlier(self, minutes):
        """Let time pass, by moving everything that happened into the past."""
        for table, columns in {
            "incidents": ["began_at", "watch_from", "back_at"],
            "deliveries": ["finished_at"],
            "destinations": ["told_gave_up_at"],
            "alert_sends": ["next_try_at"],
        }.items():
            moved = ", ".join(f"{c} = {c} - make_interval(mins => {minutes})" for c in columns)
            await self.space.rows(f"UPDATE {table} SET {moved}")


async def not_samples(space):
    await space.rows("DELETE FROM sample_apps")


def test_an_outage_is_told_once_and_then_the_all_clear(run):
    async def body(space):
        world = World(space)
        await not_samples(space)
        await take_down(space, 5)
        await world.earlier(30)
        assert await world.tick() == []  # nobody to tell yet
        await world.add_slack()
        # Turning alerts on in the middle of an outage tells her about it straight away.
        said = [json.loads(r.content)["text"] for r in world.requests]
        assert any("*Storefront is down*" in text and "5 events are safe" in text for text in said)
        assert await world.tick() == []
        await bring_back(space)
        (text,) = await world.tick()
        assert "*Storefront is back*" in text and "5 events arrived late. Nothing to do." in text
        assert "|Open Holdover>" in text
        assert await world.tick() == []

    run(body)


@pytest.mark.parametrize(
    ("sample", "paid", "quiet_at", "told_at"), [(1, 0, 0, 2), (0, 1, 4, 6), (0, 0, 9, 11)]
)
def test_how_long_we_wait(run, sample, paid, quiet_at, told_at):
    async def body(space):
        world = World(space)
        await world.add_slack()
        if not sample:
            await not_samples(space)
        await pay(space, "maya@example.com", paid)
        await take_down(space, 5)
        await world.earlier(quiet_at)
        assert await world.tick() == []
        await world.earlier(told_at - quiet_at)
        (text,) = await world.tick()
        assert "Storefront is down" in text
        assert ("1 customer at Medium" in text) is bool(paid)
        assert "maya" not in text.lower()  # it may be read on a locked screen

    run(body)


def test_short_outages_say_nothing(run):
    async def body(space):
        world = World(space)
        await world.add_slack()
        await take_down(space, 5)
        assert await world.tick() == []
        await bring_back(space)
        await world.earlier(30)
        assert await world.tick() == []

    run(body)


def test_down_again_after_the_all_clear_is_news(run):
    async def body(space):
        world = World(space)
        await world.add_slack()
        for _ in range(2):
            await take_down(space, 5)
            await world.earlier(2)
            assert "is down" in (await world.tick())[0]
            await bring_back(space)
            assert "is back" in (await world.tick())[0]

    run(body)


def test_events_that_need_her_are_gathered_into_one_alert(run):
    async def body(space):
        world = World(space)
        await world.add_slack()
        await refuse_all(space, 3)
        assert await world.tick() == []  # more may follow
        await world.earlier(1)
        (text,) = await world.tick()
        assert "*3 events need you*" in text
        await refuse_all(space, 1)
        await world.earlier(1)
        assert await world.tick() == []  # told a moment ago
        await world.earlier(20)
        assert "*4 events need you*" in (await world.tick())[0]
        await world.earlier(60)
        assert await world.tick() == []

    run(body)


def test_the_all_clear_says_what_is_left(run):
    async def body(space):
        world = World(space)
        await world.add_slack()
        await take_down(space, 5)
        await world.earlier(2)
        await world.tick()
        await bring_back(space, NO)
        (text,) = await world.tick()
        assert "1 of 5 events have arrived. 4 need you." in text
        await world.earlier(1)
        assert await world.tick() == []  # not said twice in two ways

    run(body)


def test_a_wrong_secret_is_told_once_until_it_changes(run):
    async def body(space):
        await sign_in(space)
        world = World(space)
        await world.add_slack()
        for _ in range(3):
            await space.client.post(space.address("stripe"), content=b"{}")
        assert "*Stripe events are being refused*" in (await world.tick())[0]
        assert await world.tick() == []
        assert "3 requests from Stripe were refused" in await get(space, "/")
        await post(space, f"/sources/{space.sources['stripe']['id']}/secret", secret="whsec_new")
        assert await world.tick() == []
        await space.client.post(space.address("stripe"), content=b"{}")
        assert len(await world.tick()) == 1

    run(body)


def test_a_failed_alert_is_tried_again_and_shown(run):
    async def body(space):
        await sign_in(space)
        world = World(space)
        await world.add_slack()
        await refuse_all(space, 1)
        await world.earlier(1)
        for problem in (500, httpx.ConnectError("no")):
            world.status = problem
            await world.tick()
            assert "Alerts are not reaching Slack." in await get(space, "/")
            await world.earlier(120)
        world.status = 200
        assert len(await world.tick()) == 1
        assert "Alerts are not reaching" not in await get(space, "/")

        world.status = 410
        await post(space, f"/alerts/{(await channels(space))[0]['id']}/test")
        await world.tick()
        (channel,) = await channels(space)
        assert channel["stopped_at"] and "no longer takes alerts" in await get(space, "/setup")
        await world.earlier(120)
        world.status = 200
        assert await world.tick() == []

    run(body)


async def channels(space):
    return await space.rows("SELECT * FROM channels WHERE workspace_id = %s ORDER BY id", space.id)


def test_a_browser_can_be_added_tested_and_removed(run):
    async def body(space):
        await sign_in(space)
        world = World(space)
        form = {"endpoint": PHONE, "p256dh": BROWSER, "auth": AUTH}
        page = await post(space, "/alerts/browser", **form)
        assert "Alerts are on" in page.text
        await post(space, "/alerts/browser", **form)  # pressing it again adds nothing
        (channel,) = await channels(space)
        assert PHONE.encode() not in bytes(channel["address"])
        await world.tick()
        request = world.requests[0]
        assert str(request.url) == PHONE and request.headers["content-encoding"] == "aes128gcm"
        assert request.headers["authorization"].startswith("vapid t=")
        for bad in ({"endpoint": "https://169.254.169.254/"}, {"p256dh": "no"}):
            assert (await post(space, "/alerts/browser", **form | bad)).status_code == 422
        await post(space, f"/alerts/{channel['id']}/remove")
        assert await channels(space) == []

    run(body)


def test_adding_a_webhook(run, monkeypatch):
    async def public(host, port):
        return ["93.184.216.34"]

    async def body(space):
        await sign_in(space)
        for bad in ("http://hooks.slack.com/x", "https://holdover.test/in/x", "nonsense"):
            assert (await post(space, "/alerts/webhook", url=bad)).status_code == 422
        for n in range(alerts.MOST_CHANNELS):
            reply = await post(space, "/alerts/webhook", url=f"https://discord.com/api/{n}")
            assert reply.status_code == 200
        reply = await post(space, "/alerts/webhook", url="https://discord.com/api/more")
        assert reply.status_code == 422 and "Remove one first" in reply.text
        assert "discord.com/api" not in await get(space, "/setup")  # it works like a password

    monkeypatch.setattr(outbound, "look_up", public)
    run(body)


def test_app_names_cannot_play_tricks():
    alert = Alert("t", "@everyone <!channel> is down", "Words & more", "/incidents/1")
    slack = alerts.webhook_body(SLACK, alert, "http://x")
    assert "<!channel>" not in slack["text"] and "&lt;!channel&gt;" in slack["text"]
    discord = alerts.webhook_body("https://discord.com/api/webhooks/1", alert, "http://x")
    assert discord["allowed_mentions"] == {"parse": []}
    assert set(alerts.webhook_body("https://other.example", alert, "")) == {"title", "text", "link"}


def test_two_workers_say_it_once(run):
    async def body(space):
        world = World(space)
        await world.add_slack()
        await take_down(space, 5)
        await world.earlier(2)
        said = await asyncio.gather(*(world.teller.run_once() for _ in range(4)))
        assert len(said) == 4
        texts = [json.loads(r.content)["text"] for r in world.requests]
        assert sum("is down" in text for text in texts) == 1

    run(body)


def test_phone_home_screen(run):
    async def body(space):
        assert (await space.client.get("/manifest.webmanifest")).json()["start_url"] == "/"
        await sign_in(space)
        manifest = (await space.client.get("/manifest.webmanifest")).json()
        assert manifest["start_url"] == f"/w/{space.token}"
        for icon in manifest["icons"]:
            assert (await space.client.get(icon["src"])).status_code == 200
        worker = await space.client.get("/sw.js")
        assert re.match("(text|application)/javascript", worker.headers["content-type"])

    run(body)


def test_paused_apps_are_not_news(run):
    async def body(space):
        world = World(space)
        await world.add_slack()
        await take_down(space, 5)
        await space.rows("UPDATE destinations SET paused_at = now()")
        await world.earlier(30)
        assert await world.tick() == []
        await add_events(space, 1)
        assert await claim(space) == []

    run(body)


def test_nothing_is_said_about_an_app_that_recovers_while_events_still_drain(run):
    async def body(space):
        world = World(space)
        await world.add_slack()
        await take_down(space, 12)
        await world.earlier(2)
        await world.tick()
        await space.rows("UPDATE destinations SET next_check_at = now()")
        await answer(space, await claim(space), alerts_ok := NO)
        assert alerts_ok is NO
        assert await world.tick() == []  # back, with events still on their way
        await drain(space, NO)
        assert "is back" in (await world.tick())[0]

    run(body)
