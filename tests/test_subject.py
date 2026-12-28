import json

import pytest

from holdover import samples, subject
from holdover.subject import Subject


def read(kind, payload):
    return subject.read(kind, json.dumps(payload).encode())


def test_stripe_payment():
    thing = {
        "amount": 3950, "currency": "usd", "receipt_email": "Maya@Example.com",
        "metadata": {"order_number": "1042", "customer_name": "Maya Iyer"},
    }  # fmt: skip
    found = read("stripe", {"data": {"object": thing}})
    assert found == Subject("maya@example.com", "Maya Iyer", "1042", 3950, "USD")


def test_stripe_partial_refund_shows_what_was_given_back():
    thing = {"amount": 5000, "amount_refunded": 1200, "currency": "eur"}
    assert read("stripe", {"data": {"object": thing}}).amount_minor == 1200


def test_shopify_order():
    order = {
        "name": "#1042", "order_number": 1042, "email": "tom@example.com", "currency": "USD",
        "total_price": "39.50", "customer": {"first_name": "Tom", "last_name": None},
    }  # fmt: skip
    assert read("shopify", order) == Subject("tom@example.com", "Tom", "1042", 3950, "USD")


def test_yen_have_no_cents():
    assert read("shopify", {"currency": "JPY", "total_price": "500"}).amount_minor == 500


def test_whoever_pushed_code_is_not_a_customer():
    assert read("github", {"email": "dev@example.com"}) == Subject()


@pytest.mark.parametrize(
    "body",
    [
        b"", b"not json", b"\xff\xfe", b"[]", b"null", b"3", b"[" * 100_000,
        b'{"data":[]}', b'{"data":{"object":"x"}}',
        b'{"email":{"a":1},"customer":[],"total_price":{},"currency":5,"order_number":true}',
        b'{"email":"\\u0000@\\ud800","currency":"usd","total_price":"NaN"}',
        b'{"currency":"usd","total_price":"1e999999"}',
        b'{"currency":"usd","total_price":"Infinity","order_number":' + b"9" * 400 + b"}",
        b'{"data":{"object":{"amount":' + b"9" * 60 + b',"currency":"\\u00e9\\u00e9\\u00e9"}}}',
    ],
)  # fmt: skip
@pytest.mark.parametrize("kind", ["stripe", "shopify", "github", "generic"])
def test_odd_bodies_are_survived(kind, body):
    found = subject.read(kind, body)
    assert found.amount_minor is None
    assert "\x00" not in (found.customer_email or "")
    (found.customer_email or "").encode()  # no half characters, which Postgres refuses


def test_a_mix_pairs_payments_with_their_orders():
    made = samples.build("mixed", 100)
    assert len(made) == 100
    about = [(s.kind, subject.read(s.kind, s.body)) for s in made]
    pairs = [
        (a, b)
        for (kind, a), (next_kind, b) in zip(about, about[1:], strict=False)
        if (kind, next_kind) == ("stripe", "shopify") and a.order_ref == b.order_ref
    ]
    assert len(pairs) > 5
    assert all(a == b for a, b in pairs)
