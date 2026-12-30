"""The pages, on real data."""

import json
import re
import uuid

import pytest
from test_delivery import add_events, claim
from test_outage import BROKEN, OK, answer
from test_recovery import event_ids, progress, refuse_all, states

from holdover import apps, history, outbound, senders


async def sign_in(space):
    await space.client.get(f"/w/{space.token}")


async def get(space, address, status=200):
    reply = await space.client.get(address, follow_redirects=True)
    assert reply.status_code == status, (address, reply.text)
    ids = re.findall(r'\sid="([^"]+)"', reply.text)
    assert len(ids) == len(set(ids)), (address, "repeats an id")
    assert set(re.findall(r'data-opens="([^"]+)"', reply.text)) <= set(ids) or "hx" in address
    return reply.text


async def post(space, address, **form):
    return await space.client.post(address, data=form, follow_redirects=True)


async def stripe_event(space, **thing):
    payload = {"id": f"evt_{uuid.uuid4().hex}", "type": "payment_intent.succeeded",
               "data": {"object": thing}}  # fmt: skip
    body = json.dumps(payload).encode()
    headers = senders.sign("stripe", space.secret("stripe"), body)
    reply = await space.client.post(space.address("stripe"), content=body, headers=headers)
    return reply.json()["id"]


def test_every_page_works_with_nothing_and_with_something(run):
    async def body(space):
        await sign_in(space)
        pages = ["/", "/events", "/events?status=gave_up", "/events?status=nonsense&app=x&before=y",
                 "/events?q=%25", "/setup", "/try", "/try/received", "/now", "/find?q=",
                 "/find?q=nobody", "/events?recovery=999999"]  # fmt: skip
        for address in pages:
            await get(space, address)
        await refuse_all(space, 2)
        for address in [*pages, f"/events/{(await event_ids(space))[0]}"]:
            await get(space, address)
        assert "Sending has stopped" in await get(space, "/")  # no worker runs in this test
        await space.rows(
            "INSERT INTO heartbeats VALUES ('worker', now())"
            " ON CONFLICT (name) DO UPDATE SET seen_at = now()"
        )
        assert "2 events need you" in await get(space, "/")

    run(body)


def test_sending_everything_that_matched_ignores_what_came_later(run):
    async def body(space):
        await sign_in(space)
        await refuse_all(space, 30)
        page = await get(space, "/events?status=gave_up")
        up_to = re.search(r'name="up_to" value="(\d+)"', page)[1]
        once = re.search(r'name="once" value="([^"]+)"', page)[1]
        await space.rows(  # one more gives up while the dialog is open
            "UPDATE deliveries SET state = 'gave_up' WHERE event_id = %s",
            (await stripe_event(space)),
        )
        reply = await post(space, "/recover", matching="true", status="gave_up", up_to=up_to,
                           once=once)  # fmt: skip
        assert "Sending again: 0 of 30 arrived" in reply.text
        assert (await states(space, "Ledger")).count("pending") == 0

    run(body)


def test_sending_one_from_its_own_page(run):
    async def body(space):
        await sign_in(space)
        await refuse_all(space, 1)
        number = (await event_ids(space))[0]
        page = await get(space, f"/events/{number}")
        assert "turned it away" in page and "missing field" in page
        reply = await post(space, "/recover", event=number, app=space.apps["Storefront"],
                           to="every", from_event="true", once=str(uuid.uuid4()))  # fmt: skip
        assert reply.url.path == f"/events/{number}"
        await answer(space, await claim(space), OK)
        page = await get(space, str(reply.url.copy_with(scheme=None, host=None)))
        assert "It arrived." in page and "You sent it" in page
        assert (await progress(space, reply.url.params["recovery"]))["arrived"] == 1

    run(body)


def test_search_leads_to_the_one_thing_it_can_mean(run):
    async def body(space):
        await sign_in(space)
        maya = {"receipt_email": "maya@example.com", "metadata": {"order_number": "777000"}}
        first = await stripe_event(space, **maya)
        await stripe_event(space, receipt_email="maya@example.com")
        await stripe_event(space, receipt_email="100%@example.com")

        async def leads_to(q):
            return (await space.client.get("/find", params={"q": q})).headers["location"]

        assert await leads_to("MAYA@example.com") == "/customers/maya@example.com"
        assert await leads_to("#777000") == f"/events/{first}"
        assert await leads_to(str(first)) == f"/events/{first}"
        assert await leads_to("payment_intent") == "/events?q=payment_intent"
        assert "100%@example.com" in await get(space, "/events?q=100%25")
        assert "maya" not in await get(space, "/events?q=100%25")

    run(body)


def test_one_workspace_never_sees_anothers_events(run):
    async def body(space):
        number = await stripe_event(space, receipt_email="private@example.com")
        other = await type(space).create(space.pool, space.client)
        await sign_in(other)
        for address in (
            f"/events/{number}",
            f"/events/{number}/body",
            f"/events/{number}/journeys",
        ):
            await get(space, address, 404)
        for address in ("/events", "/events?q=private", "/find?q=private@example.com",
                        "/customers/private@example.com"):  # fmt: skip
            assert f"/events/{number}" not in await get(space, address)

    run(body)


def test_payloads_and_replies_are_shown_never_run(run):
    async def body(space):
        await sign_in(space)
        nasty = "<script>alert(1)</script>"
        number = await stripe_event(
            space, receipt_email=f"{nasty}@x", metadata={"customer_name": nasty}
        )
        for address in (f"/events/{number}", "/events", "/", f"/events?q={nasty}", "/setup"):
            assert nasty not in await get(space, address)
        reply = await space.client.get(f"/events/{number}/body")
        assert reply.headers["content-disposition"].startswith("attachment")
        assert reply.headers["content-type"] == "application/octet-stream"

    run(body)


@pytest.mark.parametrize("content", [b"", b"\xff\x00\x01", b'"\\ud800"', b"[" * 9999, b"9" * 5000])
def test_odd_payloads_still_have_a_page(run, content):
    async def body(space):
        await sign_in(space)
        reply = await space.client.post(space.address("generic"), content=content)
        number = reply.json()["id"]
        await get(space, f"/events/{number}")
        assert (await space.client.get(f"/events/{number}/body")).content == content

    run(body)


def test_a_wrong_secret_is_noticed_and_saving_the_right_one_fixes_it(run):
    async def body(space):
        await sign_in(space)
        payload = b'{"id":"evt_1"}'

        async def send():
            headers = senders.sign("stripe", "whsec_real", payload)
            return await space.client.post(
                space.address("stripe"), content=payload, headers=headers
            )

        assert (await send()).status_code == 401
        assert "1 request was refused" in await get(space, "/setup")
        source = space.sources["stripe"]["id"]
        reply = await post(space, f"/sources/{source}/secret", secret=" whsec_real ")
        assert "1 refused event matches it and is now in Events" in reply.text
        assert "1 request was refused" not in reply.text and "whsec_real" not in reply.text
        again = await send()  # the sender tries again, as it was told to
        assert again.status_code == 200 and again.json()["duplicate"] is True
        assert len(await space.deliveries("Storefront")) == 1

    run(body)


def test_adding_and_changing_an_app(run, monkeypatch):
    async def look_up(host, port):
        return ["10.0.0.1" if "inside" in host else "93.184.215.14"]

    monkeypatch.setattr(outbound, "look_up", look_up)

    async def body(space):
        await sign_in(space)
        stripe = space.sources["stripe"]["id"]
        new = {"name": "Warehouse", "from": stripe}
        reply = await post(space, "/apps", url="https://inside.example.com", **new)
        assert reply.status_code == 422 and "private network" in reply.text
        assert 'value="Warehouse"' in reply.text  # what was typed is still there
        reply = await post(space, "/apps", url="https://shop.example.com/hooks", **new)
        assert "App added" in reply.text
        app = (await space.rows("SELECT * FROM destinations WHERE name = 'Warehouse'"
                                " AND workspace_id = %s", space.id))[0]["id"]  # fmt: skip
        space.apps["Warehouse"] = app
        await add_events(space, 1)  # generic, which Warehouse did not ask for
        assert await space.deliveries("Warehouse") == []
        await stripe_event(space)
        assert len(await space.deliveries("Warehouse")) == 1

        settings = {"name": "Depot", "timeout_s": 5, "slots": 2, "from": stripe}
        reply = await post(space, f"/apps/{app}", url="http://inside.example.com", **settings)
        assert reply.status_code == 422
        reply = await post(space, f"/apps/{app}", url="https://shop.example.com/new", **settings)
        assert "Saved." in reply.text and "https://shop.example.com/new" in reply.text
        assert "paused" in (await post(space, f"/apps/{app}/pause")).text.lower()
        assert "Resumed" in (await post(space, f"/apps/{app}/resume")).text
        assert "Depot" not in (await post(space, f"/apps/{app}/remove")).text

    run(body)


def test_a_customers_page_says_what_they_are_missing(run):
    async def body(space):
        await sign_in(space)
        about = {"order_number": "88", "customer_name": "Ana Silva"}
        await stripe_event(
            space, receipt_email="ana@example.com", amount=3950, currency="usd", metadata=about
        )
        page = await get(space, "/customers/ANA@example.com")
        assert "Ana Silva" in page and "Medium" in page
        assert re.sub(r"\s+", " ", page).count("Paid 39.50 USD for order #88") == 2  # each app
        await answer(space, await claim(space), OK)
        assert "arrived on time" in await get(space, "/customers/ana@example.com")

    run(body)


def test_sample_apps_do_as_they_are_told(run):
    async def body(space):
        await sign_in(space)
        app = space.apps["Storefront"]
        row = await space.rows("SELECT url_key FROM sample_apps WHERE destination_id = %s", app)
        address = f"/sample-app/{row[0]['url_key']}"
        for mode, status in [("fails", 500), ("refuses", 422), ("nap", 503), ("works", 200)]:
            await post(space, f"/try/apps/{app}", mode=mode)
            assert (await space.client.post(address)).status_code == status
        await post(space, f"/try/apps/{app}", mode="nap")
        assert "comes back by itself" in await get(space, "/try/received")
        await space.rows("UPDATE sample_apps SET works_again_at = now() WHERE destination_id = %s",
                         app)  # fmt: skip
        assert (await space.client.post(address)).status_code == 200

    run(body)


def test_forms_from_other_sites_are_refused(run):
    async def body(space):
        await sign_in(space)
        app = space.apps["Storefront"]
        for address in ("/recover", "/apps", f"/apps/{app}", f"/apps/{app}/remove",
                        f"/apps/{app}/pause", "/try/send"):  # fmt: skip
            reply = await space.client.post(address, headers={"origin": "https://evil.example"})
            assert reply.status_code == 403, address

    run(body)


def test_counts_agree_with_lists(run):
    """The counts and the lists behind them are separate queries, so check every combination."""

    async def body(space):
        await refuse_all(space, 3)
        await add_events(space, 2)
        await answer(space, await claim(space), OK)
        await add_events(space, 1)
        await answer(space, await claim(space), BROKEN)
        async with space.pool.connection() as conn:
            brief = await apps.add(conn, space.id, "Brief", "https://b.example.com",
                                   [space.sources["generic"]["id"]])  # fmt: skip
        await add_events(space, 2)
        async with space.pool.connection() as conn:
            await apps.remove(conn, space.id, brief)
            await conn.execute("DELETE FROM routes WHERE destination_id = ANY(%s)",
                               (list(space.apps.values()),))  # fmt: skip
        await add_events(space, 2)
        seen = set()
        async with space.pool.connection() as conn:
            for app in (None, *space.apps.values(), brief):
                counts = await history.counts(conn, space.id, history.Filter(app=app))
                for status in history.STATUS:
                    wanted = history.Filter(status=status, app=app)
                    listed = await history.events(conn, space.id, wanted, limit=999)
                    assert counts[status] == len(listed), (app, status)
                    seen |= {status} if listed else set()
        assert seen == set(history.STATUS)

    run(body)
