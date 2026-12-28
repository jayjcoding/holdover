import asyncio

from psycopg_pool import PoolTimeout

from holdover import samples, senders, web


def signed(space, kind):
    sample = samples.build(kind)[0]
    headers, body = sample.headers, sample.body
    return headers | senders.sign(kind, space.secret(kind), body), body


def test_100_at_once_are_all_stored_and_queued(run):
    async def body(space):
        async def send():
            headers, content = signed(space, "stripe")
            return await space.client.post(
                space.address("stripe"), content=content, headers=headers
            )

        answers = await asyncio.gather(*(send() for _ in range(100)))
        assert [a.status_code for a in answers] == [200] * 100
        assert await space.count_events() == 100
        assert len(await space.deliveries("Storefront")) == 100
        assert len(await space.deliveries("Ledger")) == 100

    run(body)


def test_same_event_20_times_at_once_is_stored_once(run):
    async def body(space):
        headers, content = signed(space, "stripe")
        answers = await asyncio.gather(
            *(
                space.client.post(space.address("stripe"), content=content, headers=headers)
                for _ in range(20)
            )
        )
        assert {a.status_code for a in answers} == {200}
        assert len({a.json()["id"] for a in answers}) == 1
        assert sum(not a.json()["duplicate"] for a in answers) == 1
        rows = await space.rows(
            "SELECT times_received FROM events WHERE workspace_id = %s", space.id
        )
        assert [row["times_received"] for row in rows] == [20]
        assert len(await space.deliveries("Storefront")) == 1

    run(body)


def test_identical_unsigned_bodies_are_separate_events(run):
    async def body(space):
        for _ in range(3):
            answer = await space.client.post(space.address("generic"), content=b'{"n":1}')
            assert answer.json()["duplicate"] is False
        assert await space.count_events() == 3

    run(body)


def test_bytes_survive_exactly(run):
    async def body(space):
        odd = b'{ "a":1.0,\r\n "b" : "\xc3\xb8" }\x00\xff'
        await space.client.post(space.address("generic"), content=odd)
        rows = await space.rows("SELECT body FROM events WHERE workspace_id = %s", space.id)
        assert bytes(rows[0]["body"]) == odd

    run(body)


def test_refusals_store_nothing(run):
    async def body(space):
        headers, content = signed(space, "shopify")
        forged = await space.client.post(
            space.address("shopify"), content=content + b" ", headers=headers
        )
        assert forged.status_code == 401
        assert (await space.client.post("/in/nobody", content=b"{}")).status_code == 404
        assert await space.count_events() == 0

    run(body)


def test_never_200_when_the_database_is_unavailable(run, monkeypatch):
    async def body(space):
        def broken():
            raise PoolTimeout("no connection")

        monkeypatch.setattr(web.app.state.pool, "connection", broken)
        answer = await space.client.post(space.address("generic"), content=b"{}")
        assert answer.status_code == 503

    run(body)
