"""An app goes down and comes back, step by step, against the real database."""

import asyncio
from datetime import timedelta

import pytest
from test_delivery import add_events, claim

from holdover import delivery
from holdover.delivery import Outcome, Reply

OK = Reply(Outcome.ACCEPTED, 200)
BROKEN = Reply(Outcome.FAILED, 500)


async def answer(space, jobs, reply, ledger=OK):
    """Storefront gives `reply` to every job; Ledger always gives its own."""
    for job in jobs:
        storefront = job.destination_id == space.apps["Storefront"]
        await delivery.record(space.pool, job, reply if storefront else ledger)


async def app_row(space, name="Storefront"):
    return (await space.rows("SELECT * FROM destinations WHERE id = %s", space.apps[name]))[0]


async def check_due(space):
    await space.rows(
        "UPDATE destinations SET next_check_at = now() WHERE id = %s", space.apps["Storefront"]
    )


async def take_down(space, events):
    await add_events(space, events)
    for _ in range(events):  # bounded, so that a mistake fails instead of running forever
        if not (jobs := await claim(space)):
            break
        await answer(space, jobs, BROKEN)
    assert (await app_row(space))["down_since"] is not None
    assert await claim(space) == []


def test_outage_holds_checks_and_releases(run):
    async def body(space):
        await take_down(space, 30)
        rows = await space.deliveries("Storefront")
        assert {row["state"] for row in rows} == {"pending"}
        assert sum(row["attempts_made"] for row in rows) <= 10  # not 30: we stopped sending
        assert {row["state"] for row in await space.deliveries("Ledger")} == {"delivered"}

        # Checking must not use up any event's tries, or a long outage would end in giving up.
        tries_before = {row["id"]: row["tries"] for row in rows}
        checked = []
        for _ in range(35):
            await check_due(space)
            jobs = await claim(space)
            assert [job.is_check for job in jobs] == [True]
            assert await claim(space) == []  # one at a time
            checked.append(jobs[0].event_id)
            await answer(space, jobs, BROKEN)
        assert len(set(checked[:30])) >= 20  # a different event each time
        rows = await space.deliveries("Storefront")
        assert {row["state"] for row in rows} == {"pending"}
        assert {row["id"]: row["tries"] for row in rows} == tries_before

        # It is back: one at first, then more, oldest first.
        await check_due(space)
        await answer(space, await claim(space), OK)
        sizes, order = [], []
        while jobs := await claim(space):
            sizes.append(len(jobs))
            order += [job.event_id for job in jobs]
            await answer(space, jobs, OK)
        assert sizes[:3] == [1, 2, 4] and max(sizes) == 5
        assert order == sorted(order) and len(order) == 29
        assert {row["state"] for row in await space.deliveries("Storefront")} == {"delivered"}
        assert (await app_row(space))["slots_now"] is None

    run(body)


def test_events_arriving_during_an_outage_are_held_untried(run):
    async def body(space):
        await take_down(space, 6)
        await add_events(space, 3)
        await answer(space, await claim(space), BROKEN)
        assert [row["attempts_made"] for row in (await space.deliveries("Storefront"))[-3:]] == [
            0, 0, 0,
        ]  # fmt: skip

    run(body)


def test_a_bad_event_does_not_keep_an_app_down(run):
    async def body(space):
        await take_down(space, 6)
        bad = (await space.deliveries("Storefront"))[0]["id"]
        for _ in range(8):
            if (await app_row(space))["down_since"] is None:
                break
            await check_due(space)
            jobs = await claim(space)
            await answer(space, jobs, BROKEN if jobs[0].delivery_id == bad else OK)
        assert (await app_row(space))["down_since"] is None

    run(body)


def test_a_check_that_is_refused_means_the_app_is_up(run):
    async def body(space):
        await take_down(space, 6)
        await check_due(space)
        jobs = await claim(space)
        await answer(space, jobs, Reply(Outcome.REFUSED, 422))
        assert (await app_row(space))["down_since"] is None
        rows = {row["id"]: row for row in await space.deliveries("Storefront")}
        refused = rows[jobs[0].delivery_id]
        assert refused["state"] == "pending" and refused["tries"] == jobs[0].tries + 1
        assert refused["next_attempt_at"] > max(
            row["next_attempt_at"] for key, row in rows.items() if key != refused["id"]
        )

    run(body)


def test_our_own_mistake_is_not_held_against_the_app(run):
    async def body(space):
        await add_events(space, 10)
        for _ in range(3):
            await answer(space, await claim(space), Reply(Outcome.NOT_SENT))
        assert (await app_row(space))["down_since"] is None
        assert (await app_row(space))["failures"] == 0

    run(body)


def test_asked_to_wait_pauses_only_that_app(run):
    async def body(space):
        await add_events(space, 12)
        wait = Reply(Outcome.ASKED_TO_WAIT, 429, wait=timedelta(minutes=5))
        await answer(space, await claim(space), wait)
        jobs = await claim(space)
        assert jobs and {job.destination_id for job in jobs} == {space.apps["Ledger"]}

    run(body)


def test_simultaneous_failures_are_all_counted(run):
    async def body(space):
        await add_events(space, 5)
        jobs = await claim(space)
        await asyncio.gather(*(answer(space, [job], BROKEN) for job in jobs))
        assert (await app_row(space))["down_since"] is not None

    run(body)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("120", 120), ("0", 0), ("99999999999999", 3600), ("-5", None), ("soon", None), (None, None),
     ("Wed, 21 Oct 2015 07:28:00 GMT", 0), ("", None), ("²", None)],
)  # fmt: skip
def test_retry_after(value, seconds):
    wait = delivery.retry_after(value)
    assert (wait.total_seconds() if wait is not None else None) == seconds
    outcome = delivery.classify(503, wait)
    assert outcome is (Outcome.FAILED if seconds is None else Outcome.ASKED_TO_WAIT)
