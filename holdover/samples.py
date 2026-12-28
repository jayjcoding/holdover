"""Made-up events that look like the real ones, for trying things out."""

import json
import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

CUSTOMERS = [
    ("Maya Iyer", "maya.iyer@example.com"),
    ("Tom Reyes", "tom.reyes@example.com"),
    ("Ana Silva", "ana.silva@example.com"),
    ("Søren Østergaard-Lindqvist", "soren@example.com"),
    ("Chidinma Okonkwo", "chidinma.okonkwo@example.com"),
    ("Li Wei", "li.wei@example.com"),
    ("Priya Raghunathan", "priya.r@example.com"),
    ("Fatima Al-Sayed", "fatima@example.com"),
    ("Kenji Watanabe", "kenji.watanabe@example.com"),
    ("Lucía Fernández", "lucia.f@example.com"),
    ("Bartholomew Featherstonehaugh-Montgomery", "bartholomew.featherstonehaugh@example.com"),
]
ITEMS = ["Linen shirt", "Canvas tote", "Enamel mug", "Wool socks, pair", "Desk lamp"]


@dataclass(frozen=True)
class Sample:
    kind: str
    headers: dict[str, str]  # before signing
    body: bytes


@dataclass(frozen=True)
class Purchase:
    name: str
    email: str
    order: int
    items: list[dict]

    @property
    def total(self) -> int:
        return sum(item["price"] * item["quantity"] for item in self.items)


def build(kind: str, count: int = 1) -> list[Sample]:
    """New events of one kind, or a mix in which a payment and its order belong together."""
    if kind != "mixed":
        make = {"stripe": _payment, "shopify": _order, "github": _push}[kind]
        return [make(_purchase()) for _ in range(count)]
    made: list[Sample] = []
    while len(made) < count:
        bought = _purchase()
        story = random.choices(
            [
                [_payment(bought), _order(bought)],
                [_order(bought, "orders/updated")],
                [_order(bought, "orders/cancelled")],
                [_payment(bought, "charge.refunded")],
                [_push(bought)],
            ],
            [6, 2, 1, 1, 1],
        )
        made += story[0]
    return made[:count]


def _purchase() -> Purchase:
    name, email = random.choice(CUSTOMERS)
    items = [
        {"title": title, "quantity": random.randint(1, 3), "price": random.randint(8, 90)}
        for title in random.sample(ITEMS, random.randint(1, 3))
    ]
    return Purchase(name, email, random.randint(1000, 9999), items)


def _body(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode()


def _payment(bought: Purchase, event_type: str = "payment_intent.succeeded") -> Sample:
    refund = event_type == "charge.refunded"
    amount = bought.total * 100
    thing = {
        "id": ("ch_" if refund else "pi_") + uuid.uuid4().hex[:24],
        "object": "charge" if refund else "payment_intent",
        "amount": amount,
        "currency": "usd",
        "receipt_email": bought.email,
        "metadata": {"order_number": str(bought.order), "customer_name": bought.name},
        "status": "succeeded",
    } | ({"amount_refunded": amount, "refunded": True} if refund else {})
    payload = {
        "id": f"evt_{uuid.uuid4().hex[:24]}",
        "object": "event",
        "type": event_type,
        "created": int(datetime.now(UTC).timestamp()),
        "livemode": False,
        "data": {"object": thing},
    }
    return Sample("stripe", {"content-type": "application/json; charset=utf-8"}, _body(payload))


def _order(bought: Purchase, topic: str = "orders/paid") -> Sample:
    first, _, last = bought.name.partition(" ")
    payload = {
        "id": random.randrange(10**12, 10**13),
        "name": f"#{bought.order}",
        "order_number": bought.order,
        "email": bought.email,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "currency": "USD",
        "total_price": f"{bought.total}.00",
        "financial_status": "paid",
        "customer": {"first_name": first, "last_name": last, "email": bought.email},
        "line_items": [item | {"price": f"{item['price']}.00"} for item in bought.items],
    }
    headers = {
        "content-type": "application/json",
        "x-shopify-topic": topic,
        "x-shopify-shop-domain": "corner-store.example.com",
        "x-shopify-webhook-id": str(uuid.uuid4()),
        "x-shopify-event-id": str(uuid.uuid4()),
    }
    return Sample("shopify", headers, _body(payload))


def _push(_: Purchase) -> Sample:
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
    return Sample("github", headers, _body(payload))
