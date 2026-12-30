"""One app's trouble must not reach another, and made-up events must not reach a real app."""

import asyncio
import re
import time

import httpx
from test_delivery import VAULT, add_events, claim
from test_screens import get, post, sign_in

from holdover import apps, delivery, outbound, web, worker
from holdover.delivery import Job


async def connect(space, name, sources, url="https://shop.example.com/hooks"):
    async with space.pool.connection() as conn:
        return await apps.add(conn, space.id, name, url, [space.sources[s]["id"] for s in sources])


async def slow_apps(space, how_many):
    """As many slow apps as a workspace can have beside Ledger, each with a full queue."""
    await space.rows("DELETE FROM routes WHERE destination_id = %s", space.apps["Ledger"])
    slow = [space.apps["Storefront"]]
    for n in range(how_many - 1):
        slow.append(await connect(space, f"Slow {n}", ["generic"]))
        space.apps[f"Slow {n}"] = slow[-1]
    await space.rows("UPDATE destinations SET max_in_flight = 10 WHERE id = ANY(%s)", slow)
    await add_events(space, 12)
    await space.rows("INSERT INTO routes VALUES (%s, %s)",
                     space.sources["github"]["id"], space.apps["Ledger"])  # fmt: skip
    return slow


def test_a_healthy_app_gets_a_slot_after_slow_ones_have_filled_theirs(run):
    async def body(space):
        await space.rows("UPDATE deliveries SET state = 'cancelled' WHERE state = 'pending'")
        slow = await slow_apps(space, 9)
        held: list[Job] = []
        for _ in range(4):  # nobody answers, so these slots stay taken
            held += await claim(space, worker.MAX_IN_FLIGHT - len(held))
        assert {job.destination_id for job in held} == set(slow)

        await add_events(space, 3, "github")
        (job,) = await claim(space, worker.MAX_IN_FLIGHT - len(held))
        assert job.destination_id == space.apps["Ledger"]

    run(body)


def test_a_freed_slot_goes_to_the_app_with_the_fewest(run):
    async def body(space):
        await space.rows("UPDATE deliveries SET state = 'cancelled' WHERE state = 'pending'")
        await space.rows("UPDATE destinations SET max_in_flight = 10 WHERE workspace_id = %s",
                         space.id)  # fmt: skip
        await space.rows("DELETE FROM routes WHERE destination_id = %s", space.apps["Ledger"])
        await add_events(space, 20)
        await claim(space)
        await space.rows("INSERT INTO routes VALUES (%s, %s)",
                         space.sources["github"]["id"], space.apps["Ledger"])  # fmt: skip
        await space.rows("UPDATE destinations SET max_in_flight = 50 WHERE id = %s",
                         space.apps["Storefront"])  # fmt: skip
        await add_events(space, 5, "github")
        jobs = await claim(space, 5 + delivery.KEPT_FOR_FIRST)
        assert {job.destination_id for job in jobs} == {space.apps["Ledger"]}

    run(body)


def test_there_is_a_first_slot_for_every_app_a_workspace_can_have():
    assert apps.MOST_APPS <= delivery.KEPT_FOR_FIRST < worker.MAX_IN_FLIGHT


def test_an_event_that_comes_after_the_slow_apps_are_stuck_is_not_kept_waiting(run):
    """The same with the worker running, and requests that really hang."""

    async def body(space):
        await space.rows("UPDATE deliveries SET state = 'cancelled' WHERE state = 'pending'")
        await slow_apps(space, 9)
        ledger = (await space.rows("SELECT url FROM destinations WHERE id = %s",
                                   space.apps["Ledger"]))[0]["url"]  # fmt: skip
        hanging = 0

        async def answer(request):
            nonlocal hanging
            if str(request.url) != ledger:
                hanging += 1
                await asyncio.sleep(60)
            return httpx.Response(200, stream=httpx.ByteStream(b"Thanks"))

        async def nothing():
            pass

        teller = type("Quiet", (), {"run_once": staticmethod(nothing)})()
        client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        running = worker.Worker(space.pool, VAULT, client, teller)
        task = asyncio.create_task(running.run())
        try:
            before = -1
            while hanging != before:  # until the slow apps can take no more
                before = hanging
                await asyncio.sleep(1)
            assert hanging >= 20
            await add_events(space, 1, "github")
            sent = time.monotonic()
            while (await space.deliveries("Ledger"))[0]["state"] != "delivered":
                assert time.monotonic() - sent < 3, "a healthy app was kept waiting"
                await asyncio.sleep(0.05)
        finally:
            for job in running.in_flight:
                job.cancel()
            running.stopping.set()
            await task

    run(body)


def test_a_temporary_limit_never_lifts_the_real_one(run):
    async def body(space):
        await add_events(space, 9)
        await space.rows("UPDATE destinations SET max_in_flight = 5, slots_now = 10"
                         " WHERE workspace_id = %s", space.id)  # fmt: skip
        assert len(await claim(space)) == 10  # five for each of the two apps

    run(body)


def test_saving_settings_does_not_look_like_a_recovery(run):
    async def body(space):
        await sign_in(space)
        app = space.apps["Storefront"]
        form = {"name": "Storefront", "timeout_s": 10}

        async def slots_now():
            rows = await space.rows("SELECT slots_now FROM destinations WHERE id = %s", app)
            return rows[0]["slots_now"]

        await post(space, f"/apps/{app}", slots=5, **form)
        assert await slots_now() is None
        await space.rows("UPDATE destinations SET slots_now = 4 WHERE id = %s", app)
        await post(space, f"/apps/{app}", slots=8, **form)
        assert await slots_now() == 4  # still easing in
        await post(space, f"/apps/{app}", slots=3, **form)
        assert await slots_now() is None  # at its limit, so no longer easing in

    run(body)


# Made-up events


async def look_up(host, port):
    return ["93.184.215.14"]


async def with_a_real_app(space, monkeypatch):
    """Riya has gone live: her own Stripe secret, and her own app taking every sender."""
    monkeypatch.setattr(outbound, "look_up", look_up)
    web.app.state.client = space.client
    await sign_in(space)
    await post(space, f"/sources/{space.sources['stripe']['id']}/secret", secret="whsec_live")
    offered = re.findall(r'name="from" value="(\d+)"', await get(space, "/setup"))
    every_source = await space.rows("SELECT id FROM sources WHERE workspace_id = %s", space.id)
    form = {"name": "Shop", "url": "https://shop.example.com/hooks"}
    # More than the page offers, in case somebody writes the request by hand.
    await post(space, "/apps", **form, **{"from": [row["id"] for row in every_source]})
    (app,) = await space.rows(
        "SELECT id FROM destinations WHERE workspace_id = %s AND name = 'Shop'", space.id
    )
    space.apps["Shop"] = app["id"]
    return offered


def test_made_up_events_never_reach_a_real_app(run, monkeypatch):
    async def body(space):
        offered = await with_a_real_app(space, monkeypatch)
        real = {str(source["id"]) for source in space.sources.values()}
        assert set(offered) == real

        reply = await post(space, "/try/send", kind="mixed", count=20)
        assert "20 sent, 20 stored" in reply.text
        assert len(await space.deliveries("Storefront")) == 20
        assert await space.deliveries("Shop") == []

        # Nor when everything is sent again, to every app.
        page = await get(space, "/events")
        once = re.search(r'name="once" value="([^"]+)"', page)[1]
        await post(space, "/recover", once=once, matching="true", up_to=10**12, to="every")
        assert await space.deliveries("Shop") == []
        assert "never to Shop" in await get(space, "/try")

    run(body)


def test_made_up_events_are_not_signed_with_a_real_secret(run, monkeypatch):
    async def body(space):
        await with_a_real_app(space, monkeypatch)
        rows = await space.rows("SELECT secret FROM sources WHERE workspace_id = %s"
                                " AND is_sample", space.id)  # fmt: skip
        assert len(rows) == 3
        assert "whsec_live" not in {space.vault.unlock(row["secret"]) for row in rows}

    run(body)


def test_real_events_still_reach_the_real_app(run, monkeypatch):
    async def body(space):
        await with_a_real_app(space, monkeypatch)
        await space.client.post(space.address("generic"), content=b"{}")
        assert len(await space.deliveries("Shop")) == 1

    run(body)


def test_changing_a_sample_app_does_not_cut_it_off_from_try_it(run, monkeypatch):
    async def body(space):
        web.app.state.client = space.client
        await sign_in(space)
        await post(space, f"/apps/{space.apps['Ledger']}", name="Ledger", timeout_s=5, slots=2)
        await post(space, "/try/send", kind="stripe", count=2)
        assert len(await space.deliveries("Ledger")) == 2
        await space.client.post(space.address("generic"), content=b"{}")
        assert len(await space.deliveries("Ledger")) == 2  # she unticked every real sender

    run(body)


def test_a_sample_app_cannot_be_pointed_at_another_address(run, monkeypatch):
    monkeypatch.setattr(outbound, "look_up", look_up)

    async def body(space):
        await sign_in(space)
        app = space.apps["Ledger"]

        async def address():
            rows = await space.rows("SELECT name, url FROM destinations WHERE id = %s", app)
            return rows[0]["name"], rows[0]["url"]

        _, ours = await address()
        form = {"name": "Mine", "timeout_s": 5, "slots": 2}
        reply = await post(space, f"/apps/{app}", url="https://shop.example.com/hooks", **form)
        assert reply.status_code == 422
        assert "address of a sample app cannot be changed" in reply.text
        assert await address() == ("Ledger", ours)
        reply = await post(space, f"/apps/{app}", **form)  # as the page itself sends it
        assert reply.status_code == 200 and await address() == ("Mine", ours)

    run(body)


def test_an_older_workspace_gets_its_sample_senders_when_needed(run):
    async def body(space):
        web.app.state.client = space.client
        await space.rows("DELETE FROM sources WHERE workspace_id = %s AND is_sample", space.id)
        await sign_in(space)
        replies = await asyncio.gather(
            *(post(space, "/try/send", kind="mixed", count=5) for _ in range(3))
        )
        assert all("5 sent, 5 stored" in reply.text for reply in replies)
        rows = await space.rows("SELECT id FROM sources WHERE workspace_id = %s AND is_sample",
                                space.id)  # fmt: skip
        assert len(rows) == 3 and len(await space.deliveries("Storefront")) == 15

    run(body)


# Saying only what is true


async def settle(space, app, state):
    await space.rows(
        "UPDATE deliveries SET state = %s, finished_at = now(),"
        " first_delivered_at = CASE WHEN %s = 'delivered' THEN now() END WHERE destination_id = %s",
        state,
        state,
        space.apps[app],
    )


def test_the_all_clear_counts_deliveries_and_shows_what_was_not_sent(run):
    async def body(space):
        await sign_in(space)
        await space.rows("INSERT INTO heartbeats VALUES ('worker', now()) ON CONFLICT (name)"
                         " DO UPDATE SET seen_at = now()")  # fmt: skip
        # GitHub goes to one app only, so "every app" would be untrue.
        await space.rows("DELETE FROM routes WHERE destination_id = %s AND source_id = %s",
                         space.apps["Ledger"], space.sources["github"]["id"])  # fmt: skip
        await add_events(space, 2)
        await add_events(space, 1, "github")
        await settle(space, "Storefront", "delivered")
        await settle(space, "Ledger", "delivered")
        shown = await get(space, "/")
        assert "Everything got through." in shown
        assert "3 events came in, and all 5 deliveries to your apps were accepted." in shown
        assert "not sent to every app" not in shown

        # Ledger is left without two. Storefront still has all three.
        await settle(space, "Ledger", "gave_up")
        await post(space, "/leave", matching="true", status="gave_up", up_to=10**12)
        shown = await get(space, "/")
        assert "Everything got through." not in shown
        assert "Everything we sent has arrived." in shown
        assert "2 events were not sent to every app." in shown
        listed = await get(space, "/events?status=not_sent")
        assert "Not sent 2" in listed and "2 of 2" not in listed

    run(body)


def test_nothing_sent_is_not_called_an_arrival(run):
    async def body(space):
        await sign_in(space)
        await space.rows("INSERT INTO heartbeats VALUES ('worker', now()) ON CONFLICT (name)"
                         " DO UPDATE SET seen_at = now()")  # fmt: skip
        await space.rows("DELETE FROM routes WHERE destination_id = ANY(%s)",
                         list(space.apps.values()))  # fmt: skip
        await add_events(space, 1)
        shown = await get(space, "/")
        assert "Nothing has been sent on." in shown and "got through" not in shown
        assert "1 event was not sent to every app." in shown

    run(body)


def test_a_customers_page_admits_what_was_not_sent(run):
    async def body(space):
        await sign_in(space)
        await add_events(space, 1, "stripe")
        await settle(space, "Storefront", "delivered")
        await settle(space, "Ledger", "cancelled")
        await space.rows(
            "UPDATE deliveries SET first_delivered_at = now() WHERE state = 'delivered'"
        )
        (event,) = await space.rows(
            "SELECT customer_email FROM events WHERE workspace_id = %s", space.id
        )
        shown = await get(space, f"/customers/{event['customer_email']}")
        assert "1 event was not sent to every app." in shown
        assert "Everything" not in shown

    run(body)
