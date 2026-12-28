"""Who and what an event is about: the customer, the order and the amount.

Everything here is a best effort on somebody else's data. Whatever we cannot read stays empty,
and nothing in a body may ever stop the event from being stored.
"""

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .impact import NO_DECIMALS

LARGEST_READ = 1_000_000  # bytes; parsing more than this would slow down our answer
LARGEST_AMOUNT = 10**15


@dataclass(frozen=True)
class Subject:
    customer_email: str | None = None
    customer_name: str | None = None
    order_ref: str | None = None
    amount_minor: int | None = None
    currency: str | None = None


def read(kind: str, body: bytes) -> Subject:
    if kind == "github" or len(body) > LARGEST_READ:
        return Subject()  # GitHub names whoever pushed, who is not a customer
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return Subject()
    if kind == "stripe":
        return _stripe(_dict(_dict(_dict(payload).get("data")).get("object")))
    return _shopify(_dict(payload))


def _stripe(thing: dict) -> Subject:
    details = _dict(thing.get("customer_details"))
    billing = _dict(thing.get("billing_details"))
    metadata = _dict(thing.get("metadata"))
    amounts = ("amount_refunded", "amount_total", "amount_paid", "amount_received", "amount")
    amount = next((v for name in amounts if (v := _whole(thing.get(name)))), None)
    return Subject(
        _email(
            thing.get("receipt_email"),
            details.get("email"),
            billing.get("email"),
            thing.get("customer_email"),
        ),
        _text(
            details.get("name"),
            billing.get("name"),
            thing.get("customer_name"),
            metadata.get("customer_name"),
        ),
        _text(metadata.get("order_number"), metadata.get("order_id")),
        amount,
        _currency(thing.get("currency")),
    )


def _shopify(thing: dict) -> Subject:
    """Shopify's shape. Also worth trying on senders we do not know."""
    customer = _dict(thing.get("customer"))
    names = [_text(customer.get("first_name")), _text(customer.get("last_name"))]
    currency = _currency(thing.get("currency"))
    order = _text(thing.get("order_number"), thing.get("name"), thing.get("order_id"))
    return Subject(
        _email(thing.get("email"), thing.get("contact_email"), customer.get("email")),
        " ".join(filter(None, names)) or _text(customer.get("name")),
        order.lstrip("#") if order else None,
        _minor(thing.get("total_price"), currency),
        currency,
    )


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _text(*candidates: object) -> str | None:
    """The first usable one, as short text that Postgres will accept."""
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 10**18:
            value = str(value)
        if isinstance(value, str):
            clean = value.replace("\x00", "").encode("utf-8", "replace").decode().strip()[:200]
            if clean:
                return clean
    return None


def _email(*candidates: object) -> str | None:
    found = (_text(value) for value in candidates)
    return next((text.lower() for text in found if text and "@" in text), None)


def _currency(value: object) -> str | None:
    text = _text(value)
    return text.upper() if text and len(text) == 3 and text.isascii() and text.isalpha() else None


def _whole(value: object) -> int | None:
    usable = isinstance(value, int) and not isinstance(value, bool)
    return value if usable and 0 < value < LARGEST_AMOUNT else None


def _minor(value: object, currency: str | None) -> int | None:
    """Shopify writes "39.50". Keep it as Stripe does: 3950."""
    text = _text(value)
    if text is None or currency is None:
        return None
    try:
        amount = Decimal(text)
        if not amount.is_finite() or abs(amount) > LARGEST_AMOUNT:
            return None
        return _whole(int(amount * (1 if currency in NO_DECIMALS else 100)))
    except InvalidOperation:
        return None
