import asyncio
import time

from test_alerts import World
from test_screens import get, post, sign_in

from holdover import gaps, limits, receiving, senders, web


def test_a_limiter_allows_a_burst_then_a_steady_rate():
    limiter = limits.Limiter(burst=3, per_second=2)
    assert [limiter.allow("a", now=0) for _ in range(4)] == [True, True, True, False]
    assert limiter.allow("b", now=0)  # others are not affected
    assert [limiter.allow("a", now=0.5) for _ in range(2)] == [True, False]
    assert limiter.allow("a", now=100) and limiter.allow("a", cost=2, now=100)
    assert not limiter.allow("a", now=100)


def test_a_limiter_forgets_whoever_was_quiet_longest():
    limiter = limits.Limiter(burst=1, per_second=0, most_keys=2)
    for key in "abc":
        limiter.allow(key, now=0)
    assert not limiter.allow("c", now=0) and limiter.allow("a", now=0)


async def tallied(space, reason):
    await web.app.state.tally.finish()
    rows = await space.rows(
        "SELECT t.times FROM turned_back t JOIN sources s ON s.id = t.source_id"
        " WHERE s.workspace_id = %s AND t.reason = %s", space.id, reason)  # fmt: skip
    return [row["times"] for row in rows]


def test_what_is_too_big_or_too_fast_is_refused_counted_and_shown(run, monkeypatch):
    monkeypatch.setattr(web, "MOST_BODY_BYTES", 1000)

    async def body(space):
        await sign_in(space)
        web.app.state.limits.events = limits.Limiter(burst=2, per_second=0)

        async def send(content=b"{}"):
            return await space.client.post(space.address("generic"), content=content)

        assert (await send(b"x" * 1001)).status_code == 413
        assert [(await send()).status_code for _ in range(4)] == [200, 200, 429, 429]
        assert (await send()).headers["retry-after"] == "60"
        assert await tallied(space, "too_big") == [1]
        assert await tallied(space, "too_fast") == [3]
        assert web.app.state.limits.bytes_in_hand == 0
        shown = await get(space, "/setup")
        assert "3 requests were not stored" in shown and "too many at once" in shown
        assert await space.count_events() == 2

    run(body)


def test_too_much_at_the_same_moment_is_put_off(run, monkeypatch):
    monkeypatch.setattr(web, "MOST_BYTES_IN_HAND", 10)

    async def body(space):
        answer = await space.client.post(space.address("generic"), content=b"x" * 11)
        assert answer.status_code == 503 and answer.headers["retry-after"] == "30"
        assert web.app.state.limits.bytes_in_hand == 0

    run(body)


def test_the_brief_fits_well_inside_the_limits():
    fresh = limits.Limits()
    assert all(fresh.events.allow("a", now=0) for _ in range(1000))


def test_new_workspaces_are_limited_per_visitor(run):
    async def body(space):
        web.app.state.limits.new_workspaces = limits.Limiter(burst=1, per_second=0)

        async def start(address):
            reply = await space.client.post("/start", headers={"cf-connecting-ip": address})
            return reply.status_code

        assert [await start("1.1.1.1"), await start("1.1.1.1"), await start("2.2.2.2")] == [
            303, 429, 303,
        ]  # fmt: skip

    run(body)


# Kept aside


def test_the_right_secret_lets_in_only_what_it_signed(run):
    async def body(space):
        await sign_in(space)

        async def send(content, secret, now=None):
            headers = senders.sign("stripe", secret, content, now)
            await space.client.post(space.address("stripe"), content=content, headers=headers)

        hour_ago = time.time() - 3600
        await send(b'{"id":"evt_1","type":"a"}', "whsec_new", hour_ago)
        # The secret is fixed an hour later. Stripe's five minutes count from when it reached us.
        await space.rows("UPDATE refused_requests SET received_at = received_at - interval '1h'")
        await send(b'{"id":"evt_2","type":"a"}', "whsec_forged")
        await send(b'{"id":"evt_3","type":"a"}', "whsec_new", hour_ago)  # an old request replayed
        reply = await post(
            space, f"/sources/{space.sources['stripe']['id']}/secret", secret="whsec_new"
        )
        assert "1 refused event matches it" in reply.text
        assert "2 refused requests do not match this secret either" in reply.text
        stored = await space.rows(
            "SELECT sender_id, received_at < now() - interval '50 min' AS kept_its_time"
            " FROM events WHERE workspace_id = %s", space.id)  # fmt: skip
        assert stored == [{"sender_id": "evt_1", "kept_its_time": True}]
        assert len(await space.deliveries("Storefront")) == 1

        await post(space, f"/sources/{space.sources['stripe']['id']}/discard")
        assert "do not match" not in await get(space, "/setup")

    run(body)


def test_only_so_much_is_kept_aside(run, monkeypatch):
    monkeypatch.setattr(receiving, "MOST_KEPT_ASIDE", 2)

    async def body(space):
        await sign_in(space)
        for _ in range(4):
            await space.client.post(space.address("github"), content=b"{}")
        shown = await get(space, "/setup")
        assert "4 requests were refused" in shown and "We kept the first 2 aside" in shown

    run(body)


def test_another_workspace_cannot_touch_what_is_kept_aside(run):
    async def body(space):
        await space.client.post(space.address("github"), content=b"{}")
        source = space.sources["github"]["id"]
        other = await type(space).create(space.pool, space.client)
        await sign_in(other)
        await post(other, f"/sources/{source}/discard")
        await post(other, f"/sources/{source}/secret", secret="mine now")
        kept = await space.rows("SELECT id FROM refused_requests WHERE source_id = %s", source)
        assert len(kept) == 1

    run(body)


# Being off ourselves


def test_a_time_when_we_were_off_is_admitted(run):
    async def body(space):
        await sign_in(space)
        await gaps.beat(space.pool)
        await gaps.beat(space.pool)
        assert "Holdover itself was off" not in await get(space, "/")
        await space.rows("UPDATE workspaces SET created_at = now() - interval '1 day'")
        await space.rows("UPDATE heartbeats SET seen_at = now() - interval '10 min'"
                         " WHERE name = 'web'")  # fmt: skip
        await gaps.beat(space.pool)
        await gaps.beat(space.pool)
        assert (await get(space, "/")).count("Holdover itself was off") == 1
        newer = await type(space).create(space.pool, space.client)
        await sign_in(newer)
        assert "Holdover itself was off" not in await get(newer, "/")
        await space.rows("DELETE FROM gaps")

    run(body)


# Access


def test_a_new_link_shuts_out_the_old_one(run):
    async def body(space):
        await sign_in(space)
        reply = await post(space, "/access/new-link")
        assert "new private link" in reply.text and space.token not in reply.text
        assert "Setup" in await get(space, "/setup")  # this browser stays signed in
        space.client.cookies.clear()
        old = await space.client.get(f"/w/{space.token}", follow_redirects=True)
        assert old.status_code == 404 and "does not open a workspace" in old.text

    run(body)


def test_signing_out(run):
    async def body(space):
        await sign_in(space)
        await post(space, "/access/sign-out")
        assert not space.client.cookies
        assert "Open a workspace" in await get(space, "/")

    run(body)


def test_every_page_has_safe_headers(run):
    async def body(space):
        for path in ("/", "/alive", "/static/app.js", "/nothing-here"):
            headers = (await space.client.get(path)).headers
            assert "frame-ancestors 'none'" in headers["content-security-policy"]
            assert headers["x-content-type-options"] == "nosniff"

    run(body)


def test_test_alerts_are_limited(run):
    async def body(space):
        await sign_in(space)
        world = World(space)
        await world.add_slack()
        web.app.state.limits.alerts = limits.Limiter(burst=1, per_second=0)
        (channel,) = await space.rows("SELECT id FROM channels WHERE workspace_id = %s", space.id)
        replies = [await post(space, f"/alerts/{channel['id']}/test") for _ in range(2)]
        assert [reply.status_code for reply in replies] == [200, 429]

    run(body)


def test_a_tally_adds_up_a_flood_into_one_write(monkeypatch):
    monkeypatch.setattr(limits, "WRITE_AFTER_S", 0)
    written = []

    async def write(*what):
        written.append(what)

    async def body():
        tally = limits.Tally(write)
        for _ in range(500):
            tally.add("key", "too_fast")
        await tally.finish()

    asyncio.run(body())
    assert written == [("key", "too_fast", 500)]
