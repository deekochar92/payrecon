"""The hosted app (roadmap 6.1): one tenant per company, users with sessions, runs stored encrypted.

    PAYRECON_SECRET=... DATABASE_URL=postgres://... python -m payrecon serve --hosted
    (development: DATABASE_URL defaults to sqlite:///payrecon_hosted.db)

A run's inputs are decrypted into a temporary folder only for the duration of one engine call, the engine
runs, the outputs are encrypted back into the database, the folder is deleted. Downloads are regenerated the
same way, so the deterministic engine is the only source of every number shown or exported.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import secrets
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import delete, desc, insert, select, update
from sqlalchemy.exc import IntegrityError

from ..config import Config
from ..detect import KINDS, detect
from ..engine import reconcile
from ..export import write_xlsx
from ..load import load_files
from ..models import BREAK_LABELS
from ..report import ORDER, REPORT_CSS, render_html, render_proof, render_proof_data, to_json, write_entries
from ..review import CLASS_CHOICES, apply_decision, summary
from .. import periods as pe
from .. import rules as rl
from ..synth import generate
from ..web.app import TEMPLATES
from . import auth
from .crypto import Keyring, decrypt, encrypt
from .db import alerts, audit, blobs, bookings, closures, connectors, connect, decisions, policies, rules, runs, schedules, tenants, tokens, totp, users

SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
COOKIE = "payrecon_session"
MAX_UPLOAD = 25 * 1024 * 1024
STATIC_DOWNLOADS = ("report.html", "journal_entries.csv", "breaks.json", "breaks.xlsx")
REVIEWED_DOWNLOADS = ("reviewed.xlsx", "journal_entries_reviewed.csv", "journal_entries_confirmed.csv")


def _period(s: str) -> tuple[date, date]:
    y, m = map(int, s.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _last_month() -> str:
    t = date.today().replace(day=1)
    prev = (t.replace(year=t.year - 1, month=12) if t.month == 1 else t.replace(month=t.month - 1))
    return f"{prev:%Y-%m}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Store:
    """All database access, tenant-scoped. Every method takes the tenant explicitly: there is no global."""

    def __init__(self, database_url: str, secret: str):
        self.engine = connect(database_url)
        self.keys = Keyring(secret)

    # ---- tenants and users
    def signup(self, company: str, email: str, password: str):
        with self.engine.begin() as c:
            tid = c.execute(insert(tenants).values(name=company.strip()[:200], created_at=_now(),
                                                   data_key=self.keys.new_tenant_key(), config_json="{}")).inserted_primary_key[0]
            try:
                uid = c.execute(insert(users).values(tenant_id=tid, email=email, password_hash=auth.hash_password(password),
                                                     role="owner", created_at=_now())).inserted_primary_key[0]
            except IntegrityError:
                raise ValueError("an account with this email already exists")
            self._audit(c, tid, uid, "signup", {"company": company})
            return auth.new_session(c, uid)

    def check_password(self, email: str, password: str):
        """The user when email and password match, else None (a failed attempt is audited)."""
        with self.engine.begin() as c:
            u = c.execute(select(users).where(users.c.email == email)).first()
            if not u or u.role == "removed" or not auth.verify_password(password, u.password_hash):
                if u:
                    self._audit(c, u.tenant_id, u.id, "login_failed", {}, ok=False)
                return None
            return u

    def start_session(self, user, how: str = "password") -> str:
        with self.engine.begin() as c:
            self._audit(c, user.tenant_id, user.id, "login", {"how": how})
            return auth.new_session(c, user.id)

    def login(self, email: str, password: str) -> str | None:
        u = self.check_password(email, password)
        return self.start_session(u) if u else None

    # ---- second factor and sessions (LEA-75)
    def totp_row(self, user_id: int):
        with self.engine.begin() as c:
            return c.execute(select(totp).where(totp.c.user_id == user_id)).first()

    def totp_enabled(self, user_id: int) -> bool:
        row = self.totp_row(user_id)
        return bool(row and row.enabled_at)

    def totp_begin(self, user) -> str:
        """A fresh secret for setup (replaces an unfinished one; an enabled factor must be disabled first)."""
        secret = auth.totp_secret()
        with self.engine.begin() as c:
            row = c.execute(select(totp).where(totp.c.user_id == user.id)).first()
            if row and row.enabled_at:
                raise ValueError("two-factor authentication is already enabled; disable it first")
            c.execute(delete(totp).where(totp.c.user_id == user.id))
            c.execute(insert(totp).values(user_id=user.id, tenant_id=user.tenant_id,
                                          secret=encrypt(self._fernet(user.tenant_id), secret.encode()), recovery_json="[]"))
        return secret

    def totp_secret(self, user) -> str | None:
        row = self.totp_row(user.id)
        return decrypt(self._fernet(user.tenant_id), row.secret).decode() if row else None

    def totp_enable(self, user, code: str) -> list[str] | None:
        """Confirms setup with one valid code; returns the recovery codes (shown once) or None."""
        secret = self.totp_secret(user)
        if not secret:
            return None
        counter = auth.totp_verify(secret, code, None)
        if counter is None:
            return None
        codes = auth.recovery_codes()
        with self.engine.begin() as c:
            c.execute(update(totp).where(totp.c.user_id == user.id)
                      .values(enabled_at=_now(), last_counter=counter, recovery_json=json.dumps([auth.token_hash(x) for x in codes])))
            self._audit(c, user.tenant_id, user.id, "2fa_enabled", {})
        return codes

    def totp_check(self, user, code: str) -> bool:
        """A TOTP code or an unused recovery code."""
        row = self.totp_row(user.id)
        if not row or not row.enabled_at:
            return False
        secret = decrypt(self._fernet(user.tenant_id), row.secret).decode()
        counter = auth.totp_verify(secret, code, row.last_counter)
        with self.engine.begin() as c:
            if counter is not None:
                c.execute(update(totp).where(totp.c.user_id == user.id).values(last_counter=counter))
                return True
            hashes = json.loads(row.recovery_json)
            h = auth.token_hash((code or "").strip().lower())
            if h in hashes:
                hashes.remove(h)
                c.execute(update(totp).where(totp.c.user_id == user.id).values(recovery_json=json.dumps(hashes)))
                self._audit(c, user.tenant_id, user.id, "2fa_recovery_used", {"left": len(hashes)})
                return True
            self._audit(c, user.tenant_id, user.id, "2fa_failed", {}, ok=False)
        return False

    def totp_disable(self, user) -> None:
        with self.engine.begin() as c:
            c.execute(delete(totp).where(totp.c.user_id == user.id))
            self._audit(c, user.tenant_id, user.id, "2fa_disabled", {})

    def policy(self, tenant_id: int) -> dict:
        with self.engine.begin() as c:
            row = c.execute(select(policies.c.data_json).where(policies.c.tenant_id == tenant_id)).first()
        return json.loads(row.data_json) if row else {}

    def save_policy(self, tenant_id: int, user, data: dict) -> None:
        with self.engine.begin() as c:
            c.execute(delete(policies).where(policies.c.tenant_id == tenant_id))
            c.execute(insert(policies).values(tenant_id=tenant_id, data_json=json.dumps(data), updated_at=_now()))
            self._audit(c, tenant_id, user.id, "policy_saved", data)

    def sessions_of(self, user_id: int) -> list[dict]:
        with self.engine.begin() as c:
            rows = c.execute(select(auth.sessions.c.token, auth.sessions.c.created_at, auth.sessions.c.expires_at)
                             .where(auth.sessions.c.user_id == user_id).order_by(desc(auth.sessions.c.created_at))).all()
        return [dict(r._mapping) for r in rows]

    def end_other_sessions(self, user, keep: str) -> int:
        with self.engine.begin() as c:
            n = c.execute(delete(auth.sessions).where(auth.sessions.c.user_id == user.id, auth.sessions.c.token != keep)).rowcount
            self._audit(c, user.tenant_id, user.id, "sessions_ended", {"count": n})
        return n

    def logout(self, token: str, user) -> None:
        with self.engine.begin() as c:
            auth.end_session(c, token)
            self._audit(c, user.tenant_id, user.id, "logout", {})

    def user(self, token: str | None):
        with self.engine.begin() as c:
            return auth.user_for_token(c, token)

    def user_by_id(self, user_id: int):
        with self.engine.begin() as c:
            return c.execute(select(users).where(users.c.id == user_id)).first()

    def tenant(self, tenant_id: int):
        with self.engine.begin() as c:
            return c.execute(select(tenants).where(tenants.c.id == tenant_id)).first()

    def owner_id(self, tenant_id: int) -> int:
        """The workspace's first user: the scheduler acts in that name (runs.created_by is NOT NULL on live databases)."""
        with self.engine.begin() as c:
            return c.execute(select(users.c.id).where(users.c.tenant_id == tenant_id, users.c.role != "removed")
                             .order_by(users.c.role != "owner", users.c.id)).scalars().first()

    # ---- password reset, invitations, members (LEA-74 / LEA-73)
    RESET_HOURS, INVITE_DAYS = 2, 7

    def _issue_token(self, c, kind: str, tenant_id: int, user_id: int | None, email: str, role: str, ttl: timedelta) -> str:
        tok = auth.new_token()
        c.execute(insert(tokens).values(token_hash=auth.token_hash(tok), kind=kind, tenant_id=tenant_id, user_id=user_id,
                                        email=email, role=role, created_at=_now(), expires_at=_now() + ttl))
        return tok

    def _take_token(self, c, kind: str, tok: str, consume: bool):
        """The token row if it is of `kind`, unexpired and unused; marks it used when `consume`."""
        row = c.execute(select(tokens).where(tokens.c.token_hash == auth.token_hash(tok), tokens.c.kind == kind)).first()
        if not row or row.used_at is not None:
            return None
        exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
        if exp < _now():
            return None
        if consume:
            c.execute(update(tokens).where(tokens.c.token_hash == row.token_hash).values(used_at=_now()))
        return row

    def request_reset(self, email: str) -> str | None:
        """A reset token for the account, or None when there is no such account (the page says the same either way)."""
        with self.engine.begin() as c:
            u = c.execute(select(users).where(users.c.email == email)).first()
            if not u:
                return None
            self._audit(c, u.tenant_id, u.id, "reset_requested", {})
            return self._issue_token(c, "reset", u.tenant_id, u.id, email, u.role, timedelta(hours=self.RESET_HOURS))

    def reset_password(self, tok: str, password: str) -> str | None:
        """Sets the password, signs the user out everywhere, returns a fresh session token; None when the link is bad."""
        with self.engine.begin() as c:
            row = self._take_token(c, "reset", tok, consume=True)
            if not row:
                return None
            c.execute(update(users).where(users.c.id == row.user_id).values(password_hash=auth.hash_password(password)))
            c.execute(delete(auth.sessions).where(auth.sessions.c.user_id == row.user_id))
            self._audit(c, row.tenant_id, row.user_id, "password_reset", {})
            return auth.new_session(c, row.user_id)

    def invite(self, tenant_id: int, by_user, email: str, role: str) -> str:
        if role not in auth.ROLES:
            raise ValueError("unknown role")
        with self.engine.begin() as c:
            if c.execute(select(users.c.id).where(users.c.email == email)).first():
                raise ValueError("that email already has an account")
            self._audit(c, tenant_id, by_user.id, "invited", {"email": email, "role": role})
            return self._issue_token(c, "invite", tenant_id, by_user.id, email, role, timedelta(days=self.INVITE_DAYS))

    def invitation(self, tok: str) -> dict | None:
        with self.engine.begin() as c:
            row = self._take_token(c, "invite", tok, consume=False)
            if not row:
                return None
            t = c.execute(select(tenants.c.name).where(tenants.c.id == row.tenant_id)).scalar_one()
            by = c.execute(select(users.c.email).where(users.c.id == row.user_id)).scalar() or ""
            return {"email": row.email, "role": row.role, "company": t, "by": by}

    def accept_invite(self, tok: str, password: str) -> str | None:
        with self.engine.begin() as c:
            row = self._take_token(c, "invite", tok, consume=True)
            if not row:
                return None
            try:
                uid = c.execute(insert(users).values(tenant_id=row.tenant_id, email=row.email, role=row.role,
                                                     password_hash=auth.hash_password(password), created_at=_now())).inserted_primary_key[0]
            except IntegrityError:
                raise ValueError("that email already has an account")
            self._audit(c, row.tenant_id, uid, "invite_accepted", {"role": row.role})
            return auth.new_session(c, uid)

    def members(self, tenant_id: int) -> list[dict]:
        with self.engine.begin() as c:
            rows = c.execute(select(users.c.id, users.c.email, users.c.role, users.c.created_at)
                             .where(users.c.tenant_id == tenant_id, users.c.role != "removed").order_by(users.c.id)).all()
            pending = c.execute(select(tokens.c.email, tokens.c.role, tokens.c.expires_at)
                                .where(tokens.c.tenant_id == tenant_id, tokens.c.kind == "invite",
                                       tokens.c.used_at.is_(None), tokens.c.expires_at > _now())
                                .order_by(tokens.c.created_at)).all()
        return ([dict(r._mapping) for r in rows]
                + [{"id": None, "email": r.email, "role": r.role, "pending": True, "expires_at": r.expires_at} for r in pending])

    def set_member(self, tenant_id: int, by_user, user_id: int, role: str | None = None, remove: bool = False) -> None:
        """Change a member's role or remove them. The last owner can neither be demoted nor removed."""
        with self.engine.begin() as c:
            target = c.execute(select(users).where(users.c.id == user_id, users.c.tenant_id == tenant_id)).first()
            if not target:
                raise ValueError("no such member")
            owners = c.execute(select(users.c.id).where(users.c.tenant_id == tenant_id, users.c.role == "owner")).all()
            if target.role == "owner" and len(owners) == 1 and (remove or role != "owner"):
                raise ValueError("the workspace needs at least one owner")
            if remove:
                c.execute(delete(auth.sessions).where(auth.sessions.c.user_id == user_id))
                c.execute(update(users).where(users.c.id == user_id)
                          .values(email=f"removed-{user_id}@{secrets.token_hex(4)}.invalid", password_hash="!", role="removed"))
                self._audit(c, tenant_id, by_user.id, "member_removed", {"email": target.email})
            else:
                if role not in auth.ROLES:
                    raise ValueError("unknown role")
                c.execute(update(users).where(users.c.id == user_id).values(role=role))
                self._audit(c, tenant_id, by_user.id, "role_changed", {"email": target.email, "role": role})

    def emails(self, tenant_id: int) -> list[str]:
        with self.engine.begin() as c:
            return [r.email for r in c.execute(select(users.c.email).where(users.c.tenant_id == tenant_id,
                                                                            users.c.role != "removed")).all()]

    def config(self, tenant_id: int) -> Config:
        return Config.from_dict(json.loads(self.tenant(tenant_id).config_json))

    def save_config(self, tenant_id: int, user_id: int, data: dict) -> None:
        with self.engine.begin() as c:
            c.execute(update(tenants).where(tenants.c.id == tenant_id).values(config_json=json.dumps(data)))
            self._audit(c, tenant_id, user_id, "config_saved", {"keys": sorted(data)})

    # ---- audit
    def _audit(self, c, tenant_id: int, user_id: int | None, action: str, details: dict, ok: bool = True) -> None:
        c.execute(insert(audit).values(tenant_id=tenant_id, user_id=user_id, at=_now(), action=action,
                                       details_json=json.dumps(details, default=str), ok=ok))

    def log(self, tenant_id: int, user_id: int | None, action: str, details: dict, ok: bool = True) -> None:
        with self.engine.begin() as c:
            self._audit(c, tenant_id, user_id, action, details, ok)

    def audit_entries(self, tenant_id: int, limit: int = 200) -> list[dict]:
        with self.engine.begin() as c:
            rows = c.execute(select(audit, users.c.email).join(users, users.c.id == audit.c.user_id, isouter=True)
                             .where(audit.c.tenant_id == tenant_id).order_by(desc(audit.c.id)).limit(limit)).all()
        return [{"at": r.at, "who": r.email or "", "action": r.action, "details": json.loads(r.details_json), "ok": r.ok}
                for r in rows]

    # ---- blobs
    def _fernet(self, tenant_id: int):
        return self.keys.tenant(self.tenant(tenant_id).data_key)

    def put_blob(self, c, tenant_id: int, run_id: str, name: str, kind: str, data: bytes, f=None) -> None:
        f = f or self._fernet(tenant_id)
        c.execute(insert(blobs).values(tenant_id=tenant_id, run_id=run_id, name=name, kind=kind, size=len(data),
                                       ciphertext=encrypt(f, data)))

    def get_blob(self, tenant_id: int, run_id: str, name: str) -> bytes | None:
        with self.engine.begin() as c:
            row = c.execute(select(blobs.c.ciphertext).where(blobs.c.tenant_id == tenant_id, blobs.c.run_id == run_id,
                                                              blobs.c.name == name)).first()
        return decrypt(self._fernet(tenant_id), row.ciphertext) if row else None

    def inputs(self, tenant_id: int, run_id: str) -> list[tuple[str, bytes]]:
        f = self._fernet(tenant_id)
        with self.engine.begin() as c:
            rows = c.execute(select(blobs.c.name, blobs.c.ciphertext).where(blobs.c.tenant_id == tenant_id,
                                                                            blobs.c.run_id == run_id,
                                                                            blobs.c.kind == "input")
                             .order_by(blobs.c.id)).all()
        return [(r.name, decrypt(f, r.ciphertext)) for r in rows]

    # ---- runs
    def create_run(self, tenant_id: int, user_id: int, period: str, as_of: str, files: list[tuple[str, bytes]],
                   extra_meta: dict | None = None) -> dict:
        """Reconcile uploaded files for a tenant and store inputs, outputs and metadata. Raises ValueError
        with the detection table when the files cannot be loaded."""
        cfg = self.config(tenant_id)
        run_id = f"{date.today():%Y%m%d}-{secrets.token_hex(3)}"
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for name, data in files:
                p = Path(d) / name
                p.write_bytes(data)
                paths.append(p)
            ds, dets = load_files(paths, cfg)
            start, end = _period(period)
            res = reconcile(ds, start, end, date.fromisoformat(as_of), cfg)
        meta = {"id": run_id, "period": period, "as_of": as_of, "config": "tenant",
                "created": date.today().isoformat(),
                "files": [{"name": Path(p).name, "kind": d.kind, "label": d.label, "evidence": d.evidence}
                          for p, d in dets.items()],
                "stats": res.stats, "config_snapshot": cfg.to_dict(), **(extra_meta or {})}
        f = self._fernet(tenant_id)
        with self.engine.begin() as c:
            c.execute(insert(runs).values(id=run_id, tenant_id=tenant_id, period=period, as_of=as_of,
                                          created_at=_now(), created_by=user_id, meta_json=json.dumps(meta, default=str)))
            for name, data in files:
                self.put_blob(c, tenant_id, run_id, name, "input", data, f)
            self.put_blob(c, tenant_id, run_id, "breaks.json", "output",
                          json.dumps(to_json(res), indent=2, default=str).encode(), f)
            self.put_blob(c, tenant_id, run_id, "proof.html", "output", render_proof(res).encode(), f)
            self._audit(c, tenant_id, user_id, "run_created",
                        {"run": run_id, "period": period, "files": [x["kind"] for x in meta["files"]], "stats": res.stats})
        self.apply_rules(tenant_id, run_id, to_json(res)["breaks"])
        return meta

    def run_meta(self, tenant_id: int, run_id: str) -> dict:
        with self.engine.begin() as c:
            row = c.execute(select(runs.c.meta_json).where(runs.c.tenant_id == tenant_id, runs.c.id == run_id)).first()
        if not row:
            raise HTTPException(404, "no such run")
        return json.loads(row.meta_json)

    def list_runs(self, tenant_id: int, limit: int = 50) -> list[dict]:
        with self.engine.begin() as c:
            rows = c.execute(select(runs.c.meta_json).where(runs.c.tenant_id == tenant_id)
                             .order_by(desc(runs.c.created_at), desc(runs.c.id)).limit(limit)).all()
        return [json.loads(r.meta_json) for r in rows]

    def result_of(self, tenant_id: int, run_id: str):
        """Re-run the deterministic engine from the stored inputs."""
        meta = self.run_meta(tenant_id, run_id)
        cfg = Config.from_dict(meta.get("config_snapshot") or {})
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for name, data in self.inputs(tenant_id, run_id):
                p = Path(d) / name
                p.write_bytes(data)
                paths.append(p)
            ds, _ = load_files(paths, cfg)
        start, end = _period(meta["period"])
        return reconcile(ds, start, end, date.fromisoformat(meta["as_of"]), cfg), cfg

    # ---- decisions
    def decisions(self, run_id: str) -> dict:
        with self.engine.begin() as c:
            rows = c.execute(select(decisions.c.break_id, decisions.c.data_json).where(decisions.c.run_id == run_id)).all()
        return {r.break_id: json.loads(r.data_json) for r in rows}

    def decide(self, tenant_id: int, user_id: int, run_id: str, break_id: str, action: str, new_class: str,
               comment: str, valid_ids: set[str]) -> dict:
        current = self.decisions(run_id)
        d = apply_decision(current, break_id, action, new_class, comment, valid_ids)
        with self.engine.begin() as c:
            c.execute(delete(decisions).where(decisions.c.run_id == run_id, decisions.c.break_id == break_id))
            c.execute(insert(decisions).values(run_id=run_id, break_id=break_id, data_json=json.dumps(d),
                                               updated_at=_now(), updated_by=user_id))
            self._audit(c, tenant_id, user_id, "decision", {"run": run_id, "break": break_id, "action": action,
                                                            "new_class": new_class or None, "comment": bool(comment.strip())})
        return d

    # ---- months in context and closing (LEA-56 / LEA-70)
    def run_json(self, tenant_id: int, run_id: str) -> dict | None:
        blob = self.get_blob(tenant_id, run_id, "breaks.json")
        if not blob:
            return None
        doc = json.loads(blob)
        return {"breaks": doc["breaks"], "proofs": doc.get("proofs", []), "arrived_payouts": doc.get("arrived_payouts", []),
                "decisions": self.decisions(run_id)}

    def previous_run(self, tenant_id: int, period: str) -> dict | None:
        """Last month's run: the closed one if the period is closed, else the newest completed run for it."""
        prev = pe.previous_period(period)
        cl = self.closure(tenant_id, prev)
        if cl:
            return self.run_meta(tenant_id, cl["run_id"])
        for meta in self.list_runs(tenant_id, limit=500):
            if meta["period"] == prev and not meta.get("draft"):
                return meta
        return None

    def closure(self, tenant_id: int, period: str) -> dict | None:
        with self.engine.begin() as c:
            row = c.execute(select(closures, users.c.email).join(users, users.c.id == closures.c.closed_by, isouter=True)
                            .where(closures.c.tenant_id == tenant_id, closures.c.period == period)).first()
        return {**dict(row._mapping), "data": json.loads(row.data_json)} if row else None

    def closures(self, tenant_id: int) -> dict:
        with self.engine.begin() as c:
            rows = c.execute(select(closures.c.period, closures.c.run_id).where(closures.c.tenant_id == tenant_id)).all()
        return {r.run_id: r.period for r in rows}

    def close_period(self, tenant_id: int, user, run_id: str) -> dict:
        meta = self.run_meta(tenant_id, run_id)
        if meta.get("draft"):
            raise ValueError("a draft cannot be closed")
        if self.closure(tenant_id, meta["period"]):
            raise ValueError(f"period {meta['period']} is already closed")
        doc = self.run_json(tenant_id, run_id)
        ok, n = pe.can_close(doc["breaks"], doc["decisions"])
        if not ok:
            raise ValueError(f"{n} break(s) still need a decision before the period can be closed")
        data = {"proofs": doc["proofs"], "breaks": len(doc["breaks"]), "booked": len(self.bookings(tenant_id, run_id))}
        with self.engine.begin() as c:
            c.execute(insert(closures).values(tenant_id=tenant_id, period=meta["period"], run_id=run_id, closed_at=_now(),
                                              closed_by=user.id, data_json=json.dumps(data, default=str)))
            self._audit(c, tenant_id, user.id, "period_closed", {"period": meta["period"], "run": run_id})
        return meta

    def reopen_period(self, tenant_id: int, user, period: str) -> None:
        with self.engine.begin() as c:
            if not c.execute(delete(closures).where(closures.c.tenant_id == tenant_id, closures.c.period == period)).rowcount:
                raise ValueError("that period is not closed")
            self._audit(c, tenant_id, user.id, "period_reopened", {"period": period})

    def recheck(self, tenant_id: int, run_id: str, ledger: tuple[str, bytes]) -> list[dict]:
        """The proof again with a freshly read ledger in place of the stored one (after booking): proofs only, nothing stored."""
        meta = self.run_meta(tenant_id, run_id)
        cfg = Config.from_dict(meta.get("config_snapshot") or {})
        kinds = {f["name"]: f["kind"] for f in meta["files"]}
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for name, data in self.inputs(tenant_id, run_id):
                if kinds.get(name, "").startswith("exact") or kinds.get(name) == "ledger_csv":
                    continue
                p = Path(d) / name
                p.write_bytes(data)
                paths.append(p)
            p = Path(d) / ledger[0]
            p.write_bytes(ledger[1])
            paths.append(p)
            ds, _ = load_files(paths, cfg)
            start, end = _period(meta["period"])
            res = reconcile(ds, start, end, date.fromisoformat(meta["as_of"]), cfg)
        return [p.__dict__ for p in res.proofs]

    # ---- rule learning (LEA-71)
    def history(self, tenant_id: int, limit: int = 24) -> list[tuple[str, list[dict], dict]]:
        """(run id, breaks, decisions) of the tenant's completed runs, newest first. Drafts have no breaks."""
        out = []
        for meta in self.list_runs(tenant_id, limit=limit):
            if meta.get("draft"):
                continue
            blob = self.get_blob(tenant_id, meta["id"], "breaks.json")
            if blob:
                out.append((meta["id"], json.loads(blob)["breaks"], self.decisions(meta["id"])))
        return out

    def rules(self, tenant_id: int, status: str | None = None) -> list[dict]:
        q = select(rules).where(rules.c.tenant_id == tenant_id)
        if status:
            q = q.where(rules.c.status == status)
        with self.engine.begin() as c:
            rows = c.execute(q.order_by(rules.c.created_at)).all()
        return [{**json.loads(r.data_json), "status": r.status, "created_at": r.created_at, "updated_at": r.updated_at} for r in rows]

    def refresh_proposals(self, tenant_id: int) -> int:
        """Propose new rules from the decisions so far; existing rules (any status) are not re-proposed."""
        hist = [(b, d) for _, b, d in self.history(tenant_id)]
        existing = {r["id"] for r in self.rules(tenant_id)}
        new = rl.propose(hist, existing=existing)
        with self.engine.begin() as c:
            for r in new:
                r["replay"] = rl.replay(r, hist)
                c.execute(insert(rules).values(tenant_id=tenant_id, rule_id=r["id"], status="proposed", data_json=json.dumps(r),
                                               created_at=_now(), updated_at=_now()))
        return len(new)

    def set_rule(self, tenant_id: int, user, rule_id: str, status: str) -> dict:
        if status not in ("active", "rejected", "disabled"):
            raise ValueError("unknown rule status")
        with self.engine.begin() as c:
            row = c.execute(select(rules).where(rules.c.tenant_id == tenant_id, rules.c.rule_id == rule_id)).first()
            if not row:
                raise ValueError("no such rule")
            c.execute(update(rules).where(rules.c.tenant_id == tenant_id, rules.c.rule_id == rule_id)
                      .values(status=status, updated_at=_now(), updated_by=user.id))
            self._audit(c, tenant_id, user.id, f"rule_{status}", {"rule": rule_id})
        return json.loads(row.data_json)

    def apply_rules(self, tenant_id: int, run_id: str, breaks: list[dict]) -> int:
        active = self.rules(tenant_id, "active")
        if not active:
            return 0
        made = rl.apply(active, breaks, self.decisions(run_id), _now().isoformat(timespec="seconds"))
        if not made:
            return 0
        by = self.owner_id(tenant_id)
        with self.engine.begin() as c:
            for bid, d in made.items():
                c.execute(delete(decisions).where(decisions.c.run_id == run_id, decisions.c.break_id == bid))
                c.execute(insert(decisions).values(run_id=run_id, break_id=bid, data_json=json.dumps(d), updated_at=_now(), updated_by=by))
            self._audit(c, tenant_id, None, "rules_applied", {"run": run_id, "decisions": len(made),
                                                               "rules": sorted({d["rule"] for d in made.values()})})
        return len(made)

    # ---- deletion (LEA-55)
    def delete_run(self, tenant_id: int, user, run_id: str) -> dict:
        """Removes a run with its inputs, outputs, decisions and alerts. A run with entries booked in the ledger is
        kept: its booking record is the only trace of what was posted."""
        meta = self.run_meta(tenant_id, run_id)
        with self.engine.begin() as c:
            if c.execute(select(bookings.c.break_id).where(bookings.c.run_id == run_id)).first():
                raise ValueError("this run has entries booked in Exact Online; it stays as the record of those postings")
            c.execute(delete(blobs).where(blobs.c.tenant_id == tenant_id, blobs.c.run_id == run_id))
            c.execute(delete(decisions).where(decisions.c.run_id == run_id))
            c.execute(delete(alerts).where(alerts.c.tenant_id == tenant_id, alerts.c.run_id == run_id))
            c.execute(delete(runs).where(runs.c.tenant_id == tenant_id, runs.c.id == run_id))
            self._audit(c, tenant_id, user.id, "run_deleted", {"run": run_id, "period": meta.get("period")})
        return meta

    def delete_workspace(self, tenant_id: int, user) -> None:
        """Destroys the tenant: every row of its data, its users and sessions, and the data key itself, so that
        a backup taken before this moment is unreadable for this tenant. The audit log keeps a final entry."""
        with self.engine.begin() as c:
            run_ids = [r.id for r in c.execute(select(runs.c.id).where(runs.c.tenant_id == tenant_id)).all()]
            user_ids = [r.id for r in c.execute(select(users.c.id).where(users.c.tenant_id == tenant_id)).all()]
            n_blobs = c.execute(select(blobs.c.id).where(blobs.c.tenant_id == tenant_id)).all()
            c.execute(delete(blobs).where(blobs.c.tenant_id == tenant_id))
            if run_ids:
                c.execute(delete(decisions).where(decisions.c.run_id.in_(run_ids)))
            c.execute(delete(bookings).where(bookings.c.tenant_id == tenant_id))
            c.execute(delete(alerts).where(alerts.c.tenant_id == tenant_id))
            c.execute(delete(runs).where(runs.c.tenant_id == tenant_id))
            c.execute(delete(schedules).where(schedules.c.tenant_id == tenant_id))
            c.execute(delete(connectors).where(connectors.c.tenant_id == tenant_id))
            c.execute(delete(tokens).where(tokens.c.tenant_id == tenant_id))
            if user_ids:
                c.execute(delete(auth.sessions).where(auth.sessions.c.user_id.in_(user_ids)))
            self._audit(c, tenant_id, user.id, "workspace_deleted",
                        {"runs": len(run_ids), "blobs": len(n_blobs), "users": len(user_ids), "by": user.email})
            c.execute(update(audit).where(audit.c.tenant_id == tenant_id).values(user_id=None))
            c.execute(delete(users).where(users.c.tenant_id == tenant_id))
            c.execute(update(tenants).where(tenants.c.id == tenant_id)
                      .values(name="deleted workspace", config_json="{}", data_key=secrets.token_bytes(32)))

    # ---- bookings (LEA-69)
    def bookings(self, tenant_id: int, run_id: str) -> dict:
        with self.engine.begin() as c:
            rows = c.execute(select(bookings).where(bookings.c.tenant_id == tenant_id, bookings.c.run_id == run_id)).all()
        return {r.break_id: dict(r._mapping) for r in rows}

    def record_booking(self, tenant_id: int, user_id: int, run_id: str, break_id: str, target: str, division, result: dict) -> None:
        with self.engine.begin() as c:
            c.execute(insert(bookings).values(run_id=run_id, break_id=break_id, tenant_id=tenant_id, target=target,
                                              division=division, entry_id=str(result.get("entry_id") or "") or None,
                                              entry_number=result.get("entry_number"), booked_at=_now(), booked_by=user_id))
            self._audit(c, tenant_id, user_id, "booked", {"run": run_id, "break": break_id, "target": target,
                                                          "entry_number": result.get("entry_number"), "entry_id": result.get("entry_id")})

    # ---- schedules and alerts (roadmap 6.6)
    def schedule(self, tenant_id: int) -> dict:
        with self.engine.begin() as c:
            row = c.execute(select(schedules).where(schedules.c.tenant_id == tenant_id)).first()
        if not row:
            return {"monthly_enabled": False, "monthly_day": 3, "daily_enabled": False,
                    "last_monthly_period": None, "last_daily_date": None}
        return dict(row._mapping)

    def save_schedule(self, tenant_id: int, user_id: int, monthly_enabled: bool, monthly_day: int, daily_enabled: bool) -> None:
        cur = self.schedule(tenant_id)
        with self.engine.begin() as c:
            c.execute(delete(schedules).where(schedules.c.tenant_id == tenant_id))
            c.execute(insert(schedules).values(tenant_id=tenant_id, monthly_enabled=monthly_enabled,
                                               monthly_day=max(1, min(28, monthly_day)), daily_enabled=daily_enabled,
                                               last_monthly_period=cur["last_monthly_period"],
                                               last_daily_date=cur["last_daily_date"], updated_at=_now()))
            self._audit(c, tenant_id, user_id, "schedule_saved",
                        {"monthly": monthly_enabled, "day": monthly_day, "daily": daily_enabled})

    def schedules_due(self, today: date) -> list[dict]:
        """Tenants whose monthly draft or daily check has not run yet for this period / day."""
        from .schedule import previous_month
        period = f"{previous_month(today)[0]:%Y-%m}"
        with self.engine.begin() as c:
            rows = c.execute(select(schedules)).all()
        out = []
        for r in rows:
            monthly = r.monthly_enabled and today.day >= r.monthly_day and r.last_monthly_period != period
            daily = r.daily_enabled and r.last_daily_date != today.isoformat()
            if monthly or daily:
                out.append({"tenant_id": r.tenant_id, "monthly_due": bool(monthly), "daily_due": bool(daily)})
        return out

    def mark_schedule(self, tenant_id: int, monthly_period: str | None = None, daily_date: str | None = None) -> None:
        values = {k: v for k, v in (("last_monthly_period", monthly_period), ("last_daily_date", daily_date)) if v}
        with self.engine.begin() as c:
            c.execute(update(schedules).where(schedules.c.tenant_id == tenant_id).values(**values))

    def add_alert(self, tenant_id: int, a: dict) -> bool:
        """Insert unless the key was already raised for this tenant. Returns True when new."""
        with self.engine.begin() as c:
            if c.execute(select(alerts.c.id).where(alerts.c.tenant_id == tenant_id, alerts.c.key == a["key"])).first():
                return False
            c.execute(insert(alerts).values(tenant_id=tenant_id, key=a["key"], kind=a["kind"], message=a["message"],
                                            run_id=a.get("run_id"), data_json=json.dumps(a.get("data", {})),
                                            created_at=_now()))
            self._audit(c, tenant_id, None, "alert", {"kind": a["kind"], "key": a["key"]})
        return True

    def alerts(self, tenant_id: int, unseen_only: bool = True, limit: int = 50) -> list[dict]:
        q = select(alerts).where(alerts.c.tenant_id == tenant_id)
        if unseen_only:
            q = q.where(alerts.c.seen_at.is_(None))
        with self.engine.begin() as c:
            rows = c.execute(q.order_by(desc(alerts.c.id)).limit(limit)).all()
        return [dict(r._mapping) for r in rows]

    def mark_alert_seen(self, tenant_id: int, alert_id: int) -> None:
        with self.engine.begin() as c:
            c.execute(update(alerts).where(alerts.c.tenant_id == tenant_id, alerts.c.id == alert_id).values(seen_at=_now()))

    def complete_draft(self, tenant_id: int, user_id: int, draft_id: str, files: list[tuple[str, bytes]], as_of: str) -> dict:
        """The real run: the draft's stored Stripe report plus the uploaded bank statement and ledger."""
        draft = self.run_meta(tenant_id, draft_id)
        if not draft.get("draft"):
            raise ValueError("that run is not a draft")
        inputs = self.inputs(tenant_id, draft_id) + files
        meta = self.create_run(tenant_id, user_id, draft["period"], as_of, inputs, {"completed_from": draft_id})
        draft["completed_by"] = meta["id"]
        with self.engine.begin() as c:
            c.execute(update(runs).where(runs.c.id == draft_id).values(meta_json=json.dumps(draft, default=str)))
            c.execute(update(alerts).where(alerts.c.tenant_id == tenant_id, alerts.c.run_id == draft_id).values(seen_at=_now()))
        return meta

    # ---- connectors
    def set_connector(self, tenant_id: int, user_id: int | None, psp: str, secret: str | None, settings: dict,
                      audit: bool = True) -> None:
        with self.engine.begin() as c:
            c.execute(delete(connectors).where(connectors.c.tenant_id == tenant_id, connectors.c.psp == psp))
            if secret:
                c.execute(insert(connectors).values(tenant_id=tenant_id, psp=psp, updated_at=_now(),
                                                    secret=encrypt(self._fernet(tenant_id), secret.encode()),
                                                    settings_json=json.dumps(settings)))
            if audit:
                self._audit(c, tenant_id, user_id, "connector_saved" if secret else "connector_removed", {"psp": psp})

    def connector_tenants(self, psp: str) -> list[int]:
        """Every tenant with this connector, for work the scheduler does whether or not a schedule is switched on."""
        with self.engine.begin() as c:
            return [r.tenant_id for r in c.execute(select(connectors.c.tenant_id).where(connectors.c.psp == psp)).all()]

    def connector(self, tenant_id: int, psp: str) -> tuple[str, dict] | None:
        with self.engine.begin() as c:
            row = c.execute(select(connectors).where(connectors.c.tenant_id == tenant_id, connectors.c.psp == psp)).first()
        if not row:
            return None
        return decrypt(self._fernet(tenant_id), row.secret).decode(), json.loads(row.settings_json)


def create_hosted_app(database_url: str | None = None, secret: str | None = None, scheduler: bool = False,
                      mailer=None, worker: bool = False) -> FastAPI:
    database_url = database_url or os.environ.get("DATABASE_URL", "sqlite:///payrecon_hosted.db")
    secret = secret or os.environ.get("PAYRECON_SECRET") or ""
    if not secret:
        raise RuntimeError("PAYRECON_SECRET is not set (any long random string; it encrypts every tenant's data)")
    store = Store(database_url, secret)
    from .mail import Mailer, alerts_text, invite_text, public_url, reset_text
    mailer = mailer or Mailer()
    store.mailer = mailer
    limiter = auth.RateLimit()
    store.limiter = limiter
    app = FastAPI(title="payrecon", docs_url=None, redoc_url=None)
    app.state.store, app.state.mailer = store, mailer
    from . import jobs as jq
    store.performers, store.worker_running = {}, False
    if scheduler:
        from .schedule import start_scheduler
        app.state.scheduler = start_scheduler(store)
    if worker:
        app.state.worker = jq.start_worker(store)

    # ---- helpers
    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, name, {"css": REPORT_CSS, "kinds": KINDS, "hosted": True,
                                                          "demo_url": os.environ.get("PAYRECON_DEMO_URL", "https://payrecon-ddc8.vercel.app"),
                                                          "user": getattr(request.state, "user", None), **ctx})

    def set_cookie(resp: Response, request: Request, token: str | None) -> Response:
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        if token:
            resp.set_cookie(COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=secure)
        else:
            resp.delete_cookie(COOKIE)
        return resp

    def current_user(request: Request):
        u = store.user(request.cookies.get(COOKIE))
        if not u or u.role == "removed":
            raise HTTPException(303, headers={"Location": "/login"})
        request.state.user = u
        if (store.policy(u.tenant_id).get("require_2fa") and not store.totp_enabled(u.id)
                and not request.url.path.startswith(("/account/2fa", "/logout"))):
            raise HTTPException(303, headers={"Location": "/account/2fa?required=1"})
        return u

    def client_key(request: Request, email: str) -> str:
        ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
              or (request.client.host if request.client else ""))
        return f"{email}|{ip}"

    def owner(request: Request):
        """Settings, connectors, schedule and members are the owner's; members run, review and download."""
        u = current_user(request)
        if u.role != "owner":
            raise HTTPException(403, "only a workspace owner can change this")
        return u

    @app.middleware("http")
    async def same_origin_posts(request: Request, call_next):
        """CSRF: a state-changing request must come from this site (SameSite=Lax cookie plus an Origin check).
        Also the response headers a hosting proxy does not add for us, and the canonical host (LEA-78): with
        PAYRECON_CANONICAL_REDIRECT=1 a page asked for on the host's own *.onrender.com name is sent to
        PAYRECON_PUBLIC_URL, except the health check, which Render calls on the internal name. Off by default:
        both names serve the app (the owner's office network blocks the custom domain, 2026-10-13)."""
        canonical = os.environ.get("PAYRECON_PUBLIC_URL", "").rstrip("/")
        if canonical and os.environ.get("PAYRECON_CANONICAL_REDIRECT") == "1" and request.method in ("GET", "HEAD") \
                and request.url.path != "/health":
            host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(":")[0].lower()
            if host.endswith(".onrender.com") and host != (urlsplit(canonical).hostname or "").lower():
                return RedirectResponse(f"{canonical}{request.url.path}" + (f"?{request.url.query}" if request.url.query else ""),
                                        status_code=301)
        if request.method == "POST":
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            origin_host = (urlsplit(origin).hostname or "").lower() if origin else ""
            ours = {h.split(":")[0].lower() for h in (request.headers.get("x-forwarded-host", ""),
                                                      request.headers.get("host", ""),
                                                      os.environ.get("PAYRECON_PUBLIC_HOST", "")) if h}
            if origin_host and ours and origin_host not in ours:
                return Response("cross-site request refused", status_code=403)
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return resp

    def review_context(tenant_id: int, run_id: str) -> dict:
        meta = store.run_meta(tenant_id, run_id)
        breaks = json.loads(store.get_blob(tenant_id, run_id, "breaks.json"))["breaks"]
        decs = store.decisions(run_id)
        order = [c.value for c in ORDER]
        groups = [{"cls": cls, "label": BREAK_LABELS[ORDER[order.index(cls)]], "breaks": bs,
                   "total": sum(Decimal(b["amount"]) for b in bs)}
                  for cls in order if (bs := [b for b in breaks if b["class"] == cls])]
        booked = store.bookings(tenant_id, run_id)
        bookable = [b["id"] for b in breaks if b["entry"] and b["id"] not in booked
                    and decs.get(b["id"], {}).get("status") == "confirmed"]
        prev_meta = store.previous_run(tenant_id, meta["period"]) if not meta.get("draft") else None
        prev_doc = store.run_json(tenant_id, prev_meta["id"]) if prev_meta else None
        cur_doc = store.run_json(tenant_id, run_id)
        closure = store.closure(tenant_id, meta["period"])
        closable, undecided = pe.can_close(breaks, decs)
        llm_blob = store.get_blob(tenant_id, run_id, "llm.json")
        ai = json.loads(llm_blob) if llm_blob else None
        return {"run": meta, "proof": render_proof_data(json.loads(store.get_blob(tenant_id, run_id, "breaks.json"))), "groups": groups,
                "decisions": decs, "summary": summary(breaks, decs), "classes": CLASS_CHOICES,
                "labels": {c.value: BREAK_LABELS[c] for c in ORDER}, "bookings": booked, "bookable": len(bookable),
                "exact_connected": store.connector(tenant_id, "exact") is not None,
                "context": pe.context(prev_doc, cur_doc), "previous": prev_meta,
                "closure": closure, "closed": bool(closure and closure["run_id"] == run_id), "closable": closable,
                "undecided": undecided, "psp_names": {"stripe": "Stripe", "mollie": "Mollie", "adyen": "Adyen"},
                "ai": ai, "ai_available": lm.configured(), "unexplained_count": sum(1 for b in breaks if b["class"] == "unexplained")}

    def onboarding_for(user, all_runs: list[dict]) -> dict | None:
        from . import onboarding as ob
        if store.policy(user.tenant_id).get("onboarding_dismissed"):
            return None
        tenant = store.tenant(user.tenant_id)
        items = ob.steps({"config_saved": tenant.config_json not in ("", "{}"),
                          "stripe": store.connector(user.tenant_id, "stripe") is not None,
                          "adyen": store.connector(user.tenant_id, "adyen") is not None,
                          "mollie": store.connector(user.tenant_id, "mollie") is not None,
                          "exact": store.connector(user.tenant_id, "exact") is not None, "exact_available": ex.configured(),
                          "synthetic_runs": sum(1 for r in all_runs if "synthetic_seed" in r),
                          "real_runs": sum(1 for r in all_runs if "synthetic_seed" not in r and not r.get("draft")),
                          "members": len([m for m in store.members(user.tenant_id) if m.get("id")]),
                          "pending_invites": len([m for m in store.members(user.tenant_id) if m.get("pending")])})
        if ob.finished(items):
            return None
        return {"steps": items, "next": ob.next_step(items), "done": sum(1 for i in items if i["done"])}

    def dashboard(request: Request, user, **ctx) -> HTMLResponse:
        all_runs = store.list_runs(user.tenant_id)
        return page(request, "hosted_index.html", period=_last_month(), as_of=date.today().isoformat(),
                    onboarding=onboarding_for(user, all_runs),
                    runs=[r for r in all_runs if not r.get("draft")],
                    drafts=[r for r in all_runs if r.get("draft") and not r.get("completed_by")],
                    alerts=store.alerts(user.tenant_id), tenant=store.tenant(user.tenant_id), closed=store.closures(user.tenant_id),
                    stripe=store.connector(user.tenant_id, "stripe") is not None,
                    adyen=store.connector(user.tenant_id, "adyen") is not None,
                    mollie=store.connector(user.tenant_id, "mollie") is not None,
                    exact=store.connector(user.tenant_id, "exact") is not None, **ctx)

    # ---- operations (LEA-76)
    from .ops import health as _health

    @app.get("/health")
    def health(request: Request):
        body, status = _health(store, app.state)
        return Response(json.dumps(body), status_code=status, media_type="application/json")

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        """A 500 is printed to the host's log with the path (never the body) and, when a user is known, written to
        that tenant's audit log, so a failure is seen without a customer reporting it."""
        print(f"error: {request.method} {request.url.path}: {type(exc).__name__}: {str(exc)[:300]}", flush=True)
        u = getattr(request.state, "user", None)
        if u is not None:
            try:
                store.log(u.tenant_id, u.id, "error", {"path": request.url.path, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}, ok=False)
            except Exception:  # noqa: BLE001
                pass
        return HTMLResponse("<!doctype html><title>payrecon</title><body style=\"font-family:system-ui;margin:40px\">"
                            "<h1>Something went wrong</h1><p>The error is logged. Nothing was booked or changed by a failed "
                            "request. <a href=\"/\">Back to the workspace</a></p></body>", status_code=500)

    # ---- public pages
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        if not store.user(request.cookies.get(COOKIE)):
            return page(request, "landing.html")
        return dashboard(request, current_user(request))

    @app.get("/signup", response_class=HTMLResponse)
    def signup_form(request: Request):
        return page(request, "signup.html")

    @app.post("/signup")
    def signup(request: Request, company: str = Form(...), email: str = Form(...), password: str = Form(...)):
        email = email.strip().lower()
        if not company.strip() or "@" not in email:
            return page(request, "signup.html", error="Company name and a valid email are required.", company=company, email=email)
        if msg := auth.password_ok(password):
            return page(request, "signup.html", error=msg, company=company, email=email)
        try:
            token = store.signup(company, email, password)
        except ValueError as e:
            return page(request, "signup.html", error=str(e), company=company, email=email)
        return set_cookie(RedirectResponse("/", status_code=303), request, token)

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return page(request, "login.html")

    @app.post("/login")
    def login(request: Request, email: str = Form(...), password: str = Form(...)):
        email = email.strip().lower()
        key = client_key(request, email)
        if limiter.blocked(key):
            return page(request, "login.html", error="Too many failed attempts. Try again in 15 minutes or reset your password.", email=email)
        u = store.check_password(email, password)
        if not u:
            limiter.failed(key)
            return page(request, "login.html", error="Email or password is wrong.", email=email)
        limiter.clear(key)
        if store.totp_enabled(u.id):
            with store.engine.begin() as c:
                pending = store._issue_token(c, "2fa", u.tenant_id, u.id, u.email, u.role, timedelta(minutes=5))
            resp = RedirectResponse("/login/2fa", status_code=303)
            resp.set_cookie("payrecon_2fa", pending, max_age=300, httponly=True, samesite="lax",
                            secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https")
            return resp
        return set_cookie(RedirectResponse("/", status_code=303), request, store.start_session(u))

    @app.get("/login/2fa", response_class=HTMLResponse)
    def login_2fa_form(request: Request):
        return page(request, "login_2fa.html")

    @app.post("/login/2fa")
    def login_2fa(request: Request, code: str = Form(...)):
        pending = request.cookies.get("payrecon_2fa", "")
        with store.engine.begin() as c:
            row = store._take_token(c, "2fa", pending, consume=False)
        if not row:
            return page(request, "login.html", error="Your sign-in expired; start again.")
        u = store.user_by_id(row.user_id)
        key = client_key(request, u.email)
        if limiter.blocked(key):
            return page(request, "login_2fa.html", error="Too many wrong codes. Try again in 15 minutes.")
        if not store.totp_check(u, code):
            limiter.failed(key)
            return page(request, "login_2fa.html", error="That code is not valid.")
        limiter.clear(key)
        with store.engine.begin() as c:
            store._take_token(c, "2fa", pending, consume=True)
        resp = set_cookie(RedirectResponse("/", status_code=303), request, store.start_session(u, "password+totp"))
        resp.delete_cookie("payrecon_2fa")
        return resp

    # ---- account: second factor and sessions (LEA-75)
    def account_page(request: Request, u, **ctx) -> HTMLResponse:
        return page(request, "account.html", enabled=store.totp_enabled(u.id), sessions=store.sessions_of(u.id),
                    current=request.cookies.get(COOKIE), policy=store.policy(u.tenant_id), **ctx)

    @app.get("/account/2fa", response_class=HTMLResponse)
    def account_2fa(request: Request, required: str = ""):
        u = current_user(request)
        return account_page(request, u, required=bool(required))

    @app.post("/account/2fa/begin")
    def account_2fa_begin(request: Request):
        u = current_user(request)
        try:
            secret = store.totp_begin(u)
        except ValueError as e:
            return account_page(request, u, error=str(e))
        return account_page(request, u, secret=secret, uri=auth.otpauth_uri(secret, u.email))

    @app.post("/account/2fa/enable")
    def account_2fa_enable(request: Request, code: str = Form(...)):
        u = current_user(request)
        codes = store.totp_enable(u, code)
        if not codes:
            secret = store.totp_secret(u)
            return account_page(request, u, error="That code did not match; check the clock on your phone and try the next one.",
                                secret=secret, uri=auth.otpauth_uri(secret, u.email) if secret else None)
        return account_page(request, u, recovery=codes, notice="Two-factor authentication is on. Save these recovery codes now; they are shown once.")

    @app.post("/account/2fa/disable")
    def account_2fa_disable(request: Request, password: str = Form(...)):
        u = current_user(request)
        if not store.check_password(u.email, password):
            return account_page(request, u, error="Password did not match.")
        if store.policy(u.tenant_id).get("require_2fa"):
            return account_page(request, u, error="This workspace requires two-factor authentication; an owner can change that under Settings.")
        store.totp_disable(u)
        return account_page(request, u, notice="Two-factor authentication is off.")

    @app.post("/account/sessions/end")
    def account_sessions_end(request: Request):
        u = current_user(request)
        n = store.end_other_sessions(u, request.cookies.get(COOKIE, ""))
        return account_page(request, u, notice=f"Signed out {n} other session(s).")

    @app.post("/onboarding/dismiss")
    def onboarding_dismiss(request: Request):
        u = owner(request)
        store.save_policy(u.tenant_id, u, {**store.policy(u.tenant_id), "onboarding_dismissed": True})
        return RedirectResponse("/", status_code=303)

    @app.post("/settings/policy")
    def settings_policy(request: Request, require_2fa: str = Form("")):
        u = owner(request)
        if require_2fa and not store.totp_enabled(u.id):
            return settings_page(request, u, error="Enable two-factor authentication on your own account first (Account).")
        store.save_policy(u.tenant_id, u, {**store.policy(u.tenant_id), "require_2fa": bool(require_2fa)})
        return settings_page(request, u, saved=True)

    # ---- password reset (LEA-74)
    @app.get("/forgot", response_class=HTMLResponse)
    def forgot_form(request: Request):
        return page(request, "forgot.html", mail=mailer.configured)

    @app.post("/forgot")
    def forgot(request: Request, email: str = Form(...)):
        email = email.strip().lower()
        tok = store.request_reset(email)
        if tok:
            link = f"{public_url(request)}/reset/{tok}"
            mailer.send(email, "Reset your payrecon password", reset_text(link, Store.RESET_HOURS))
        return page(request, "forgot.html", sent=True, email=email, mail=mailer.configured)

    @app.get("/reset/{tok}", response_class=HTMLResponse)
    def reset_form(request: Request, tok: str):
        return page(request, "reset.html", tok=tok)

    @app.post("/reset/{tok}")
    def reset(request: Request, tok: str, password: str = Form(...)):
        if msg := auth.password_ok(password):
            return page(request, "reset.html", tok=tok, error=msg)
        session = store.reset_password(tok, password)
        if not session:
            return page(request, "reset.html", tok=tok, error="This link is invalid or has expired. Ask for a new one.")
        return set_cookie(RedirectResponse("/", status_code=303), request, session)

    # ---- invitations (LEA-73)
    @app.get("/invite/{tok}", response_class=HTMLResponse)
    def invite_form(request: Request, tok: str):
        inv = store.invitation(tok)
        if not inv:
            return page(request, "invite.html", tok=tok, error="This invitation is invalid, used or expired. Ask the workspace owner for a new one.")
        return page(request, "invite.html", tok=tok, inv=inv)

    @app.post("/invite/{tok}")
    def invite_accept(request: Request, tok: str, password: str = Form(...)):
        inv = store.invitation(tok)
        if not inv:
            return page(request, "invite.html", tok=tok, error="This invitation is invalid, used or expired.")
        if msg := auth.password_ok(password):
            return page(request, "invite.html", tok=tok, inv=inv, error=msg)
        try:
            session = store.accept_invite(tok, password)
        except ValueError as e:
            return page(request, "invite.html", tok=tok, inv=inv, error=str(e))
        return set_cookie(RedirectResponse("/", status_code=303), request, session)

    @app.post("/settings/invite")
    def settings_invite(request: Request, email: str = Form(...), role: str = Form("member")):
        u = owner(request)
        email = email.strip().lower()
        if "@" not in email:
            return settings_page(request, u, error="A valid email is required.")
        try:
            tok = store.invite(u.tenant_id, u, email, role)
        except ValueError as e:
            return settings_page(request, u, error=str(e))
        link = f"{public_url(request)}/invite/{tok}"
        delivered = mailer.send(email, f"You are invited to {store.tenant(u.tenant_id).name} on payrecon",
                                invite_text(store.tenant(u.tenant_id).name, u.email, link, Store.INVITE_DAYS))
        if delivered:
            return settings_page(request, u, saved=True, notice=f"Invitation sent to {email}.")
        return settings_page(request, u, saved=True, invite_link=link,
                             notice=f"Email is not set up on this server: send {email} this link yourself.")

    @app.post("/settings/members/{user_id}")
    def settings_member(request: Request, user_id: int, role: str = Form(""), remove: str = Form("")):
        u = owner(request)
        try:
            store.set_member(u.tenant_id, u, user_id, role=role or None, remove=bool(remove))
        except ValueError as e:
            return settings_page(request, u, error=str(e))
        return settings_page(request, u, saved=True)

    @app.post("/logout")
    def logout(request: Request):
        u = store.user(request.cookies.get(COOKIE))
        if u:
            store.logout(request.cookies.get(COOKIE), u)
        return set_cookie(RedirectResponse("/", status_code=303), request, None)

    # ---- runs
    class RunFailed(ValueError):
        def __init__(self, msg, extra=None):
            super().__init__(msg)
            self.extra = extra or {}

    def gather_sources(tenant_id: int, user_id: int | None, period: str, as_of: str, want: dict) -> list[tuple[str, bytes]]:
        """The connector pulls a run asked for, in order; the first failure stops with a message for the user."""
        out = []
        if want.get("stripe_fetch"):
            conn = store.connector(tenant_id, "stripe")
            if not conn:
                raise RunFailed("No Stripe connection: add a restricted key under Settings first.")
            from .stripe import coverage_note, fetch_report_info
            try:
                start, end = _period(period)
                data, info = fetch_report_info(conn[0], start, date.fromisoformat(as_of))
                out.append((f"stripe_{period}.csv", data))
                want.setdefault("source_notes", []).append(coverage_note(info, period))
                store.log(tenant_id, user_id, "stripe_report_fetched", {"period": period, **info})
            except Exception as e:   # noqa: BLE001 - shown to the user, logged
                store.log(tenant_id, user_id, "stripe_report_failed", {"period": period, "error": str(e)}, ok=False)
                raise RunFailed(f"Stripe report failed: {e}")
        for flag, label, fn, action in (("exact_fetch", "Exact Online ledger", exact_ledger, "exact_ledger"),
                                        ("adyen_fetch", "Adyen report", adyen_report, "adyen_report"),
                                        ("mollie_fetch", "Mollie settlements", mollie_report, "mollie_report"),
                                        ("exact_bank_fetch", "Exact Online bank entries", exact_bank, "exact_bank")):
            if want.get(flag):
                try:
                    out.append(fn(tenant_id, period))
                    store.log(tenant_id, user_id, f"{action}_fetched", {"period": period})
                except Exception as e:   # noqa: BLE001
                    store.log(tenant_id, user_id, f"{action}_failed", {"period": period, "error": str(e)}, ok=False)
                    raise RunFailed(f"{label} failed: {e}")
        return out

    def detections_of(files: list[tuple[str, bytes]]) -> list[dict]:
        with tempfile.TemporaryDirectory() as d:
            dets = []
            for name, data in files:
                p = Path(d) / name
                p.write_bytes(data)
                det = detect(p)
                dets.append({"name": name, "det": {"kind": det.kind, "label": det.label, "evidence": det.evidence}})
        return dets

    def perform_run(tenant_id: int, user_id: int | None, payload: dict) -> dict:
        """Job body for a new run: connector pulls, then the engine. Raises RunFailed with the user's message."""
        period, as_of = payload["period"], payload["as_of"]
        saved = jq.unpack_files(payload["files"]) + gather_sources(tenant_id, user_id, period, as_of, payload)
        if not saved:
            raise RunFailed("Choose at least one file.")
        try:
            meta = store.create_run(tenant_id, user_id, period, as_of, saved,
                                    {"source_notes": payload["source_notes"]} if payload.get("source_notes") else None)
        except ValueError as e:
            store.log(tenant_id, user_id, "run_failed", {"period": period, "error": str(e)}, ok=False)
            raise RunFailed(str(e), {"detections": detections_of(saved)})
        return {"run_id": meta["id"]}

    def perform_complete(tenant_id: int, user_id: int | None, payload: dict) -> dict:
        draft_id = payload["draft_id"]
        period = store.run_meta(tenant_id, draft_id)["period"]
        saved = gather_sources(tenant_id, user_id, period, payload["as_of"], payload) + jq.unpack_files(payload["files"])
        if not saved:
            raise RunFailed("Upload the bank statement and the ledger export (or read them from Exact Online) to complete the draft.")
        try:
            meta = store.complete_draft(tenant_id, user_id, draft_id, saved, payload["as_of"])
        except ValueError as e:
            raise RunFailed(str(e))
        return {"run_id": meta["id"]}
    store.performers.update({"run": perform_run, "complete": perform_complete})

    async def read_uploads(files: list[UploadFile]) -> list[tuple[str, bytes]]:
        saved: list[tuple[str, bytes]] = []
        for f in files:
            if not f.filename:
                continue
            data = await f.read()
            if len(data) > MAX_UPLOAD:
                raise RunFailed(f"{f.filename} is larger than 25 MB.")
            saved.append((SAFE_NAME.sub("_", Path(f.filename).name) or "file", data))
        return saved

    def start_job(request: Request, u, kind: str, payload: dict):
        """Queue the job; with a worker the browser follows its progress, without one it runs here and now."""
        job_id = jq.enqueue(store, u.tenant_id, u.id, kind, payload)
        if store.worker_running:
            return RedirectResponse(f"/jobs/{job_id}", status_code=303)
        return job_outcome(request, u, job_id, jq.run_inline(store, job_id))

    def job_outcome(request: Request, u, job_id: int, result: dict):
        if result.get("ok"):
            return RedirectResponse(f"/runs/{result['run_id']}", status_code=303)
        return dashboard(request, u, error=result.get("error", "failed"), detections=result.get("detections"))

    @app.post("/runs")
    async def create_run(request: Request, period: str = Form(...), as_of: str = Form(...),
                         files: list[UploadFile] = File(default=[]), stripe_fetch: str = Form(""), exact_fetch: str = Form(""),
                         exact_bank_fetch: str = Form(""), adyen_fetch: str = Form(""), mollie_fetch: str = Form("")):
        u = current_user(request)
        if not re.fullmatch(r"\d{4}-\d{2}", period):
            return dashboard(request, u, error="Period must be YYYY-MM.")
        try:
            saved = await read_uploads(files)
        except RunFailed as e:
            return dashboard(request, u, error=str(e))
        if not saved and not (stripe_fetch or exact_fetch or exact_bank_fetch or adyen_fetch or mollie_fetch):
            return dashboard(request, u, error="Choose at least one file.")
        return start_job(request, u, "run", {"period": period, "as_of": as_of, "files": jq.pack_files(saved),
                                             "stripe_fetch": bool(stripe_fetch), "exact_fetch": bool(exact_fetch),
                                             "exact_bank_fetch": bool(exact_bank_fetch), "adyen_fetch": bool(adyen_fetch),
                                             "mollie_fetch": bool(mollie_fetch)})

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: int):
        u = current_user(request)
        job = jq.get(store, u.tenant_id, job_id)
        if not job:
            raise HTTPException(404, "no such job")
        if job["status"] in ("done", "failed"):
            return job_outcome(request, u, job_id, {"ok": job["status"] == "done", **job["result"]})
        return page(request, "job.html", job=job, depth=jq.depth(store))

    @app.post("/runs/synthetic")
    def synthetic_run(request: Request, seed: int = Form(3)):
        u = current_user(request)
        with tempfile.TemporaryDirectory() as d:
            truth = generate(seed, d)
            files = [(p.name, p.read_bytes()) for p in sorted(Path(d).iterdir())
                     if p.name not in ("ground_truth.json", "exact_transactionlines.json", "exact_transactions.csv")]
        meta = store.create_run(u.tenant_id, u.id, truth["period_start"][:7], truth["as_of"], files,
                                {"synthetic_seed": seed})
        return RedirectResponse(f"/runs/{meta['id']}", status_code=303)

    @app.post("/runs/{run_id}/complete")
    async def complete_draft(request: Request, run_id: str, as_of: str = Form(...),
                             files: list[UploadFile] = File(default=[]), exact_fetch: str = Form(""), exact_bank_fetch: str = Form("")):
        u = current_user(request)
        store.run_meta(u.tenant_id, run_id)                      # 404 for another tenant's draft
        try:
            saved = await read_uploads(files)
        except RunFailed as e:
            return dashboard(request, u, error=str(e))
        return start_job(request, u, "complete", {"draft_id": run_id, "as_of": as_of, "files": jq.pack_files(saved),
                                                  "exact_fetch": bool(exact_fetch), "exact_bank_fetch": bool(exact_bank_fetch)})

    @app.post("/alerts/{alert_id}/seen")
    def alert_seen(request: Request, alert_id: int):
        u = current_user(request)
        store.mark_alert_seen(u.tenant_id, alert_id)
        return RedirectResponse("/", status_code=303)

    @app.post("/checks/run")
    def run_checks_now(request: Request):
        """The daily check on demand (also what the scheduler does for this tenant)."""
        u = current_user(request)
        from .schedule import daily_check
        from .stripe import fetch_report
        try:
            new = daily_check(store, u.tenant_id, date.today(), fetch_report)
        except Exception as e:  # noqa: BLE001
            store.log(u.tenant_id, u.id, "check_failed", {"error": str(e)}, ok=False)
            return dashboard(request, u, error=f"Stripe check failed: {e}")
        store.log(u.tenant_id, u.id, "check_run", {"new_alerts": len(new)})
        return dashboard(request, u, notice=f"Checked Stripe: {len(new)} new alert(s).")

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def show_run(request: Request, run_id: str):
        u = current_user(request)
        return page(request, "run.html", **review_context(u.tenant_id, run_id))

    @app.post("/runs/{run_id}/decide")
    def decide_break(request: Request, run_id: str, break_id: str = Form(...), action: str = Form(...),
                     new_class: str = Form(""), comment: str = Form("")):
        u = current_user(request)
        valid = {b["id"] for b in json.loads(store.get_blob(u.tenant_id, run_id, "breaks.json") or b'{"breaks":[]}')["breaks"]}
        if not valid:
            raise HTTPException(404, "no such run")
        if action != "comment":
            cl = store.closure(u.tenant_id, store.run_meta(u.tenant_id, run_id)["period"])
            if cl and cl["run_id"] == run_id:
                return page(request, "run.html", **review_context(u.tenant_id, run_id),
                            error="This period is closed; reopen it (owner) before changing a decision.")
        if action != "comment" and break_id in store.bookings(u.tenant_id, run_id):
            return page(request, "run.html", **review_context(u.tenant_id, run_id),
                        error="This break is booked in the ledger; its decision cannot change here. Reverse the entry in Exact if it is wrong.")
        try:
            store.decide(u.tenant_id, u.id, run_id, break_id, action, new_class, comment, valid)
        except ValueError as e:
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error=str(e))
        return RedirectResponse(f"/runs/{run_id}#review", status_code=303)

    @app.post("/runs/{run_id}/delete")
    def delete_run(request: Request, run_id: str, confirm: str = Form("")):
        u = owner(request)
        if confirm != "delete":
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error='Type "delete" to confirm.')
        if run_id in store.closures(u.tenant_id):
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error="This run closes a period; reopen the period first.")
        try:
            meta = store.delete_run(u.tenant_id, u, run_id)
        except ValueError as e:
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error=str(e))
        return dashboard(request, u, notice=f"Run {meta['id']} ({meta['period']}) and its files are deleted.")

    @app.post("/settings/delete-workspace")
    def delete_workspace(request: Request, company: str = Form(""), password: str = Form("")):
        u = owner(request)
        t = store.tenant(u.tenant_id)
        if company.strip() != t.name or not store.check_password(u.email, password):
            return settings_page(request, u, error="Workspace not deleted: the company name or the password did not match.")
        store.delete_workspace(u.tenant_id, u)
        return set_cookie(page(request, "landing.html", notice=f"The workspace {t.name} and all its data are deleted."), request, None)

    # ---- LLM layer (roadmap 6.5, LEA-72)
    from . import llm as lm

    @app.post("/runs/{run_id}/explain")
    def explain_run(request: Request, run_id: str):
        u = current_user(request)
        if not lm.configured():
            return page(request, "run.html", **review_context(u.tenant_id, run_id),
                        error="The AI summary is not enabled on this server (ANTHROPIC_API_KEY).")
        doc = json.loads(store.get_blob(u.tenant_id, run_id, "breaks.json"))
        try:
            out = lm.explain(doc, store.decisions(run_id), {c.value: BREAK_LABELS[c] for c in ORDER})
        except lm.LLMError as e:
            store.log(u.tenant_id, u.id, "explain_failed", {"run": run_id, "error": str(e)}, ok=False)
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error=f"AI summary failed: {e}")
        with store.engine.begin() as c:
            c.execute(delete(blobs).where(blobs.c.tenant_id == u.tenant_id, blobs.c.run_id == run_id, blobs.c.name == "llm.json"))
            store.put_blob(c, u.tenant_id, run_id, "llm.json", "output", json.dumps(out, default=str).encode())
        store.log(u.tenant_id, u.id, "explained", {"run": run_id, "hypotheses": len(out["hypotheses"]),
                                                   "dropped": len(out["dropped"]), **out["usage"]})
        return RedirectResponse(f"/runs/{run_id}#summary", status_code=303)

    @app.post("/runs/{run_id}/close")
    def close_period(request: Request, run_id: str):
        u = owner(request)
        try:
            meta = store.close_period(u.tenant_id, u, run_id)
        except ValueError as e:
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error=str(e))
        return page(request, "run.html", **review_context(u.tenant_id, run_id),
                    notice=f"Period {meta['period']} is closed. Decisions are locked; next month's opening is checked against this closing.")

    @app.post("/runs/{run_id}/reopen")
    def reopen_period(request: Request, run_id: str):
        u = owner(request)
        try:
            store.reopen_period(u.tenant_id, u, store.run_meta(u.tenant_id, run_id)["period"])
        except ValueError as e:
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error=str(e))
        return page(request, "run.html", **review_context(u.tenant_id, run_id), notice="Period reopened.")

    @app.post("/runs/{run_id}/recheck")
    def recheck(request: Request, run_id: str):
        """The proof against the ledger as it is now in Exact (after booking the corrections)."""
        u = current_user(request)
        try:
            ledger = exact_ledger(u.tenant_id, store.run_meta(u.tenant_id, run_id)["period"])
            proofs = store.recheck(u.tenant_id, run_id, ledger)
        except Exception as e:  # noqa: BLE001
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error=f"Re-check failed: {e}")
        store.log(u.tenant_id, u.id, "rechecked", {"run": run_id, "differences": {p["psp"]: str(p["difference"]) for p in proofs}})
        return page(request, "run.html", **review_context(u.tenant_id, run_id), recheck=proofs)

    @app.post("/runs/{run_id}/book")
    def book_confirmed(request: Request, run_id: str):
        """Post every confirmed, not yet booked proposed entry to Exact Online, one entry per break, recording each
        posting before the next so a failure half-way leaves a truthful record. Numbers come from the engine's
        Result re-computed from the stored inputs; a decision never edits an amount."""
        u = owner(request)
        client, settings = exact_client(u.tenant_id)
        if not client or not settings.get("division"):
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error="Exact Online is not connected (Settings).")
        division = int(settings["division"])
        try:
            gl_ids = exact_gl_ids(u.tenant_id, client, settings)
        except ex.ExactError as e:
            return page(request, "run.html", **review_context(u.tenant_id, run_id), error=f"Chart of accounts not loaded: {e}")
        from ..export import entries_to_book
        res, cfg = store.result_of(u.tenant_id, run_id)
        decs, booked = store.decisions(run_id), store.bookings(u.tenant_id, run_id)
        todo = [(bid, b) for bid, b in entries_to_book(res, decs, confirmed_only=True) if bid not in booked]
        done, error, statuses = 0, None, set()
        for bid, b in todo:
            try:
                body = ex.journal_entry_body(b.entry, cfg.memorial_journal, bid, gl_ids, res.period_end)
                result = client.book_entry(division, body)
            except ex.ExactError as e:
                store.log(u.tenant_id, u.id, "booking_failed", {"run": run_id, "break": bid, "error": str(e)}, ok=False)
                error = f"Stopped at break {bid.split(':')[0]}: {e}. {done} entr{'y was' if done == 1 else 'ies were'} booked before it."
                break
            store.record_booking(u.tenant_id, u.id, run_id, bid, "exact", division, result)
            statuses.add(result.get("status"))
            done += 1
        ctx = review_context(u.tenant_id, run_id)
        if error:
            return page(request, "run.html", **ctx, error=error)
        names = {5: "rejected", 20: "open", 50: "processed"}
        seen = ", ".join(sorted(names.get(x, f"status {x}") for x in statuses if x is not None)) or "not reported"
        return page(request, "run.html", **ctx, notice=f"Booked {done} entr{'y' if done == 1 else 'ies'} in Exact Online "
                                                       f"(journal {cfg.memorial_journal}, administration {division}); Exact "
                                                       f"reports them as {seen}. Open bookings are processed in Exact; "
                                                       f"then re-check the proof.")

    @app.get("/runs/{run_id}/inputs/{name}")
    def download_input(request: Request, run_id: str, name: str):
        """The stored input file as the engine read it (owner only, audited): what came back from a connector."""
        u = owner(request)
        meta = store.run_meta(u.tenant_id, run_id)
        if name not in {f["name"] for f in meta["files"]}:
            raise HTTPException(404)
        body = store.get_blob(u.tenant_id, run_id, name)
        if body is None:
            raise HTTPException(404)
        store.log(u.tenant_id, u.id, "download_input", {"run": run_id, "name": name})
        return Response(body, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/runs/{run_id}/{name}")
    def download(request: Request, run_id: str, name: str):
        u = current_user(request)
        if name not in STATIC_DOWNLOADS + REVIEWED_DOWNLOADS:
            raise HTTPException(404)
        meta = store.run_meta(u.tenant_id, run_id)
        if name == "breaks.json":
            body, media = store.get_blob(u.tenant_id, run_id, name), "application/json"
        else:
            res, cfg = store.result_of(u.tenant_id, run_id)
            decs = store.decisions(run_id) if name in REVIEWED_DOWNLOADS else None
            if name == "report.html":
                body, media = render_html(res).encode(), "text/html"
            elif name.endswith(".xlsx"):
                with tempfile.NamedTemporaryFile(suffix=".xlsx") as f:
                    write_xlsx(res, f.name, decs, cfg)
                    body = Path(f.name).read_bytes()
                media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            else:
                with tempfile.NamedTemporaryFile(suffix=".csv") as f:
                    write_entries(res, Path(f.name), cfg, decs, confirmed_only=name.startswith("journal_entries_confirmed"))
                    body = Path(f.name).read_bytes()
                media = "text/csv"
        store.log(u.tenant_id, u.id, "download", {"run": run_id, "name": name})
        return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{meta["id"]}-{name}"'})

    # ---- settings
    ACCOUNT_KEYS = ("receivables", "psp_fees", "bank_charges", "chargeback_losses", "sales_returns", "fx_result",
                    "suspense", "psp_reserve")

    def settings_page(request: Request, u, **ctx) -> HTMLResponse:
        cfg = store.config(u.tenant_id)
        exact_conn = store.connector(u.tenant_id, "exact")
        return page(request, "settings.html", cfg=cfg, account_keys=ACCOUNT_KEYS, tenant=store.tenant(u.tenant_id),
                    stripe=store.connector(u.tenant_id, "stripe"), schedule=store.schedule(u.tenant_id),
                    adyen=(store.connector(u.tenant_id, "adyen") or (None, None))[1],
                    mollie=(store.connector(u.tenant_id, "mollie") or (None, None))[1],
                    exact=exact_conn[1] if exact_conn else None, exact_configured=ex.configured(),
                    members=store.members(u.tenant_id), mail=mailer.configured, roles=auth.ROLES,
                    policy=store.policy(u.tenant_id), **ctx)

    @app.post("/settings/schedule")
    def settings_schedule(request: Request, monthly_enabled: str = Form(""), monthly_day: int = Form(3),
                          daily_enabled: str = Form("")):
        u = owner(request)
        if (monthly_enabled or daily_enabled) and not store.connector(u.tenant_id, "stripe"):
            return settings_page(request, u, error="Connect Stripe first: the schedule pulls its report.")
        store.save_schedule(u.tenant_id, u.id, bool(monthly_enabled), monthly_day, bool(daily_enabled))
        return settings_page(request, u, saved=True)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_form(request: Request):
        return settings_page(request, current_user(request))

    @app.post("/settings")
    async def settings_save(request: Request):
        u = owner(request)
        form = await request.form()
        g = lambda k, default="": (form.get(k) or default).strip()  # noqa: E731
        base = Config()          # a blank field keeps the default: the engine needs every account
        try:
            data = {
                "clearing_accounts": {p: g(f"clearing_{p}") or base.clearing_accounts[p] for p in ("stripe", "mollie", "adyen")},
                "bank_account": g("bank_account", "1100"),
                "accounts": {k: g(f"account_{k}") or base.accounts[k] for k in ACCOUNT_KEYS},
                "counterparty_aliases": {p: [a.strip().upper() for a in g(f"alias_{p}", p.upper()).split(",") if a.strip()]
                                         for p in ("stripe", "mollie", "adyen")},
                "reference_pattern": g("reference_pattern") or None,
                "memorial_journal": g("memorial_journal", "90"),
                "csv_decimal_separator": g("csv_decimal_separator", ","),
                "csv_header_row": bool(form.get("csv_header_row")),
                "payout_arrival_window_days": int(g("payout_arrival_window_days", "5")),
                "missing_after_business_days": int(g("missing_after_business_days", "3")),
                "tolerance": str(Decimal(g("tolerance", "0.01"))),
            }
            if data["reference_pattern"]:
                re.compile(data["reference_pattern"])
        except (ValueError, ArithmeticError, re.error) as e:
            return settings_page(request, u, error=f"Settings not saved: {e}")
        acc, cl = data["accounts"], data["clearing_accounts"]
        data["offset_categories"] = {k: v for k, v in (
            (acc.get("receivables"), "sale_or_refund"), (acc.get("psp_fees"), "fee"),
            (acc.get("chargeback_losses"), "chargeback"), (data["bank_account"], "payout"),
            (acc.get("fx_result"), "fx")) if k}
        if len(set(cl.values())) != len(cl):
            return settings_page(request, u, error="Each PSP needs its own clearing account.")
        store.save_config(u.tenant_id, u.id, data)
        return settings_page(request, u, saved=True)

    @app.post("/settings/stripe")
    def settings_stripe(request: Request, stripe_key: str = Form(""), remove: str = Form("")):
        u = owner(request)
        key = stripe_key.strip()
        if remove:
            store.set_connector(u.tenant_id, u.id, "stripe", None, {})
            return settings_page(request, u, saved=True)
        if not re.fullmatch(r"(sk|rk)_(live|test)_[A-Za-z0-9]+", key):
            return settings_page(request, u, error="That is not a Stripe secret or restricted key.")
        from .stripe import check_key
        try:
            info = check_key(key)
        except Exception as e:  # noqa: BLE001
            return settings_page(request, u, error=f"Stripe refused the key: {e}")
        store.set_connector(u.tenant_id, u.id, "stripe", key, info)
        return settings_page(request, u, saved=True)

    @app.post("/settings/stripe/seed")
    def settings_stripe_seed(request: Request):
        """Test mode only: one day's sandbox payments with the connected key (the key never leaves the workspace)."""
        u = owner(request)
        conn = store.connector(u.tenant_id, "stripe")
        if not conn or conn[1].get("mode") != "test":
            return settings_page(request, u, error="Sandbox data needs a Stripe connection in test mode.")
        from . import seed
        try:
            r = seed.seed_sandbox(conn[0])
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "HTTP 403" in msg or "HTTP 401" in msg:
                msg += (" The connected key cannot create payments: replace it with the sandbox's secret key (sk_test_…, "
                        "Developers > API keys), or give the restricted key Payment Intents: Write and Refunds: Write.")
            store.log(u.tenant_id, u.id, "stripe_seed_failed", {"error": str(e)[:200]}, ok=False)
            return settings_page(request, u, error=f"Stripe sandbox: {msg}")
        store.log(u.tenant_id, u.id, "stripe_seeded", {k: v for k, v in r.items() if k != "account"})
        return settings_page(request, u, saved=True, notice=seed.describe(r))

    # ---- Adyen (LEA-60)
    from . import adyen as ad

    @app.post("/settings/adyen")
    def settings_adyen(request: Request, environment: str = Form("test"), merchant_account: str = Form(""),
                       username: str = Form(""), password: str = Form(""), first_batch: int = Form(1), remove: str = Form("")):
        u = owner(request)
        if remove:
            store.set_connector(u.tenant_id, u.id, "adyen", None, {})
            return settings_page(request, u, saved=True)
        if environment not in ad.HOSTS or not merchant_account.strip() or not username.strip() or not password:
            return settings_page(request, u, error="Adyen needs the environment, merchant account, report user and password.")
        creds = {"username": username.strip(), "password": password.strip()}   # a pasted password often carries a newline
        settings = {"environment": environment, "merchant_account": merchant_account.strip(), "first_batch": max(1, first_batch),
                    "username": username.strip()}
        try:
            info = ad.check(creds, settings)
        except ad.AdyenError as e:
            return settings_page(request, u, error=f"Adyen: {e}")
        store.set_connector(u.tenant_id, u.id, "adyen", json.dumps(creds), info)
        return settings_page(request, u, saved=True)

    def adyen_report(tenant_id: int, period: str) -> tuple[str, bytes]:
        conn = store.connector(tenant_id, "adyen")
        if not conn:
            raise ad.AdyenError("Adyen is not connected (Settings).")
        creds, settings = json.loads(conn[0]), conn[1]
        start, end = _period(period)
        data, new_settings = ad.fetch_period(creds, settings, start, end)
        if new_settings != settings:
            store.set_connector(tenant_id, None, "adyen", conn[0], new_settings, audit=False)
        return (f"adyen_{period}.csv", data)
    # ---- Mollie (LEA-59)
    from . import mollie as mo

    @app.post("/settings/mollie")
    def settings_mollie(request: Request, mollie_key: str = Form(""), remove: str = Form("")):
        u = owner(request)
        key = mollie_key.strip()
        if remove:
            store.set_connector(u.tenant_id, u.id, "mollie", None, {})
            return settings_page(request, u, saved=True)
        if not re.fullmatch(r"(live|test|access)_[A-Za-z0-9]+", key):
            return settings_page(request, u, error="That is not a Mollie API key.")
        try:
            info = mo.check_key(key)
        except Exception as e:  # noqa: BLE001
            return settings_page(request, u, error=f"Mollie refused the key: {e}")
        store.set_connector(u.tenant_id, u.id, "mollie", key, info)
        return settings_page(request, u, saved=True)

    def mollie_report(tenant_id: int, period: str) -> tuple[str, bytes]:
        conn = store.connector(tenant_id, "mollie")
        if not conn:
            raise mo.MollieError("Mollie is not connected (Settings).")
        start, end = _period(period)
        return (f"mollie_{period}.json", mo.fetch_period(conn[0], start, end, period))
    store.psp_fetchers = {"adyen": adyen_report, "mollie": mollie_report}

    # ---- Exact Online (roadmap 6.3)
    from . import exact as ex

    def exact_client(tenant_id: int):
        conn = store.connector(tenant_id, "exact")
        if not conn:
            return None, None
        tokens, settings = json.loads(conn[0]), conn[1]

        def save(t):
            store.set_connector(tenant_id, None, "exact", json.dumps(t), settings, audit=False)

        def expired():
            if not settings.get("expired"):
                settings["expired"] = date.today().isoformat()
                store.set_connector(tenant_id, None, "exact", json.dumps(tokens), settings, audit=False)
                store.log(tenant_id, None, "exact_connection_expired", {}, ok=False)
                store.add_alert(tenant_id, {"kind": "connection_expired", "key": f"exact_expired:{settings['expired']}",
                                            "message": ex.EXPIRED_TEXT})
        return ex.Exact(tokens, save, on_expired=expired), settings

    def exact_keepalive(tenant_id: int, now: int | None = None) -> str:
        """Keeps a connection nobody uses from lapsing: Exact drops a refresh token after 30 days without use, so a
        token pair older than a week is renewed. Returns what happened: fresh, renewed, expired, failed or none."""
        client, settings = exact_client(tenant_id)
        if not client:
            return "none"
        if settings.get("expired"):
            return "expired"
        if (now or int(time.time())) - ex.issued_at(client.tokens) < ex.KEEPALIVE_AFTER:
            return "fresh"
        try:
            client.renew()
        except ex.ExactExpired:
            return "expired"
        except ex.ExactError as e:           # Exact unreachable: the next pass tries again
            store.log(tenant_id, None, "exact_keepalive_failed", {"error": str(e)}, ok=False)
            return "failed"
        store.log(tenant_id, None, "exact_connection_renewed", {})
        return "renewed"
    store.exact_keepalive = exact_keepalive

    def exact_gl_ids(tenant_id: int, client, settings: dict) -> dict[str, str]:
        """code -> guid from the cached chart of accounts; loads and caches it on first use."""
        if "gl_accounts" not in settings:
            settings["gl_accounts"] = client.gl_accounts(int(settings["division"]))
            store.set_connector(tenant_id, None, "exact", json.dumps(client.tokens), settings, audit=False)
        return {a["code"]: a["id"] for a in settings["gl_accounts"] if a.get("id")}

    def exact_ledger(tenant_id: int, period: str) -> tuple[str, bytes]:
        client, settings = exact_client(tenant_id)
        if not client or not settings.get("division"):
            raise ex.ExactError("Exact Online is not connected (Settings).")
        cfg = store.config(tenant_id)
        start, end = _period(period)
        try:
            gl_ids = exact_gl_ids(tenant_id, client, settings)
        except ex.ExactError as e:          # the chart could not be loaded: the client-side filter still works
            store.log(tenant_id, None, "exact_accounts_failed", {"error": str(e)}, ok=False)
            gl_ids = {}
        return (f"exact_{period}.json", ex.ledger_json(client, int(settings["division"]),
                                                         sorted(set(cfg.clearing_accounts.values())), start, end, gl_ids))

    def exact_bank(tenant_id: int, period: str) -> tuple[str, bytes]:
        client, settings = exact_client(tenant_id)
        if not client or not settings.get("division"):
            raise ex.ExactError("Exact Online is not connected (Settings).")
        start, end = _period(period)
        rows = ex.bank_entry_lines(client, int(settings["division"]), start, end)
        if not rows:
            try:
                latest = ex.latest_bank_entry_date(client, int(settings["division"]))
            except ex.ExactError:
                latest = None
            where = (f"the newest bank entry in this administration is dated {latest:%-d %b %Y}" if latest
                     else "this administration has no bank entries at all")
            raise ex.ExactError(f"no bank entries in Exact Online for {period} ({where}): import the bank statement there "
                                f"first, or upload the camt.053")
        return (f"bank_exact_{period}.xml", ex.bank_camt(rows, start, end, int(settings["division"])))

    def exact_sources(tenant_id: int, period: str) -> list[tuple[str, bytes]]:
        """Ledger and bank from Exact for the scheduler's automatic month (LEA-66). The ledger is required (its
        failure turns the month into a draft); a bank journal without entries for the month, or a failed bank read,
        leaves the month complete without a bank statement, logged, and the alert says the payouts are unchecked."""
        files = [exact_ledger(tenant_id, period)]
        try:
            files.append(exact_bank(tenant_id, period))
        except ex.ExactError as e:
            store.log(tenant_id, None, "exact_bank_skipped", {"period": period, "error": str(e)}, ok=False)
        return files
    store.exact_sources = exact_sources

    @app.get("/connect/exact")
    def connect_exact(request: Request):
        u = owner(request)
        if not ex.configured():
            return settings_page(request, u, error="Exact Online is not configured on this server (EXACT_CLIENT_ID / EXACT_CLIENT_SECRET).")
        state = ex.new_state()
        resp = RedirectResponse(ex.auth_url(str(request.url_for("exact_callback")).replace("http://", "https://")
                                            if request.headers.get("x-forwarded-proto") == "https" else str(request.url_for("exact_callback")), state), status_code=303)
        resp.set_cookie("exact_state", f"{state}:{u.id}", max_age=600, httponly=True, samesite="lax")
        return resp

    @app.get("/connect/exact/callback")
    def exact_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        u = owner(request)
        expected = request.cookies.get("exact_state", "")
        if error or not code or expected != f"{state}:{u.id}":
            store.log(u.tenant_id, u.id, "exact_connect_failed", {"error": error or "state mismatch"}, ok=False)
            return settings_page(request, u, error=f"Exact Online did not connect: {error or 'state mismatch, try again'}")
        redirect = str(request.url_for("exact_callback"))
        if request.headers.get("x-forwarded-proto") == "https":
            redirect = redirect.replace("http://", "https://")
        try:
            tokens = ex.exchange_code(code, redirect)
            client = ex.Exact(tokens, lambda t: None)
            me = client.me()
            current = int(me["CurrentDivision"])
            divisions = client.divisions(current)
            settings = {"division": current, "divisions": divisions, "user": me.get("FullName") or me.get("UserName"),
                        "connected": date.today().isoformat()}
            before = store.connector(u.tenant_id, "exact")       # a reconnect keeps the administration and its chart
            if before and before[1].get("division") in {d["code"] for d in divisions}:
                settings["division"] = before[1]["division"]
                if before[1].get("gl_accounts"):
                    settings["gl_accounts"] = before[1]["gl_accounts"]
        except ex.ExactError as e:
            store.log(u.tenant_id, u.id, "exact_connect_failed", {"error": str(e)}, ok=False)
            return settings_page(request, u, error=f"Exact Online did not connect: {e}")
        store.set_connector(u.tenant_id, u.id, "exact", json.dumps(client.tokens), settings)
        resp = RedirectResponse("/settings", status_code=303)
        resp.delete_cookie("exact_state")
        return resp

    @app.post("/settings/exact")
    def settings_exact(request: Request, division: str = Form(""), remove: str = Form(""), refresh_accounts: str = Form("")):
        u = owner(request)
        if remove:
            store.set_connector(u.tenant_id, u.id, "exact", None, {})
            return settings_page(request, u, saved=True)
        client, settings = exact_client(u.tenant_id)
        if not client:
            return settings_page(request, u, error="Exact Online is not connected.")
        if division:
            if int(division) not in {d["code"] for d in settings.get("divisions", [])}:
                return settings_page(request, u, error="Unknown administration.")
            settings["division"] = int(division)
            settings.pop("gl_accounts", None)
        if refresh_accounts or (division and "gl_accounts" not in settings):
            try:
                settings["gl_accounts"] = client.gl_accounts(int(settings["division"]))
            except ex.ExactError as e:
                return settings_page(request, u, error=f"Chart of accounts not loaded: {e}")
        store.set_connector(u.tenant_id, u.id, "exact", json.dumps(client.tokens), settings)
        return settings_page(request, u, saved=True)

    # ---- rules (LEA-71)
    def rules_page(request: Request, u, **ctx) -> HTMLResponse:
        labels = {c.value: BREAK_LABELS[c] for c in ORDER}
        allr = store.rules(u.tenant_id)
        for r in allr:
            r["text"] = rl.describe(r, labels)
        return page(request, "rules.html", proposed=[r for r in allr if r["status"] == "proposed"],
                    active=[r for r in allr if r["status"] == "active"],
                    other=[r for r in allr if r["status"] in ("rejected", "disabled")], labels=labels,
                    runs=len(store.history(u.tenant_id)), **ctx)

    @app.get("/rules", response_class=HTMLResponse)
    def rules_list(request: Request):
        u = current_user(request)
        n = store.refresh_proposals(u.tenant_id)
        return rules_page(request, u, notice=f"{n} new proposal(s) from your decisions." if n else None)

    @app.post("/rules/{rule_id}")
    def rules_set(request: Request, rule_id: str, status: str = Form(...)):
        u = owner(request)
        try:
            r = store.set_rule(u.tenant_id, u, rule_id, status)
        except ValueError as e:
            return rules_page(request, u, error=str(e))
        applied = 0
        if status == "active":            # pre-decide the open breaks of the runs already in the workspace
            for run_id, breaks, _ in store.history(u.tenant_id):
                applied += store.apply_rules(u.tenant_id, run_id, breaks)
        return rules_page(request, u, saved=True, notice=f"Rule {status}." + (f" Applied to {applied} open break(s) in existing runs." if applied else ""))

    @app.get("/audit", response_class=HTMLResponse)
    def audit_page(request: Request):
        u = current_user(request)
        return page(request, "audit.html", entries=store.audit_entries(u.tenant_id),
                    scheduler=getattr(store, "scheduler_status", None))

    return app
