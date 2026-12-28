"""Sending again: exactly what was asked for, once, and nothing to apps that already have it."""

import asyncio
import uuid

from test_delivery import add_events, claim
from test_outage import BROKEN, OK, answer, take_down

from holdover import apps, delivery, recovery
from holdover.delivery import Outcome, Reply

NO = Reply(Outcome.REFUSED, 422, body=b'{"error":"missing field"}')


async def refuse_all(space, events):
    """Storefront turns every event away until we give up. Ledger accepts them all."""
    await add_events(space, events)
    for _ in range(events * 3 + 3):
        await space.rows("UPDATE deliveries SET next_attempt_at = now() WHERE state = 'pending'")
        if not (jobs := await claim(space)):
            break
        await answer(space, jobs, NO)
    assert {row["state"] for row in await space.deliveries("Storefront")} == {"gave_up"}


async def event_ids(space):
    rows = await space.rows("SELECT id FROM events WHERE workspace_id = %s ORDER BY id", space.id)
    return [row["id"] for row in rows]


async def again(space, ids, once=None, **options):
    async with space.pool.connection() as conn:
        return await recovery.send_again(conn, space.id, once or uuid.uuid4(), ids, **options)


async def progress(space, number):
    async with space.pool.connection() as conn:
        return await recovery.progress(conn, space.id, number)


async def states(space, app):
    return [row["state"] for row in await space.deliveries(app)]


def test_only_the_app_that_lacks_an_event_gets_it(run):
    async def body(space):
        await refuse_all(space, 4)
        number = await again(space, await event_ids(space))
        jobs = await claim(space)
        assert {job.destination_id for job in jobs} == {space.apps["Storefront"]}
        assert {job.tries for job in jobs} == {1}  # a fresh budget
        await answer(space, jobs, OK)
        found = await progress(space, number)
        assert (found["started"], found["arrived"], found["to_go"]) == (4, 4, 0)
        triggers = await space.rows(
            "SELECT trigger FROM attempts WHERE id = ANY(%s)", [job.attempt_id for job in jobs]
        )
        assert {row["trigger"] for row in triggers} == {"manual"}

    run(body)


def test_pressing_twice_sends_once(run):
    async def body(space):
        await refuse_all(space, 3)
        ids, once = await event_ids(space), uuid.uuid4()
        numbers = await asyncio.gather(
            *(again(space, ids, once, to_every_app=True) for _ in range(5))
        )
        assert len(set(numbers)) == 1
        jobs = await claim(space)
        assert len(jobs) == 6
        await answer(space, jobs, OK)
        assert await again(space, ids, once, to_every_app=True) == numbers[0]  # and later, too
        assert await claim(space) == []

    run(body)


def test_every_app_means_a_second_copy_but_keeps_the_first_arrival(run):
    async def body(space):
        await add_events(space, 1)
        await answer(space, await claim(space), OK)
        first = (await space.deliveries("Ledger"))[0]["first_delivered_at"]
        await again(space, await event_ids(space), to_every_app=True)
        await answer(space, await claim(space), BROKEN, ledger=OK)
        assert (await space.deliveries("Ledger"))[0]["first_delivered_at"] == first
        # Storefront failed this time, but it did have the event already.
        assert (await space.deliveries("Storefront"))[0]["first_delivered_at"] is not None

    run(body)


def test_events_on_their_way_are_moved_up_not_restarted(run):
    async def body(space):
        await add_events(space, 1)
        await answer(space, await claim(space), BROKEN)
        assert await claim(space) == []
        number = await again(space, await event_ids(space))
        found = await progress(space, number)
        assert (found["started"], found["already_waiting"]) == (0, 1)
        assert [job.tries for job in await claim(space)] == [2]

    run(body)


def test_nothing_is_sent_to_an_app_that_is_down(run):
    async def body(space):
        await take_down(space, 6)
        await again(space, await event_ids(space))
        assert await claim(space) == []

    run(body)


def test_an_app_added_later_can_be_given_old_events(run):
    async def body(space):
        await add_events(space, 3)
        await answer(space, await claim(space), OK)
        sources = [row["id"] for row in space.sources.values()]
        async with space.pool.connection() as conn:
            warehouse = await apps.add(
                conn, space.id, "Warehouse", "https://w.example.com", sources
            )
        space.apps["Warehouse"] = warehouse
        assert await space.deliveries("Warehouse") == []
        await again(space, await event_ids(space))
        assert {job.destination_id for job in await claim(space)} == {warehouse}

    run(body)


def test_stopping_puts_back_what_has_not_gone(run):
    async def body(space):
        await refuse_all(space, 9)
        number = await again(space, await event_ids(space), app_id=space.apps["Storefront"])
        jobs = await claim(space)  # 5 slots, so 4 have not left
        async with space.pool.connection() as conn:
            await recovery.stop(conn, space.id, number)
        await answer(space, jobs, OK)
        assert await claim(space) == []
        assert sorted(await states(space, "Storefront")) == ["delivered"] * 5 + ["gave_up"] * 4

    run(body)


def test_another_workspace_cannot_be_touched(run):
    async def body(space):
        await refuse_all(space, 2)
        other = await type(space).create(space.pool, space.client)
        ids = await event_ids(space)
        number = await again(other, ids, to_every_app=True)
        assert (await progress(other, number))["started"] == 0
        assert await progress(space, number) is None
        async with space.pool.connection() as conn:
            await apps.remove(conn, other.id, space.apps["Storefront"])
            await apps.pause(conn, other.id, space.apps["Storefront"])
        assert await states(space, "Storefront") == ["gave_up"] * 2

    run(body)


def test_a_paused_app_gets_nothing_and_loses_nothing(run):
    async def body(space):
        storefront = space.apps["Storefront"]
        async with space.pool.connection() as conn:
            await apps.pause(conn, space.id, storefront)
        await add_events(space, 3)
        assert {job.destination_id for job in await claim(space)} == {space.apps["Ledger"]}
        assert await states(space, "Storefront") == ["pending"] * 3
        async with space.pool.connection() as conn:
            await apps.resume(conn, space.id, storefront)
        assert len(await claim(space)) == 3

    run(body)


def test_removing_an_app_cancels_what_waits_and_keeps_history(run):
    async def body(space):
        await add_events(space, 7)
        jobs = [j for j in await claim(space) if j.destination_id == space.apps["Storefront"]]
        async with space.pool.connection() as conn:
            await apps.remove(conn, space.id, space.apps["Storefront"])
        # Requests already in the air: good news counts, bad news does not bring it back.
        await delivery.record(space.pool, jobs[0], OK)
        await delivery.record(space.pool, jobs[1], BROKEN)
        assert sorted(await states(space, "Storefront")) == ["cancelled"] * 6 + ["delivered"]
        await delivery.release_expired(space.pool)
        await add_events(space, 1)
        assert len(await space.deliveries("Storefront")) == 7
        storefront = {row["id"] for row in await space.deliveries("Storefront")}
        assert not storefront & {job.delivery_id for job in await claim(space)}

    run(body)


def test_there_is_a_limit_on_apps_even_when_asked_all_at_once(run):
    async def body(space):
        async def add():
            async with space.pool.connection() as conn:
                return await apps.add(conn, space.id, "One more", "https://a.example.com", [])

        made = await asyncio.gather(*(add() for _ in range(15)))
        assert sum(app is not None for app in made) == apps.MOST_APPS - 2

    run(body)
