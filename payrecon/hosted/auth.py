"""Passwords and sessions. scrypt from the standard library; opaque session tokens stored server-side."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, insert, select
from sqlalchemy.engine import Connection

from .db import sessions, users

SESSION_DAYS = 30
_N, _R, _P = 2 ** 14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        want = base64.b64decode(digest)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=_N, r=_R, p=_P, dklen=len(want))
        return hmac.compare_digest(got, want)
    except (ValueError, TypeError):
        return False


def password_ok(password: str) -> str | None:
    """Returns a message when the password is not acceptable."""
    if len(password) < 10:
        return "Use at least 10 characters."
    return None


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


ROLES = ("owner", "member")          # owner: everything; member: runs, review, downloads, alerts


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_session(conn: Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute(insert(sessions).values(token=token, user_id=user_id, created_at=now(),
                                         expires_at=now() + timedelta(days=SESSION_DAYS)))
    return token


def end_session(conn: Connection, token: str) -> None:
    conn.execute(delete(sessions).where(sessions.c.token == token))


def user_for_token(conn: Connection, token: str | None):
    if not token:
        return None
    row = conn.execute(select(sessions.c.user_id, sessions.c.expires_at).where(sessions.c.token == token)).first()
    if not row:
        return None
    exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    if exp < now():
        end_session(conn, token)
        return None
    return conn.execute(select(users).where(users.c.id == row.user_id)).first()


# ---------------------------------------------------------------- second factor (LEA-75)
TOTP_STEP, TOTP_DIGITS = 30, 6


def totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_code(secret: str, at: int | None = None, offset: int = 0) -> str:
    """RFC 6238, SHA-1, 30-second steps, 6 digits: what every authenticator app produces."""
    counter = int((time.time() if at is None else at) // TOTP_STEP) + offset
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** TOTP_DIGITS)
    return f"{code:0{TOTP_DIGITS}d}"


def totp_verify(secret: str, code: str, last_counter: int | None, at: int | None = None) -> int | None:
    """The matching counter when `code` is valid in a ±1 step window and newer than `last_counter` (no replay)."""
    code = (code or "").strip().replace(" ", "")
    now = int(time.time() if at is None else at)
    for offset in (0, -1, 1):
        counter = now // TOTP_STEP + offset
        if (last_counter is None or counter > last_counter) and hmac.compare_digest(totp_code(secret, now, offset), code):
            return counter
    return None


def otpauth_uri(secret: str, email: str, issuer: str = "payrecon") -> str:
    from urllib.parse import quote
    return f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def recovery_codes(n: int = 8) -> list[str]:
    return [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(n)]


class RateLimit:
    """Failed sign-ins per key (email, client address) in a sliding window; in memory, per web instance."""

    def __init__(self, limit: int = 5, window_seconds: int = 900):
        self.limit, self.window, self.hits = limit, window_seconds, {}

    def blocked(self, key: str, at: float | None = None) -> bool:
        now = time.time() if at is None else at
        q = self.hits.get(key)
        if not q:
            return False
        while q and q[0] < now - self.window:
            q.popleft()
        return len(q) >= self.limit

    def failed(self, key: str, at: float | None = None) -> None:
        self.hits.setdefault(key, deque()).append(time.time() if at is None else at)

    def clear(self, key: str) -> None:
        self.hits.pop(key, None)
