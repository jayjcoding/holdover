"""Encrypts signing secrets at rest, and hashes the tokens we only need to recognise."""

import base64
import hashlib
import secrets

from cryptography.fernet import Fernet, InvalidToken


class Unreadable(Exception):
    """The secret was encrypted with a different APP_SECRET."""


class Vault:
    def __init__(self, app_secret: str):
        key = hashlib.sha256(b"holdover/signing-secrets/" + app_secret.encode()).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key))

    def lock(self, text: str) -> bytes:
        return self._fernet.encrypt(text.encode())

    def unlock(self, sealed: bytes) -> str:
        try:
            return self._fernet.decrypt(bytes(sealed)).decode()
        except InvalidToken as error:
            raise Unreadable from error


def new_token() -> str:
    return secrets.token_urlsafe(24)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
