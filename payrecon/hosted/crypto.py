"""Encryption at rest. One master secret (environment), one data key per tenant wrapped by it.

Every stored file, every stored output and every connector credential is a Fernet token under the tenant's
key (AES-128-CBC + HMAC-SHA256, per-message IV). Losing PAYRECON_SECRET loses all tenant data: back it up
with the database.
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


def _fernet_key(secret: str) -> bytes:
    """Any string works as the master secret; it is stretched to a 32-byte urlsafe key."""
    return base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())


class Keyring:
    def __init__(self, master_secret: str):
        if len(master_secret) < 16:
            raise ValueError("PAYRECON_SECRET must be at least 16 characters")
        self._master = Fernet(_fernet_key(master_secret))

    def new_tenant_key(self) -> bytes:
        """A fresh data key, returned wrapped; store the wrapped form only."""
        return self._master.encrypt(Fernet.generate_key())

    def tenant(self, wrapped: bytes) -> Fernet:
        try:
            return Fernet(self._master.decrypt(bytes(wrapped)))
        except InvalidToken:
            raise RuntimeError("tenant key cannot be unwrapped: PAYRECON_SECRET differs from the one that created it")


def encrypt(f: Fernet, data: bytes) -> bytes:
    return f.encrypt(data)


def decrypt(f: Fernet, token: bytes) -> bytes:
    return f.decrypt(bytes(token))
