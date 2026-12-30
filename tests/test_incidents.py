"""Outages as they are remembered: what was caught, who was affected, what the pages say."""

import csv
import io
import re
import uuid

from test_delivery import add_events, claim
from test_outage import BROKEN, OK, answer, app_row, check_due, take_down
from test_screens import get, post, sign_in, stripe_event

from holdover import apps, delivery, incidents, timeline
from holdover.delivery import Outcome, Reply
from holdover.impact import Level

NO = Reply(Outcome.REFUSED, 422, body=b'{"error":\n "<b>missing</b> field"}')


async def all_incidents(space):
    return await space.rows(
        "SELECT i.* FROM incidents i JOIN destinations d ON d.id = i.destination_id"
        " WHERE d.workspace_id = %s ORDER BY i.id", space.id,
    )  # fmt: skip


async def look(space, number=0):
    row = (await all_incidents(space))[number]
    async with space.pool.connection() as conn:
        return await incidents.one(conn, space.id, row["id"])


async def worker_is_alive(space):
    await space.rows(
        "INSERT INTO heartbeats VALUES ('worker', now())"
        " ON CONFLICT (name) DO UPDATE SET seen_at = now()"
    )


async def bring_back(space, reply=OK):
    await check_due(space)
    await answer(space, await claim(space), OK)
    await drain(space, reply)


async def drain(space, reply):
    for _ in range(100):
        await space.rows("UPDATE deliveries SET next_attempt_at = now() WHERE state = 'pending'")
        if not (jobs := await claim(space)):
            return
        await answer(space, jobs, reply)
    raise AssertionError("never finished")


async def pay(space, email, n=1):
    return [await stripe_event(space, receipt_email=email, amount=4200, currency="usd",
                               metadata={"order_number": "1042"}) for _ in range(n)]  # fmt: skip


def test_one_incident_per_outage_catches_every_event(run):
    async def body(space):
        await add_events(space, 2)
        await answer(space, await claim(space), OK)  # before it: not part of it
        await take_down(space, 6)
        await add_events(space, 3)
        incident = await look(space)
        assert (incident["held"], incident["going"], incident["back_at"]) == (9, 9, None)
        assert incident["why"] == "It was answering 500."
        await bring_back(space)
        await add_events(space, 1)
        await answer(space, await claim(space), OK)  # after it: not part of it either
        incident = await look(space)
        assert (incident["held"], incident["arrived"], incident["going"]) == (9, 9, 0)
        assert incident["back_at"] and len(await all_incidents(space)) == 1
        assert [at for at, _ in incident["story"]] == sorted(at for at, _ in incident["story"])

    run(body)


def test_an_event_being_stored_as_the_app_goes_down_is_still_caught(run):
    async def body(space):
        await take_down(space, 5)
        await space.rows("UPDATE deliveries SET incident_id = NULL WHERE id = ("
                         " SELECT max(id) FROM deliveries WHERE destination_id = %s)",
                         space.apps["Storefront"])  # fmt: skip
        assert (await look(space))["held"] == 4
        await bring_back(space)
        assert (await look(space))["held"] == 5

    run(body)


def test_failing_again_soon_is_the_same_incident(run):
    async def body(space):
        await take_down(space, 5)
        await bring_back(space)
        await take_down(space, 5)
        found = await all_incidents(space)
        assert [row["reopened"] for row in found] == [1] and found[0]["back_at"] is None
        await bring_back(space)
        await space.rows("UPDATE incidents SET back_at = back_at - interval '6 minutes'")
        await take_down(space, 5)
        assert len(await all_incidents(space)) == 2

    run(body)


def test_who_was_affected_and_how_that_changes(run):
    async def body(space):
        await sign_in(space)
        await pay(space, "maya@example.com", 3)
        await pay(space, "=cmd()@example.com")
        await take_down(space, 5)
        await space.rows("UPDATE events SET received_at = now() - interval '20 minutes'"
                         " WHERE customer_email = 'maya@example.com'")  # fmt: skip
        incident = await look(space)
        assert incident["levels"] == {Level.HIGH: 1, Level.MEDIUM: 1, Level.LOW: 0}
        assert incident["affected"][0].customer == "maya@example.com"
        assert incident["nameless"] == 5

        reply = await space.client.get(f"/incidents/{incident['id']}.csv")
        rows = list(csv.DictReader(io.StringIO(reply.text.removeprefix("\ufeff"))))
        assert [row["level"] for row in rows] == ["High"] * 3 + ["Medium"]
        assert rows[-1]["email"] == "'=cmd()@example.com"  # never run as a formula

        await bring_back(space)
        incident = await look(space)
        assert incident["levels"][Level.LOW] == 2
        assert [incidents.was(person) for person in incident["affected"]] == [
            Level.HIGH, Level.MEDIUM,
        ]  # fmt: skip
        page = await get(space, f"/incidents/{incident['id']}")
        assert "Was High." in page and "There is nothing to do." in page

    run(body)


def test_sending_what_one_incident_left_behind(run):
    async def body(space):
        await sign_in(space)
        await pay(space, "tom@example.com", 3)
        await take_down(space, 4)
        await bring_back(space, NO)
        incident = await look(space)
        assert (incident["gave_up"], incident["arrived"]) == (6, 1)
        page = await get(space, f"/incidents/{incident['id']}")
        assert (
            "6 events need you." in page and "&lt;b&gt;missing" in page and "<b>missing" not in page
        )
        once = re.search(r'name="once" value="([^"]+)"', page)[1]
        reply = await post(space, "/recover", incident=incident["id"], once=once)
        assert "Sending again: 0 of 6 arrived" in reply.text
        jobs = await claim(space)
        assert {job.destination_id for job in jobs} == {space.apps["Storefront"]}
        await answer(space, jobs, OK)
        await drain(space, OK)
        assert (await look(space))["arrived"] == 7
        await worker_is_alive(space)
        assert "All 7 events it missed have" in await get(space, "/")

    run(body)


def test_removing_an_app_that_is_down_closes_its_incident(run):
    async def body(space):
        await sign_in(space)
        await take_down(space, 5)
        async with space.pool.connection() as conn:
            await apps.remove(conn, space.id, space.apps["Storefront"])
        incident = await look(space)
        assert incident["back_at"] and incident["cancelled"] == incident["held"] == 5
        assert "You have since removed Storefront" in await get(
            space, f"/incidents/{incident['id']}"
        )

    run(body)


def test_pages_during_and_after(run):
    async def body(space):
        await sign_in(space)
        await worker_is_alive(space)
        assert "None so far" in await get(space, "/incidents")
        await get(space, "/incidents/999999", 404)
        await get(space, "/incidents/999999.csv", 404)
        await pay(space, "ana@example.com")
        await take_down(space, 5)
        number = (await all_incidents(space))[0]["id"]
        home = await get(space, "/")
        assert "Storefront is down." in home and f'href="/incidents/{number}"' in home
        assert "Happening now" in await get(space, "/incidents")
        assert "hx-get" in await get(space, f"/incidents/{number}/now")  # keeps itself up to date
        reply = await space.client.post(f"/apps/{space.apps['Storefront']}/check",
                                        data={"from_incident": number})  # fmt: skip
        assert reply.headers["location"] == f"/incidents/{number}"
        await bring_back(space)
        assert "hx-get" not in await get(space, f"/incidents/{number}/now")
        assert "All 6 events it missed have" in await get(space, "/")

        # Somebody else's workspace shows none of it, and cannot send from it.
        await space.client.post("/start", follow_redirects=True)
        await get(space, f"/incidents/{number}", 404)
        assert "None so far" in await get(space, "/incidents")
        await space.rows("UPDATE deliveries SET state = 'gave_up' WHERE incident_id = %s", number)
        await post(space, "/recover", incident=number, once=str(uuid.uuid4()))
        rows = await space.rows("SELECT state FROM deliveries WHERE incident_id = %s", number)
        assert {row["state"] for row in rows} == {"gave_up"}

    run(body)


def test_the_line(run):
    async def body(space):
        async with space.pool.connection() as conn:
            now = (await app_row(space))["created_at"]
            assert await timeline.draw(conn, space.id, now) is None  # nothing to draw
        await take_down(space, 6)
        incident = await look(space)
        async with space.pool.connection() as conn:
            lanes = await timeline.draw(conn, space.id, incident["now"], incident["began_at"])
        storefront, ledger = lanes["rows"]
        assert (storefront["words"], ledger["words"]) == ("6 held here", "6 arrived")
        assert len(storefront["gaps"]) == 1 and ledger["gaps"] == []

    run(body)


def test_a_broken_app_is_still_down_when_its_attempts_are_recorded_late(run):
    async def body(space):
        await add_events(space, 8)
        jobs = await claim(space)
        late = [job for job in jobs if job.destination_id == space.apps["Storefront"]]
        for _ in range(3):
            for job in late:
                await delivery.record(space.pool, job, BROKEN)
        assert len(await all_incidents(space)) == 1

    run(body)
