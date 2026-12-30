"""Notifications to a browser, even with our page closed.

The browser gives us an address at its maker's push service and a key that only it can read
with. We encrypt each message for that browser (RFC 8291) and sign the request (RFC 8292).
"""

import base64
import hashlib
import json
import os
import struct
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

# Anyone can post us an address, so accept only those of the real push services.
SERVICES = ("fcm.googleapis.com", "push.services.mozilla.com", "push.apple.com",
            "notify.windows.com")  # fmt: skip
CURVE = ec.SECP256R1()
CURVE_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
RECORD_SIZE = 4096
KEEP_FOR_S = 12 * 3600  # how long the service holds a message for a laptop that is shut


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_push_service(endpoint: str) -> bool:
    try:
        parts = urlsplit(endpoint)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return False
    known = any(host == service or host.endswith(f".{service}") for service in SERVICES)
    return parts.scheme == "https" and known and port in (None, 443) and not parts.username


def is_usable(p256dh: str, auth: str) -> bool:
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(CURVE, decode(p256dh))
        return len(decode(auth)) == 16
    except ValueError:
        return False


class Signer:
    """Proves to the push services that messages come from us. Made from APP_SECRET, so there
    is one thing to keep safe rather than two."""

    def __init__(self, app_secret: str):
        seed = hashlib.sha512(b"holdover/push/" + app_secret.encode()).digest()
        number = int.from_bytes(seed) % (CURVE_ORDER - 1) + 1
        self._key = ec.derive_private_key(number, CURVE)

    @property
    def public(self) -> str:
        return encode(_point(self._key.public_key()))

    def authorization(self, endpoint: str, contact: str) -> str:
        parts = urlsplit(endpoint)
        claims = {
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": int(time.time()) + 12 * 3600,
            "sub": contact,
        }
        words = [{"typ": "JWT", "alg": "ES256"}, claims]
        signed = ".".join(encode(json.dumps(part).encode()) for part in words)
        r, s = decode_dss_signature(self._key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
        token = f"{signed}.{encode(r.to_bytes(32) + s.to_bytes(32))}"
        return f"vapid t={token}, k={self.public}"


def encrypt(
    message: bytes,
    p256dh: str,
    auth: str,
    ours: ec.EllipticCurvePrivateKey | None = None,  # given only by the test
    salt: bytes | None = None,
) -> bytes:
    ours, salt = ours or ec.generate_private_key(CURVE), salt or os.urandom(16)
    theirs = ec.EllipticCurvePublicKey.from_encoded_point(CURVE, decode(p256dh))
    our_point, their_point = _point(ours.public_key()), _point(theirs)
    shared = ours.exchange(ec.ECDH(), theirs)
    secret = _derive(decode(auth), shared, b"WebPush: info\0" + their_point + our_point, 32)
    key = _derive(salt, secret, b"Content-Encoding: aes128gcm\0", 16)
    nonce = _derive(salt, secret, b"Content-Encoding: nonce\0", 12)
    header = salt + struct.pack("!IB", RECORD_SIZE, len(our_point)) + our_point
    return header + AESGCM(key).encrypt(nonce, message + b"\x02", None)  # 2 marks the last record


def _derive(salt: bytes, secret: bytes, info: bytes, length: int) -> bytes:
    return HKDF(hashes.SHA256(), length, salt, info).derive(secret)


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
