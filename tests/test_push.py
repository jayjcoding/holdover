import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from holdover import push

# The worked example in RFC 8291, section 5.
BROWSER = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
OURS = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
SALT = "DGv6ra1nlYgDCS1FRnbzlw"
SEALED = (
    "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS"
    "6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qu"
    "lcy4a-fN"
)
NOT_ON_CURVE = base64.urlsafe_b64encode(b"\x04" + b"\x01" * 64).decode()


def test_encrypts_exactly_as_the_standard_says():
    ours = ec.derive_private_key(int.from_bytes(push.decode(OURS)), push.CURVE)
    message = b"When I grow up, I want to be a watermelon"
    sealed = push.encrypt(message, BROWSER, AUTH, ours, push.decode(SALT))
    assert push.encode(sealed) == SEALED


def test_authorization_is_signed_by_the_key_we_give_out():
    signer = push.Signer("secret")
    header = signer.authorization("https://fcm.googleapis.com/fcm/send/abc", "https://holdover.x")
    token = header.removeprefix("vapid t=").split(",")[0]
    signed, _, signature = token.rpartition(".")
    claims = json.loads(push.decode(signed.split(".")[1]))
    assert (claims["aud"], claims["sub"]) == ("https://fcm.googleapis.com", "https://holdover.x")
    raw = push.decode(signature)
    key = ec.EllipticCurvePublicKey.from_encoded_point(push.CURVE, push.decode(signer.public))
    key.verify(  # raises if it does not match
        encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:])),
        signed.encode(),
        ec.ECDSA(hashes.SHA256()),
    )
    assert push.Signer("secret").public == signer.public != push.Signer("other").public


@pytest.mark.parametrize(
    ("address", "known"),
    [("https://fcm.googleapis.com/fcm/send/abc", True),
     ("https://updates.push.services.mozilla.com/wpush/v2/abc", True),
     ("https://web.push.apple.com/abc", True),
     ("https://wns2-par02p.notify.windows.com/w/?token=abc", True),
     ("http://fcm.googleapis.com/abc", False),
     ("https://fcm.googleapis.com.evil.example/abc", False),
     ("https://evilpush.apple.com/abc", False),
     ("https://fcm.googleapis.com:8443/abc", False),
     ("https://me@fcm.googleapis.com/abc", False),
     ("https://169.254.169.254/latest", False), ("", False), ("https://[oops", False)],
)  # fmt: skip
def test_only_real_push_services(address, known):
    assert push.is_push_service(address) is known


def test_unusable_keys():
    assert push.is_usable(BROWSER, AUTH)
    for p256dh, auth in [("", ""), (BROWSER, "short"), (BROWSER[:-4], AUTH), ("é", AUTH),
                         (NOT_ON_CURVE, AUTH)]:  # fmt: skip
        assert not push.is_usable(p256dh, auth)
