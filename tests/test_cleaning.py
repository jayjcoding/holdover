from datetime import timedelta

import pytest
from test_alerts import World
from test_delivery import add_events, claim
from test_incidents import NO, bring_back, drain
from test_outage import take_down
from test_recovery import refuse_all
from test_screens import get, post, sign_in

from holdover import cleaning


@pytest.fixture(autouse=True)
def alone(monkeypatch):
    """Cleaning covers every workspace, and other tests leave theirs behind."""
    monkeypatch.setattr(cleaning, "AT_ONCE", 100_000)


async def age(space, days):
    await space.rows(
        "UPDATE events SET received_at = received_at - make_interval(days => %s)"
        " WHERE workspace_id = %s", days, space.id)  # fmt: skip


async def settle(space, state="delivered"):
    await space.rows("UPDATE deliveries v SET state = %s FROM events e WHERE e.id = v.event_id"
                     " AND e.workspace_id = %s", state, space.id)  # fmt: skip


def test_arrived_events_go_after_two_weeks_and_others_after_a_month(run):
    async def body(space):
        for state in ("delivered", "gave_up", "pending"):
            await add_events(space, 1)
            newest = "SELECT max(id) FROM events WHERE workspace_id = %s"
            await space.rows(f"UPDATE deliveries SET state = %s WHERE event_id = ({newest})",
                             state, space.id)  # fmt: skip
        await age(space, 13)
        await cleaning.clean(space.pool)
        assert await space.count_events() == 3
        await age(space, 2)
        await cleaning.clean(space.pool)
        assert await space.count_events() == 2  # still waiting, or in need of her
        await age(space, 16)
        await cleaning.clean(space.pool)
        assert await space.count_events() == 0

    run(body)


def test_events_of_an_incident_stay_as_long_as_it_does(run):
    async def body(space):
        await take_down(space, 5)
        await bring_back(space)
        await settle(space)
        await age(space, 15)
        await cleaning.clean(space.pool)
        assert await space.count_events() == 5
        await space.rows("UPDATE incidents SET back_at = back_at - interval '15 days'")
        await cleaning.clean(space.pool)
        assert await space.count_events() == 0
        assert await space.rows("SELECT i.id FROM incidents i JOIN destinations d"
                                " ON d.id = i.destination_id WHERE d.workspace_id = %s",
                                space.id) == []  # fmt: skip

    run(body)


def test_a_full_workspace_loses_its_oldest_arrived_events_first(run, monkeypatch):
    monkeypatch.setattr(cleaning, "MOST_EVENTS", 10)

    async def body(space):
        await add_events(space, 3)
        await settle(space, "gave_up")
        stuck = {r["event_id"] for r in await space.deliveries("Storefront")}
        await add_events(space, 12)
        await space.rows("UPDATE deliveries v SET state = 'delivered' FROM events e"
                         " WHERE e.id = v.event_id AND e.workspace_id = %s"
                         " AND v.state = 'pending'", space.id)  # fmt: skip
        newest = max(r["event_id"] for r in await space.deliveries("Storefront"))
        await cleaning.clean(space.pool)
        left = {r["event_id"] for r in await space.deliveries("Storefront")}
        assert len(left) == 10 and stuck < left and newest in left

    run(body)


def test_when_only_stuck_events_are_left_new_ones_are_refused_aloud(run, monkeypatch):
    monkeypatch.setattr(cleaning, "MOST_EVENTS", 3)

    async def body(space):
        await sign_in(space)
        world = World(space)
        await world.add_slack()
        await add_events(space, 5)
        await settle(space, "gave_up")
        await space.rows("UPDATE destinations SET told_gave_up_at = now()")
        await cleaning.clean(space.pool)
        assert await space.count_events() == 5
        answer = await space.client.post(space.address("generic"), content=b"{}")
        assert answer.status_code == 429 and answer.headers["retry-after"] == "3600"
        assert "Storage is full" in await get(space, "/")
        assert [t for t in await world.tick() if "Holdover is full" in t]
        assert not [t for t in await world.tick() if "Holdover is full" in t]

        # She leaves them. That makes them safe to delete, and there is room again.
        await post(space, "/leave", matching="true", status="gave_up", up_to=10**12)
        await cleaning.clean(space.pool)
        assert await space.count_events() == 3
        answer = await space.client.post(space.address("generic"), content=b"{}")
        assert answer.status_code == 200
        assert "Storage is full" not in await get(space, "/")

    run(body)


def test_everybody_keeps_less_when_the_database_fills_up(run, monkeypatch):
    async def body(space):
        await add_events(space, 2)
        await settle(space)
        await age(space, 4)
        await cleaning.clean(space.pool)
        assert await space.count_events() == 2
        monkeypatch.setattr(cleaning, "TIGHT_BYTES", 1)
        await add_events(space, 1)
        await cleaning.clean(space.pool)
        assert await space.count_events() == 1
        async with space.pool.connection() as conn:
            assert (await cleaning.allowance(conn)).keep == timedelta(days=3)
        # Room again: back to two weeks, though the files on disk are as big as before.
        monkeypatch.setattr(cleaning, "TIGHT_BYTES", 10**12)
        await cleaning.clean(space.pool)
        async with space.pool.connection() as conn:
            assert (await cleaning.allowance(conn)).keep == timedelta(days=14)

    run(body)


def test_abandoned_workspaces_go_and_visited_ones_stay(run):
    async def body(space):
        other = await type(space).create(space.pool, space.client)
        await space.rows("UPDATE workspaces SET last_seen_at = now() - interval '61 days'"
                         " WHERE id = ANY(%s)", [space.id, other.id])  # fmt: skip
        await sign_in(space)
        await get(space, "/")
        await cleaning.clean(space.pool)
        left = await space.rows("SELECT id FROM workspaces WHERE id = ANY(%s)",
                                [space.id, other.id])  # fmt: skip
        assert left == [{"id": space.id}]

    run(body)


def test_a_daily_limit_holds_events_for_real_apps_only(run, monkeypatch):
    monkeypatch.setattr(cleaning, "MOST_SENT_A_DAY", 3)

    async def body(space):
        await sign_in(space)
        await space.rows("DELETE FROM sample_apps WHERE destination_id = %s",
                         space.apps["Storefront"])  # fmt: skip
        await add_events(space, 3)
        await refuse_all(space, 3)
        await cleaning.clean(space.pool)
        await add_events(space, 1)
        jobs = await claim(space)
        assert {job.destination_id for job in jobs} == {space.apps["Ledger"]}
        assert "has had its 3 requests for today" in await get(space, "/")
        await space.rows("UPDATE destinations SET limited_until = now()")
        assert {job.destination_id for job in await claim(space)} == {space.apps["Storefront"]}

    run(body)


def test_leaving_events_unsent(run):
    async def body(space):
        await sign_in(space)
        await add_events(space, 2)
        await settle(space, "gave_up")
        assert "Leave unsent" in await get(space, "/events?status=gave_up")
        event = (await space.deliveries("Storefront"))[0]["event_id"]
        reply = await post(space, "/leave", event=event, app=space.apps["Storefront"],
                           from_event="true")  # fmt: skip
        assert "Left unsent" in reply.text and reply.url.path == f"/events/{event}"
        states = [r["state"] for r in await space.deliveries("Storefront")]
        assert states == ["cancelled", "gave_up"]
        assert {r["state"] for r in await space.deliveries("Ledger")} == {"gave_up"}

        other = await type(space).create(space.pool, space.client)
        await sign_in(other)
        await post(other, "/leave", event=(await space.deliveries("Ledger"))[0]["event_id"])
        assert {r["state"] for r in await space.deliveries("Ledger")} == {"gave_up"}

    run(body)


def test_an_incident_says_what_was_left_unsent(run):
    async def body(space):
        await sign_in(space)
        await take_down(space, 5)
        await bring_back(space, NO)
        await drain(space, NO)
        (incident,) = await space.rows(
            "SELECT i.id FROM incidents i JOIN destinations d ON d.id = i.destination_id"
            " WHERE d.workspace_id = %s", space.id)  # fmt: skip
        await settle(space, "gave_up")
        await post(space, "/leave", matching="true", status="gave_up", up_to=10**12)
        assert "unsent" in await get(space, f"/incidents/{incident['id']}")

    run(body)
