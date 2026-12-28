import asyncio

import httpx
import pytest
import stripe

from holdover import delivery, samples, senders
from holdover.delivery import Outcome, Reply
from holdover.vault import Vault

VAULT = Vault("test-secret")


async def add_events(space, count, kind="generic"):
    for _ in range(count):
        if kind == "generic":
            await space.client.post(space.address(kind), content=b'{"type":"test"}')
        else:
            sample = samples.build(kind)[0]
            signature = senders.sign(kind, space.secret(kind), sample.body)
            await space.client.post(
                space.address(kind), content=sample.body, headers=sample.headers | signature
            )


async def claim(space, limit=100):
    """Claim everything due, keeping only this workspace's jobs."""
    jobs = await delivery.claim(space.pool, limit)
    mine = {row["id"] for app in space.apps for row in await space.deliveries(app)}
    return [job for job in jobs if job.delivery_id in mine]


def test_a_slow_app_cannot_use_another_apps_slots(run):
    async def body(space):
        await add_events(space, 12)
        first = await claim(space)
        assert len(first) == 10  # 5 slots each
        ledger = {row["id"] for row in await space.deliveries("Ledger")}
        for job in first:  # Ledger answers. Storefront is still thinking.
            if job.delivery_id in ledger:
                await delivery.record(space.pool, job, Reply(Outcome.ACCEPTED, 200))
        second = await claim(space)
        assert len(second) == 5
        assert all(job.delivery_id in ledger for job in second)

    run(body)


def test_two_workers_never_claim_the_same_delivery(run):
    async def body(space):
        await add_events(space, 5)
        claims = await asyncio.gather(*(claim(space) for _ in range(6)))
        ids = [job.delivery_id for jobs in claims for job in jobs]
        assert len(ids) == len(set(ids)) == 10

    run(body)


def test_failure_waits_then_retries(run):
    async def body(space):
        await add_events(space, 1)
        for job in await claim(space):
            await delivery.record(space.pool, job, Reply(Outcome.FAILED, 500))
        assert await claim(space) == []
        row = (await space.deliveries("Storefront"))[0]
        assert (row["state"], row["tries"]) == ("pending", 1)
        wait = await space.rows(
            "SELECT extract(epoch FROM next_attempt_at - now())::float AS s"
            " FROM deliveries WHERE id = %s",
            row["id"],
        )
        assert 5 < wait[0]["s"] <= 11

    run(body)


def test_crash_mid_request_puts_the_event_back(run):
    async def body(space):
        await add_events(space, 1)
        lost = await claim(space)
        assert len(lost) == 2  # and then the worker dies
        await space.rows(
            "UPDATE deliveries SET lease_until = now() - interval '1 second'"
            " WHERE state = 'sending'"
        )
        await delivery.release_expired(space.pool)
        again = await claim(space)
        assert {job.delivery_id for job in again} == {job.delivery_id for job in lost}
        outcomes = await space.rows(
            "SELECT outcome FROM attempts WHERE delivery_id = %s ORDER BY id", lost[0].delivery_id
        )
        assert [row["outcome"] for row in outcomes] == [Outcome.INTERRUPTED, None]

        # The first worker was only slow. Its bad news is ignored, its good news is kept.
        await delivery.record(space.pool, lost[0], Reply(Outcome.FAILED, 500))
        state = "SELECT state FROM deliveries WHERE id = %s"
        assert (await space.rows(state, lost[0].delivery_id))[0]["state"] == "sending"
        await delivery.record(space.pool, lost[0], Reply(Outcome.ACCEPTED, 200))
        assert (await space.rows(state, lost[0].delivery_id))[0]["state"] == "delivered"
        late = next(job for job in again if job.delivery_id == lost[0].delivery_id)
        await delivery.record(space.pool, late, Reply(Outcome.FAILED, 500))
        assert (await space.rows(state, lost[0].delivery_id))[0]["state"] == "delivered"

    run(body)


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (200, "accepted"),
        (204, "accepted"),
        (301, "redirected"),
        (400, "refused"),
        (404, "failed"),
        (401, "failed"),
        (422, "refused"),
        (408, "failed"),
        (429, "failed"),
        (500, "failed"),
        (503, "failed"),
    ],
)
def test_classify(status, outcome):
    assert delivery.classify(status) == outcome


def test_schedule_gives_up_at_the_right_time():
    waits = [delivery.next_wait(Outcome.FAILED, tries) for tries in range(1, 16)]
    assert all(waits[:14]) and waits[14] is None
    assert 14 * 3600 < sum(waits[:14]) < 18 * 3600
    assert delivery.next_wait(Outcome.REFUSED, 2) and delivery.next_wait(Outcome.REFUSED, 3) is None


def make_job(**changes):
    values = {
        "delivery_id": 1,
        "destination_id": 1,
        "is_check": False,
        "attempts_made": 1,
        "attempt_id": 1,
        "lease_token": "x",
        "tries": 1,
        "event_id": 7,
        "url": "http://app.test/hook",
        "timeout_s": 1,
        "source_kind": "generic",
        "sealed_secret": None,
        "headers": [["Content-Type", "application/json"]],
        "body": b"{}",
    }
    return delivery.Job(**(values | changes))


def exchange(job, handler):
    async def go():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=None
        ) as client:
            return await delivery.send(client, VAULT, job)

    return asyncio.run(go())


async def nothing():
    """An empty reply that is streamed, as it would be from a real server."""
    yield b""


def test_event_held_for_an_hour_passes_stripes_own_check():
    import time

    content = b'{"id":"evt_1"}'
    stale = senders.sign("stripe", "whsec_a", content, now=time.time() - 3600)
    seen = {}

    def app(request):
        stripe.WebhookSignature.verify_header(
            request.content.decode(), request.headers["stripe-signature"], "whsec_a", tolerance=300
        )
        seen.update(request.headers)
        return httpx.Response(200, content=nothing())

    job = make_job(
        source_kind="stripe",
        sealed_secret=VAULT.lock("whsec_a"),
        body=content,
        headers=[
            ["Stripe-Signature", stale["stripe-signature"]],
            ["Host", "holdover.test"],
            ["Content-Length", "999"],
            ["X-Forwarded-For", "10.0.0.1"],
            ["X-Custom", "kept"],
        ],
    )
    assert exchange(job, app).outcome is Outcome.ACCEPTED
    assert seen["host"] == "app.test" and seen["content-length"] == str(len(content))
    assert seen["x-custom"] == "kept" and "x-forwarded-for" not in seen
    assert seen["holdover-event-id"] == "7"


def test_timeout_covers_an_app_that_trickles():
    async def trickle():
        while True:
            yield b"."
            await asyncio.sleep(0.2)

    reply = exchange(make_job(), lambda request: httpx.Response(200, content=trickle()))
    assert reply.outcome is Outcome.TIMED_OUT


def test_huge_replies_are_cut_short():
    async def endless():
        while True:
            yield b"x" * 5000

    reply = exchange(make_job(), lambda request: httpx.Response(500, content=endless()))
    assert (reply.outcome, len(reply.body)) == (Outcome.FAILED, delivery.RESPONSE_LIMIT)


def test_redirects_are_reported_not_followed():
    calls = []

    def app(request):
        calls.append(request.url)
        headers = {"location": "http://elsewhere.test"}
        return httpx.Response(302, headers=headers, content=nothing())

    assert exchange(make_job(), app).outcome is Outcome.REDIRECTED
    assert len(calls) == 1


def test_an_unreadable_secret_only_hurts_its_own_source(run):
    async def body(space):
        await add_events(space, 1, "stripe")
        await add_events(space, 1)
        await space.rows(
            "UPDATE sources SET secret = %s WHERE id = %s",
            Vault("another-secret").lock("whsec_a"),
            space.sources["stripe"]["id"],
        )
        jobs = await claim(space)
        assert len(jobs) == 4
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=nothing()))
        async with httpx.AsyncClient(transport=transport) as client:
            for job in jobs:
                reply = await delivery.send(client, space.vault, job)
                expected = Outcome.NOT_SENT if job.source_kind == "stripe" else Outcome.ACCEPTED
                assert reply.outcome is expected

    run(body)
