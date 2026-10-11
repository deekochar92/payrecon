"""Passwords and sessions. scrypt from the standard library; opaque session tokens stored server-side."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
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
