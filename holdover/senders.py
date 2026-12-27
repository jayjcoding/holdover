"""What we know about each sender: how it signs, names and numbers its events."""

import base64
import hashlib
import hmac
import json
import time

STRIPE_TOLERANCE_S = 300  # the same window Stripe's own libraries use


def _hmac(secret: str, message: bytes) -> "hmac.HMAC":
    return hmac.new(secret.encode(), message, hashlib.sha256)


def sign(kind: str, secret: str, body: bytes, now: float | None = None) -> dict[str, str]:
    """The signature header this sender would attach to this body."""
    if kind == "stripe":
        stamp = int(time.time() if now is None else now)
        return {"stripe-signature": f"t={stamp},v1={_stripe_digest(secret, stamp, body)}"}
    if kind == "shopify":
        digest = base64.b64encode(_hmac(secret, body).digest()).decode()
        return {"x-shopify-hmac-sha256": digest}
    if kind == "github":
        return {"x-hub-signature-256": "sha256=" + _hmac(secret, body).hexdigest()}
    return {}


def _stripe_digest(secret: str, stamp: int, body: bytes) -> str:
    return _hmac(secret, f"{stamp}.".encode() + body).hexdigest()


def is_authentic(
    kind: str, secret: str, headers: dict[str, str], body: bytes, now: float | None = None
) -> bool:
    """Check the signature over the exact bytes received. Header names must be lower case."""
    if kind == "stripe":
        return _stripe_is_authentic(secret, headers.get("stripe-signature", ""), body, now)
    return all(
        hmac.compare_digest(expected.encode(), headers.get(name, "").encode())
        for name, expected in sign(kind, secret, body).items()
    )


def _stripe_is_authentic(secret: str, header: str, body: bytes, now: float | None) -> bool:
    parts = [part.strip().partition("=") for part in header.split(",")]
    stamps = [value for name, _, value in parts if name == "t"]
    # More than one v1 is normal while a secret is being rotated.
    digests = [value for name, _, value in parts if name == "v1"]
    if len(stamps) != 1 or not stamps[0].isascii() or not stamps[0].isdigit():
        return False
    stamp = int(stamps[0])
    if abs((time.time() if now is None else now) - stamp) > STRIPE_TOLERANCE_S:
        return False
    expected = _stripe_digest(secret, stamp, body).encode()
    return any(hmac.compare_digest(expected, digest.encode()) for digest in digests)


def identify(kind: str, headers: dict[str, str], body: bytes) -> tuple[str | None, str | None]:
    """The sender's own event ID and event type, where it gives them.

    The ID decides what counts as a duplicate, so it must stay the same when the sender
    retries and differ between events. We never fall back to hashing the body: two identical
    bodies can be two real events.
    """
    if kind == "github":
        return _label(headers.get("x-github-delivery")), _label(headers.get("x-github-event"))
    if kind == "shopify":
        # Not X-Shopify-Event-Id: every webhook caused by one merchant action shares that.
        return _label(headers.get("x-shopify-webhook-id")), _label(headers.get("x-shopify-topic"))
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return None, None
    if not isinstance(payload, dict):
        return None, None
    return _label(payload.get("id")) if kind == "stripe" else None, _label(payload.get("type"))


def _label(value: object) -> str | None:
    """A short string that Postgres will accept. Odd text must never cost us the event."""
    if not isinstance(value, str):
        return None
    return value.replace("\x00", "").encode("utf-8", "replace").decode()[:200] or None
