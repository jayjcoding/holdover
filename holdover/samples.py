"""Made-up events that look like the real ones, for trying things out."""

import json
import random
import uuid
from datetime import UTC, datetime

CUSTOMERS = [
    ("Maya Iyer", "maya.iyer@example.com"),
    ("Tom Reyes", "tom.reyes@example.com"),
    ("Ana Silva", "ana.silva@example.com"),
    ("Søren Østergaard-Lindqvist", "soren@example.com"),
    ("Chidinma Okonkwo", "chidinma.okonkwo@example.com"),
    ("Li Wei", "li.wei@example.com"),
]
ITEMS = ["Linen shirt", "Canvas tote", "Enamel mug", "Wool socks, pair", "Desk lamp"]


def build(kind: str) -> tuple[dict[str, str], bytes]:
    """Headers and body for one new event, before signing."""
    return {"stripe": _payment, "shopify": _order, "github": _push}[kind]()


def _body(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode()


def _payment() -> tuple[dict[str, str], bytes]:
    name, email = random.choice(CUSTOMERS)
    now = int(datetime.now(UTC).timestamp())
    payment = {
        "id": f"pi_{uuid.uuid4().hex[:24]}",
        "object": "payment_intent",
        "amount": random.randrange(1200, 24000, 50),
        "currency": "usd",
        "receipt_email": email,
        "metadata": {"order_number": str(random.randint(1000, 9999)), "customer_name": name},
        "status": "succeeded",
    }
    payload = {
        "id": f"evt_{uuid.uuid4().hex[:24]}",
        "object": "event",
        "type": "payment_intent.succeeded",
        "created": now,
        "livemode": False,
        "data": {"object": payment},
    }
    return {"content-type": "application/json; charset=utf-8"}, _body(payload)


def _order() -> tuple[dict[str, str], bytes]:
    name, email = random.choice(CUSTOMERS)
    first, _, last = name.partition(" ")
    number = random.randint(1000, 9999)
    items = [
        {"title": title, "quantity": random.randint(1, 3), "price": f"{random.randint(8, 90)}.00"}
        for title in random.sample(ITEMS, random.randint(1, 3))
    ]
    payload = {
        "id": random.randrange(10**12, 10**13),
        "name": f"#{number}",
        "order_number": number,
        "email": email,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "currency": "USD",
        "total_price": f"{sum(float(i['price']) * i['quantity'] for i in items):.2f}",
        "financial_status": "paid",
        "customer": {"first_name": first, "last_name": last, "email": email},
        "line_items": items,
    }
    headers = {
        "content-type": "application/json",
        "x-shopify-topic": random.choice(["orders/paid", "orders/updated"]),
        "x-shopify-shop-domain": "corner-store.example.com",
        "x-shopify-webhook-id": str(uuid.uuid4()),
        "x-shopify-event-id": str(uuid.uuid4()),
    }
    return headers, _body(payload)


def _push() -> tuple[dict[str, str], bytes]:
    commit = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    payload = {
        "ref": "refs/heads/main",
        "after": commit,
        "repository": {"full_name": "corner-store/storefront"},
        "pusher": {"name": "riya"},
        "head_commit": {"id": commit, "message": "Show delivery estimate at checkout"},
    }
    headers = {
        "content-type": "application/json",
        "user-agent": "GitHub-Hookshot/sample",
        "x-github-event": "push",
        "x-github-delivery": str(uuid.uuid4()),
    }
    return headers, _body(payload)
