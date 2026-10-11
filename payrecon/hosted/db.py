"""Schema and connection. Postgres in production (DATABASE_URL), SQLite for development and tests.

Everything a tenant uploads or produces is a row in `blobs`, encrypted under the tenant's key (crypto.py).
Nothing is written to the local disk except a temporary folder for the duration of one engine call.
"""
from __future__ import annotations

import time

from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Integer, LargeBinary, MetaData, String, Table,
                        Text, UniqueConstraint, create_engine)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

metadata = MetaData()

tenants = Table(
    "tenants", metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String(200), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("data_key", LargeBinary, nullable=False),          # wrapped by the master secret
    Column("config_json", Text, nullable=False, default="{}"),  # tenant chart-of-accounts mapping
)

users = Table(
    "users", metadata,
    Column("id", Integer, primary_key=True),
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("email", String(320), nullable=False, unique=True),
    Column("password_hash", String(400), nullable=False),
    Column("role", String(20), nullable=False, default="owner"),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

sessions = Table(
    "sessions", metadata,
    Column("token", String(64), primary_key=True),
    Column("user_id", Integer, ForeignKey("users.id"), nullable=False, index=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
)

runs = Table(
    "runs", metadata,
    Column("id", String(40), primary_key=True),
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("period", String(7), nullable=False),
    Column("as_of", String(10), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", Integer, ForeignKey("users.id"), nullable=True),   # None: created by the scheduler
    Column("meta_json", Text, nullable=False),               # files, detections, stats, config snapshot
)

blobs = Table(
    "blobs", metadata,
    Column("id", Integer, primary_key=True),
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("run_id", String(40), ForeignKey("runs.id"), nullable=False, index=True),
    Column("name", String(200), nullable=False),
    Column("kind", String(10), nullable=False),              # input | output
    Column("size", Integer, nullable=False),
    Column("ciphertext", LargeBinary, nullable=False),
)

decisions = Table(
    "decisions", metadata,
    Column("run_id", String(40), ForeignKey("runs.id"), primary_key=True),
    Column("break_id", String(300), primary_key=True),
    Column("data_json", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("updated_by", Integer, ForeignKey("users.id"), nullable=False),
)

connectors = Table(
    "connectors", metadata,
    Column("tenant_id", Integer, ForeignKey("tenants.id"), primary_key=True),
    Column("psp", String(20), primary_key=True),
    Column("secret", LargeBinary, nullable=False),            # encrypted under the tenant key
    Column("settings_json", Text, nullable=False, default="{}"),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

schedules = Table(
    "schedules", metadata,
    Column("tenant_id", Integer, ForeignKey("tenants.id"), primary_key=True),
    Column("monthly_enabled", Boolean, nullable=False, default=False),
    Column("monthly_day", Integer, nullable=False, default=3),       # day of month for last month's draft
    Column("daily_enabled", Boolean, nullable=False, default=False),
    Column("last_monthly_period", String(7), nullable=True),
    Column("last_daily_date", String(10), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

alerts = Table(
    "alerts", metadata,
    Column("id", Integer, primary_key=True),
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("key", String(200), nullable=False),                     # dedupe within a tenant
    Column("kind", String(40), nullable=False),
    Column("message", Text, nullable=False),
    Column("run_id", String(40), nullable=True),
    Column("data_json", Text, nullable=False, default="{}"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("seen_at", DateTime(timezone=True), nullable=True),
)

tokens = Table(                                               # password resets and invitations (LEA-74/73)
    "tokens", metadata,
    Column("token_hash", String(64), primary_key=True),           # sha256 of the token in the link; the link is never stored
    Column("kind", String(10), nullable=False),                   # reset | invite
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("user_id", Integer, ForeignKey("users.id"), nullable=True),   # reset: the user; invite: who invited
    Column("email", String(320), nullable=False),
    Column("role", String(20), nullable=False, default="member"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("used_at", DateTime(timezone=True), nullable=True),
)

bookings = Table(                                             # entries posted to the ledger (LEA-69)
    "bookings", metadata,
    Column("run_id", String(40), ForeignKey("runs.id"), primary_key=True),
    Column("break_id", String(300), primary_key=True),
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("target", String(20), nullable=False),                 # exact
    Column("division", Integer, nullable=True),
    Column("entry_id", String(60), nullable=True),                # Exact's EntryID guid
    Column("entry_number", Integer, nullable=True),
    Column("booked_at", DateTime(timezone=True), nullable=False),
    Column("booked_by", Integer, ForeignKey("users.id"), nullable=False),
)

rules = Table(                                                # learned review rules (LEA-71)
    "rules", metadata,
    Column("tenant_id", Integer, ForeignKey("tenants.id"), primary_key=True),
    Column("rule_id", String(12), primary_key=True),
    Column("status", String(10), nullable=False, default="proposed"),  # proposed | active | rejected | disabled
    Column("data_json", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("updated_by", Integer, ForeignKey("users.id"), nullable=True),
)

closures = Table(                                             # closed periods (LEA-70)
    "closures", metadata,
    Column("tenant_id", Integer, ForeignKey("tenants.id"), primary_key=True),
    Column("period", String(7), primary_key=True),
    Column("run_id", String(40), ForeignKey("runs.id"), nullable=False),
    Column("closed_at", DateTime(timezone=True), nullable=False),
    Column("closed_by", Integer, ForeignKey("users.id"), nullable=False),
    Column("data_json", Text, nullable=False, default="{}"),      # proofs at closing, who, re-check result
)

totp = Table(                                                 # second factor per user (LEA-75)
    "totp", metadata,
    Column("user_id", Integer, ForeignKey("users.id"), primary_key=True),
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("secret", LargeBinary, nullable=False),               # encrypted under the tenant key
    Column("recovery_json", Text, nullable=False, default="[]"),  # sha256 of unused recovery codes
    Column("last_counter", Integer, nullable=True),              # replay protection
    Column("enabled_at", DateTime(timezone=True), nullable=True),  # NULL while the user is still setting up
)

policies = Table(                                             # workspace-wide settings that are not the chart of accounts
    "policies", metadata,
    Column("tenant_id", Integer, ForeignKey("tenants.id"), primary_key=True),
    Column("data_json", Text, nullable=False, default="{}"),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

jobs = Table(                                                 # background work (LEA-68)
    "jobs", metadata,
    Column("id", Integer, primary_key=True),
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("kind", String(20), nullable=False),                  # run | complete
    Column("status", String(10), nullable=False, index=True),    # queued | running | done | failed
    Column("payload", LargeBinary, nullable=False),              # encrypted under the tenant key
    Column("result_json", Text, nullable=False, default="{}"),
    Column("created_by", Integer, ForeignKey("users.id"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("attempts", Integer, nullable=False, default=0),
)

audit = Table(
    "audit", metadata,
    Column("id", Integer, primary_key=True),
    Column("tenant_id", Integer, ForeignKey("tenants.id"), nullable=False, index=True),
    Column("user_id", Integer, ForeignKey("users.id"), nullable=True),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("action", String(60), nullable=False),
    Column("details_json", Text, nullable=False, default="{}"),
    Column("ok", Boolean, nullable=False, default=True),
)


def connect(url: str, wait_seconds: int = 180) -> Engine:
    """Engine plus schema. Waits for the database: on a fresh deployment the web service can start before
    the managed Postgres accepts connections."""
    if url.startswith("postgres://"):                         # Render/Heroku style URL
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    if url.startswith("sqlite"):
        kw = {"connect_args": {"check_same_thread": False}}
        if url.endswith(":memory:") or url == "sqlite://":
            kw["poolclass"] = StaticPool
        engine = create_engine(url, **kw)
    else:
        engine = create_engine(url, pool_pre_ping=True)
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            metadata.create_all(engine)
            return engine
        except OperationalError as e:
            if time.monotonic() > deadline or url.startswith("sqlite"):
                raise
            print(f"database not ready ({str(e).splitlines()[0][:120]}); retrying", flush=True)
            time.sleep(5)
