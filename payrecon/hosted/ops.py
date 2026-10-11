"""Operations (Linear LEA-76): health check, host-independent backup and restore, and the restore drill.

- `/health` (app.py) answers from `health()`: database reachable, scheduler's last pass, email and Exact configured,
  the running commit. Render polls it; an uptime monitor can too. 503 when the database is gone.
- `dump` writes every table to one JSON file. Tenant data stays what it is in the database, ciphertext under the
  tenant keys, so the file is useless without PAYRECON_SECRET and safe to keep next to the managed backups.
  `restore` loads such a file into an empty database. `verify` decrypts one blob per tenant: the drill that proves
  a backup *and* the secret still fit together.

    DATABASE_URL=... PAYRECON_SECRET=... python -m payrecon.hosted.ops dump  backup.json
    DATABASE_URL=... PAYRECON_SECRET=... python -m payrecon.hosted.ops verify [backup.json]
    DATABASE_URL=... python -m payrecon.hosted.ops restore backup.json      (target database must be empty)
"""
from __future__ import annotations

import base64
import json
import os
import sys
from datetime import datetime, timezone

from sqlalchemy import insert, select, text

from .crypto import Keyring, decrypt
from .db import blobs, connect, metadata, tenants

FORMAT = "payrecon-backup-1"


def _enc(v):
    if isinstance(v, (bytes, bytearray)):
        return {"$b64": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, datetime):
        return {"$dt": v.isoformat()}
    return v


def _dec(v):
    if isinstance(v, dict) and len(v) == 1:
        if "$b64" in v:
            return base64.b64decode(v["$b64"])
        if "$dt" in v:
            d = datetime.fromisoformat(v["$dt"])
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return v


def dump(engine) -> dict:
    out = {"format": FORMAT, "at": datetime.now(timezone.utc).isoformat(), "tables": {}}
    with engine.begin() as c:
        for t in metadata.sorted_tables:
            rows = c.execute(select(t)).all()
            out["tables"][t.name] = [{k: _enc(v) for k, v in r._mapping.items()} for r in rows]
    return out


def restore(engine, data: dict) -> dict:
    if data.get("format") != FORMAT:
        raise ValueError(f"not a payrecon backup (format {data.get('format')!r})")
    counts = {}
    with engine.begin() as c:
        for t in metadata.sorted_tables:
            if c.execute(select(t).limit(1)).first():
                raise ValueError(f"target database is not empty (table {t.name}); restore into a fresh database")
        for t in metadata.sorted_tables:
            rows = [{k: _dec(v) for k, v in r.items()} for r in data["tables"].get(t.name, [])]
            if rows:
                c.execute(insert(t), rows)
            counts[t.name] = len(rows)
        if engine.dialect.name == "postgresql":            # sequences continue after the restored ids
            for t in metadata.sorted_tables:
                col = t.c.get("id")
                if col is not None and col.autoincrement is not False and col.type.python_type is int:
                    c.execute(text(f"SELECT setval(pg_get_serial_sequence('{t.name}', 'id'), "
                                   f"COALESCE((SELECT MAX(id) FROM {t.name}), 0) + 1, false)"))
    return counts


def verify(engine, secret: str, data: dict | None = None) -> dict:
    """One decrypted blob per tenant, from the database or from a dump: proves secret and data match."""
    keys = Keyring(secret)
    if data is None:
        with engine.begin() as c:
            ten = [dict(r._mapping) for r in c.execute(select(tenants)).all()]
            bl = [dict(r._mapping) for r in c.execute(select(blobs.c.tenant_id, blobs.c.name, blobs.c.ciphertext)).all()]
    else:
        ten = [{k: _dec(v) for k, v in r.items()} for r in data["tables"].get("tenants", [])]
        bl = [{k: _dec(v) for k, v in r.items()} for r in data["tables"].get("blobs", [])]
    result = {}
    for t in ten:
        f = keys.tenant(t["data_key"])                        # raises on a wrong secret
        sample = next((b for b in bl if b["tenant_id"] == t["id"]), None)
        result[t["name"]] = f"{sample['name']}: {len(decrypt(f, sample['ciphertext']))} bytes" if sample else "no blobs"
    return result


def health(store, state) -> tuple[dict, int]:
    """(body, status). The database check is the one that fails a deploy; the rest is information."""
    body = {"ok": True, "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "commit": (os.environ.get("RENDER_GIT_COMMIT") or "")[:12] or None,
            "database": "ok", "scheduler": getattr(store, "scheduler_status", None) or "not started",
            "worker": getattr(store, "worker_status", None) or ("inline" if not getattr(store, "worker_running", False) else "started"),
            "mail": bool(getattr(store, "mailer", None) and store.mailer.configured),
            "exact": bool(os.environ.get("EXACT_CLIENT_ID") and os.environ.get("EXACT_CLIENT_SECRET"))}
    try:
        with store.engine.connect() as c:
            c.execute(text("SELECT 1"))
        from .jobs import depth
        body["jobs"] = depth(store)
    except Exception as e:  # noqa: BLE001
        body.update(ok=False, database=f"error: {str(e).splitlines()[0][:160]}")
        return body, 503
    return body, 200


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in ("dump", "restore", "verify"):
        print(__doc__)
        return 2
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    engine = connect(url, wait_seconds=10)
    cmd = argv[0]
    if cmd == "dump":
        data = dump(engine)
        with open(argv[1], "w", encoding="utf-8") as f:
            json.dump(data, f)
        print(f"wrote {argv[1]}: " + ", ".join(f"{k} {len(v)}" for k, v in data["tables"].items() if v))
    elif cmd == "restore":
        with open(argv[1], encoding="utf-8") as f:
            counts = restore(engine, json.load(f))
        print("restored: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v))
    else:
        secret = os.environ.get("PAYRECON_SECRET")
        if not secret:
            print("PAYRECON_SECRET is not set", file=sys.stderr)
            return 2
        data = None
        if len(argv) > 1:
            with open(argv[1], encoding="utf-8") as f:
                data = json.load(f)
        for name, what in verify(engine, secret, data).items():
            print(f"{name}: {what}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
