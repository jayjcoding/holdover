"""One made-up night at Riya's shop, for designing with. Never shipped with the product.

The events are invented. The ratings, timelines and totals are worked out from them by the
same code the product uses.
"""

import json
import random
from datetime import UTC, datetime, timedelta

from holdover import impact, timeline

PEOPLE = [
    ("Maya Iyer", "maya.iyer@example.com"), ("Tom Reyes", "tom.reyes@example.com"),
    ("Ana Silva", "ana.silva@example.com"), ("Søren Østergaard-Lindqvist", "soren@example.com"),
    ("Chidinma Okonkwo", "chidinma.okonkwo@example.com"), ("Li Wei", "li.wei@example.com"),
    ("Priya Raghunathan", "priya.r@example.com"), ("Jonas Weber", "jonas.weber@example.com"),
    ("Fatima Al-Sayed", "fatima@example.com"), ("Grace Kim", "grace.kim@example.com"),
    ("Owen Hughes", "owen.hughes@example.com"), ("Lucía Fernández", "lucia.f@example.com"),
    ("Kenji Watanabe", "kenji.watanabe@example.com"), ("Noor Haddad", "noor@example.com"),
    ("Bartholomew Featherstonehaugh-Montgomery", "bartholomew.featherstonehaugh@example.com"),
]  # fmt: skip
STATES = {
    "during": "During an outage",
    "after": "After, 3 need you",
    "sorted": "After, all sorted",
    "empty": "Nothing yet",
}
APPS = ("Storefront", "Ledger")
SOURCE_OF = {"payment": "Stripe", "refund": "Stripe", "order": "Shopify", "push": "GitHub"}


def build(state: str) -> dict:
    now = datetime.now(UTC).replace(microsecond=0)
    if state == "empty":
        return {"now": now, "events": [], "incidents": [], "apps": _apps(now, None, [])}
    down = now - (timedelta(minutes=34) if state == "during" else timedelta(hours=6, minutes=41))
    back = None if state == "during" else down + timedelta(minutes=20)
    events = _events(random.Random(11), state, now, down, back)
    current = _incident(state, now, down, back, events)
    earlier = {
        "id": 3, "app": "Ledger", "down_since": now - timedelta(days=9, hours=3),
        "back_at": now - timedelta(days=9, hours=2, minutes=56), "held": 6, "people": [],
        "open": 0, "worst": impact.Level.LOW, "counts": {}, "short": True,
    }  # fmt: skip
    return {
        "now": now,
        "events": sorted(events, key=lambda e: e["received_at"], reverse=True),
        "incidents": [current, earlier],
        "apps": _apps(now, down if state == "during" else None, events),
        "lanes": current["lanes"],
    }


def _events(rng, state, now, down, back) -> list[dict]:
    events, order = [], 1031
    at, end = down - timedelta(minutes=24), min(now, (back or now) + timedelta(minutes=22))
    turned_away = {"payment_intent.succeeded": 1, "orders/cancelled": 1, "charge.refunded": 1}
    shoppers = PEOPLE.copy()
    rng.shuffle(shoppers)
    turn = 0
    while (at := at + timedelta(seconds=rng.randint(35, 150))) < end:
        name, email = shoppers[turn % len(shoppers)]
        turn, order = turn + 1, order + 1
        amount = rng.randrange(1200, 24000, 50)
        story = rng.choices(["buys", "changes", "cancels", "refund", "deploy"], [6, 2, 1, 1, 1])[0]
        steps = {
            "buys": [("payment", "payment_intent.succeeded", 0), ("order", "orders/paid", 2)],
            "changes": [("order", "orders/updated", 0)],
            "cancels": [("order", "orders/cancelled", 0)],
            "refund": [("refund", "charge.refunded", 0)],
            "deploy": [("push", "push", 0)],
        }[story]
        for kind, event_type, later in steps:
            person = None if kind == "push" else {"name": name, "email": email}
            events.append({
                "id": 48200 + len(events), "source": SOURCE_OF[kind], "type": event_type,
                "customer": person, "order": None if kind == "push" else order,
                "amount": impact.money(amount, "usd") if kind in ("payment", "refund") else None,
                "received_at": at + timedelta(seconds=later), "times_received": 1,
            })  # fmt: skip
    # Make sure the night includes one of each thing that can be turned away.
    held = [e for e in events if down <= e["received_at"] < (back or now)]
    if state == "after":
        for wanted in ("orders/cancelled", "charge.refunded"):
            if not any(e["type"] == wanted for e in held):
                spare = next(e for e in held if e["type"] == "orders/updated")
                spare["type"] = wanted
                if wanted == "charge.refunded":
                    spare |= {"source": "Stripe", "amount": impact.money(4650, "usd")}
    drained = 0
    for event in events:
        received = event["received_at"]
        storefront = {"app": "Storefront", "attempts": [_ok(received)]}
        if down <= received and (back is None or received < back):
            tried = received < down + timedelta(minutes=3)
            storefront["attempts"] = [_failed(received + timedelta(seconds=1))] if tried else []
            if back is not None:
                drained += 1
                sent = back + timedelta(seconds=2 + drained // 3)
                if state == "after" and turned_away.get(event["type"]):
                    turned_away[event["type"]] = 0
                    waits = (0, 10, 41)
                    storefront["attempts"] += [_refused(sent + timedelta(seconds=w)) for w in waits]
                    storefront["gave_up"] = True
                else:
                    storefront["attempts"].append(_ok(sent))
        event["legs"] = [_leg(storefront), _leg({"app": "Ledger", "attempts": [_ok(received)]})]
        event["body"] = _body(event)
        event["headers"] = _headers(event)
    if len(events) > 8:
        events[7]["times_received"] = 2
    return events


def _leg(leg: dict) -> dict:
    last = leg["attempts"][-1] if leg["attempts"] else None
    arrived = last["at"] if last and last["outcome"] == "accepted" else None
    gave_up = leg.get("gave_up", False)
    state = "delivered" if arrived else "gave_up" if gave_up else "held"
    return leg | {"state": state, "arrived_at": arrived, "gave_up": gave_up, "last": last}


def _attempt(at, ms, outcome, status, reply):
    return {"at": at, "ms": ms, "outcome": outcome, "status": status, "reply": reply}


def _ok(at):
    ms = 90 + at.second * 7
    return _attempt(at + timedelta(milliseconds=400), ms, "accepted", 200, '{"ok":true}')


def _failed(at):
    page = "<html>\n<head><title>502 Bad Gateway</title></head>\n<body>nginx</body>\n</html>"
    return _attempt(at, 31, "failed", 502, page)


def _refused(at):
    reply = '{"error":"missing field: order_ref","code":"validation_failed"}'
    return _attempt(at, 64, "refused", 422, reply)


def _body(event) -> str:
    person, order = event["customer"], event["order"]
    if event["source"] == "GitHub":
        body = {
            "ref": "refs/heads/main",
            "repository": {"full_name": "corner-store/storefront"},
            "head_commit": {"message": "Show delivery estimate at checkout"},
        }
    elif event["source"] == "Stripe":
        payment = {
            "id": f"pi_{order}xT4",
            "amount": event["amount"],
            "receipt_email": person["email"],
            "metadata": {"order_number": str(order)},
        }
        body = {"id": f"evt_{event['id']}Qk29s", "type": event["type"], "data": {"object": payment}}
    else:
        lines = [
            {
                "title": f"Linen shirt, size {size}",
                "sku": f"LS-{size}-0{n}",
                "quantity": 1,
                "gift_note": "Happy birthday! " + "With love. " * n * n,
            }
            for n, size in enumerate(("S", "M", "L", "XL"), 1)
        ]
        customer = {"name": person["name"]}
        body = {"name": f"#{order}", "email": person["email"], "customer": customer, "items": lines}
    return json.dumps(body, indent=2, ensure_ascii=False)


def _headers(event) -> list[tuple[str, str]]:
    own = {
        "Stripe": [("Stripe-Signature", "t=1798999999,v1=5257a869e7ecebeda32affa62cdca3fa51cad7")],
        "Shopify": [("X-Shopify-Topic", event["type"]), ("X-Shopify-Hmac-Sha256", "Xm3kQ0b8…")],
        "GitHub": [("X-GitHub-Event", "push"), ("X-Hub-Signature-256", "sha256=757107ea0eb25…")],
    }[event["source"]]
    return [("Content-Type", "application/json"), ("User-Agent", event["source"]), *own]


def _incident(state, now, down, back, events) -> dict:
    caught = [e for e in events if down <= e["received_at"] < (back or now)]
    legs = [leg for e in caught for leg in e["legs"] if leg["app"] == "Storefront"]
    people, nameless = impact.affected([as_impact(e, "Storefront") for e in caught], now)
    start, end = down - timedelta(minutes=20), min(now, (back or now) + timedelta(minutes=18))
    counts = {level: sum(p.level is level for p in people) for level in reversed(impact.Level)}
    gave_up = sum(leg["gave_up"] for leg in legs)
    arrived = sum(leg["state"] == "delivered" for leg in legs)
    log = [
        (down, "Storefront answered 502 for the first time."),
        (down + timedelta(minutes=2), "Five failures in a row. We stopped sending and began "
                                      "holding its events."),
        (down + timedelta(minutes=5), "Told you, because a customer had paid and was waiting."),
    ]  # fmt: skip
    if back:
        log += [
            (back, "A check got through. Storefront was back."),
            (back + timedelta(seconds=16), f"Sent all {len(caught)} held events, oldest first. "
                                           f"Storefront accepted {arrived}."),
        ]  # fmt: skip
    if gave_up:
        log.append((back + timedelta(minutes=1), f"Stopped trying {gave_up} events that "
                                                 "Storefront kept turning away."))  # fmt: skip
    return {
        "id": 4, "app": "Storefront", "other": "Ledger", "down_since": down, "back_at": back,
        "held": len(caught), "arrived": arrived, "gave_up": gave_up,
        "open": len(caught) - arrived, "people": people, "nameless": nameless, "counts": counts,
        "worst": people[0].level, "why": "It answered 502 Bad Gateway.", "log": log,
        "events": {e["id"]: e for e in caught}, "next_check_s": 19,
        "lanes": lanes(events, start, end, down, back or end, bool(back)),
    }  # fmt: skip


def as_impact(event, app) -> impact.Leg:
    leg = next(leg for leg in event["legs"] if leg["app"] == app)
    return impact.Leg(
        event_id=event["id"], event_type=event["type"], app=app,
        customer=event["customer"] and event["customer"]["email"],
        received_at=event["received_at"], arrived_at=leg["arrived_at"], gave_up=leg["gave_up"],
    )  # fmt: skip


def lanes(events, start, end, down, back, is_back) -> dict:
    marks = {app: [] for app in APPS}
    for event in events:
        at = event["received_at"]
        for leg in event["legs"]:
            kind = timeline.kind_of(at, leg["arrived_at"], leg["gave_up"])
            marks[leg["app"]].append((at, kind))
    return {
        "start": start, "end": end, "down": down, "back": back if is_back else None,
        "down_at": timeline.share(down, start, end), "back_at": timeline.share(back, start, end),
        "rows": [(app, timeline.bars(marks[app], start, end, 72, 4)) for app in APPS],
        "outage_in": "Storefront",
    }  # fmt: skip


def _apps(now, down, events) -> list[dict]:
    def tally(app, state):
        return sum(leg["state"] == state for e in events for leg in e["legs"] if leg["app"] == app)

    return [
        {"id": n, "name": app, "url": f"https://{app.lower()}.corner-store.example.com/webhooks",
         "down_since": down if app == "Storefront" else None, "delivered": tally(app, "delivered"),
         "held": tally(app, "held"), "gave_up": tally(app, "gave_up"), "check_in_s": 19,
         "sample": True, "mode": "fails" if down and app == "Storefront" else "works"}
        for n, app in enumerate(APPS, 1)
    ]  # fmt: skip


SOURCES = [
    {"kind": "Stripe", "key": "q7Yt0fKx2mVb", "signed": True, "where": "Developers > Webhooks"},
    {"kind": "Shopify", "key": "Zr4nLw81sHcd", "signed": True, "where": "Settings > Notifications"},
    {"kind": "GitHub", "key": "m0PeXu93aTgk", "signed": True, "where": "Settings > Webhooks"},
    {"kind": "Anything else", "key": "e5JbCi67oRvf", "signed": False, "where": None},
]
