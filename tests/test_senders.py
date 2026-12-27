import hashlib
import hmac

import pytest
import stripe

from holdover import senders

BODY = '{"id":"evt_1","type":"payment_intent.succeeded","name":"Søren"}'.encode()


def test_stripes_own_library_accepts_our_signature():
    header = senders.sign("stripe", "whsec_test", BODY)["stripe-signature"]
    stripe.WebhookSignature.verify_header(BODY.decode(), header, "whsec_test", tolerance=300)


def test_github_documented_example():
    # From GitHub's "Validating webhook deliveries" page.
    signature = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    headers = {"x-hub-signature-256": signature}
    assert senders.is_authentic("github", "It's a Secret to Everybody", headers, b"Hello, World!")


@pytest.mark.parametrize("kind", ["stripe", "shopify", "github"])
def test_signature_covers_body_and_secret(kind):
    headers = senders.sign(kind, "right", BODY)
    assert senders.is_authentic(kind, "right", headers, BODY)
    assert not senders.is_authentic(kind, "right", headers, BODY + b" ")
    assert not senders.is_authentic(kind, "wrong", headers, BODY)
    assert not senders.is_authentic(kind, "right", {}, BODY)


def test_stripe_rejects_old_signatures_and_accepts_any_current_secret():
    old = senders.sign("stripe", "s", BODY, now=1000)
    assert senders.is_authentic("stripe", "s", old, BODY, now=1300)
    assert not senders.is_authentic("stripe", "s", old, BODY, now=1301)
    digest = hmac.new(b"s", b"1000." + BODY, hashlib.sha256).hexdigest()
    rotating = {"stripe-signature": f"t=1000,v1={'0' * 64},v1={digest}"}
    assert senders.is_authentic("stripe", "s", rotating, BODY, now=1000)


@pytest.mark.parametrize("header", ["", "t=,v1=", "t=²,v1=a", "nonsense", "t=1,t=2,v1=a", "v1=é"])
def test_malformed_stripe_headers_are_refused_not_fatal(header):
    assert not senders.is_authentic("stripe", "s", {"stripe-signature": header}, BODY)


@pytest.mark.parametrize(
    "body",
    [b"", b"\xff\xfe", b"[1]", b"null", b"[" * 200_000, b'{"id": 5, "type": {}}', b"a=1&b=2"],
)
def test_strange_bodies_are_simply_unidentified(body):
    assert senders.identify("stripe", {}, body) == (None, None)


def test_labels_are_made_safe_for_postgres():
    _, event_type = senders.identify("generic", {}, rb'{"type": "a\u0000b\ud800"}')
    assert event_type == "ab?"


def test_shopify_uses_the_id_that_differs_between_webhooks():
    headers = {"x-shopify-webhook-id": "w", "x-shopify-event-id": "e", "x-shopify-topic": "t"}
    assert senders.identify("shopify", headers, b"{}") == ("w", "t")
