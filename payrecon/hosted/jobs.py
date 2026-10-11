"""Background jobs (Linear LEA-68): report pulls and reconciliations outside the web request.

A job row holds the tenant, the kind, an encrypted payload (uploaded files, form fields) and the result. One
worker thread per web instance claims jobs with an atomic status flip (`queued` -> `running` where still
queued), so two instances never run the same job; a claim that lost the race simply moves on. The browser
is sent to a progress page that refreshes until the job is done (then to the run) or failed (then back with
the error). Without a worker (development, tests) a job is performed inline in the request, so the product
behaves the same either way; `create_hosted_app(worker=True)` (the Render entry point) starts the thread.
"""
from __future__ import annotations

import base64
import json
import threading
import time
import traceback
from datetime import datetime, timezone

from sqlalchemy import insert, select, update

from .crypto import decrypt, encrypt
from .db import jobs

STATES = ("queued", "running", "done", "failed")


def _now():
    return datetime.now(timezone.utc)


def pack_files(files: list[tuple[str, bytes]]) -> list[dict]:
    return [{"name": n, "b64": base64.b64encode(d).decode()} for n, d in files]


def unpack_files(items: list[dict]) -> list[tuple[str, bytes]]:
    return [(i["name"], base64.b64decode(i["b64"])) for i in items]


def enqueue(store, tenant_id: int, user_id: int | None, kind: str, payload: dict) -> int:
    blob = encrypt(store._fernet(tenant_id), json.dumps(payload).encode())
    with store.engine.begin() as c:
        return c.execute(insert(jobs).values(tenant_id=tenant_id, kind=kind, status="queued", payload=blob, result_json="{}",
                                             created_by=user_id, created_at=_now(), attempts=0)).inserted_primary_key[0]


def get(store, tenant_id: int, job_id: int) -> dict | None:
    with store.engine.begin() as c:
        row = c.execute(select(jobs).where(jobs.c.id == job_id, jobs.c.tenant_id == tenant_id)).first()
    if not row:
        return None
    d = dict(row._mapping)
    d["result"] = json.loads(d.pop("result_json") or "{}")
    d.pop("payload", None)
    return d


def claim(store) -> dict | None:
    """The oldest queued job, flipped to running by this worker, or None. Atomic by the conditional update."""
    with store.engine.begin() as c:
        for _ in range(5):
            row = c.execute(select(jobs.c.id).where(jobs.c.status == "queued").order_by(jobs.c.id).limit(1)).first()
            if not row:
                return None
            n = c.execute(update(jobs).where(jobs.c.id == row.id, jobs.c.status == "queued")
                          .values(status="running", started_at=_now(), attempts=jobs.c.attempts + 1)).rowcount
            if n == 1:
                full = c.execute(select(jobs).where(jobs.c.id == row.id)).first()
                return dict(full._mapping)
    return None


def finish(store, job_id: int, ok: bool, result: dict) -> None:
    with store.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id == job_id).values(status="done" if ok else "failed", finished_at=_now(),
                                                                 result_json=json.dumps(result, default=str)))


def perform(store, job: dict) -> dict:
    """Runs one claimed job to its final state and returns the result it stored."""
    payload = json.loads(decrypt(store._fernet(job["tenant_id"]), job["payload"]))
    performer = store.performers.get(job["kind"])
    try:
        if not performer:
            raise ValueError(f"unknown job kind {job['kind']}")
        result = performer(job["tenant_id"], job["created_by"], payload)
        finish(store, job["id"], True, result)
        return {"ok": True, **result}
    except ValueError as e:                        # the kind of failure the user fixes (bad file, no connection)
        result = {"error": str(e), **getattr(e, "extra", {})}
        finish(store, job["id"], False, result)
        return {"ok": False, **result}
    except Exception as e:  # noqa: BLE001 - anything else is logged, the job fails, the worker lives on
        print(f"job {job['id']} ({job['kind']}) crashed: {traceback.format_exc()}", flush=True)
        store.log(job["tenant_id"], job["created_by"], "job_failed", {"job": job["id"], "kind": job["kind"], "error": f"{type(e).__name__}: {str(e)[:200]}"}, ok=False)
        result = {"error": f"unexpected error ({type(e).__name__}); it is logged"}
        finish(store, job["id"], False, result)
        return {"ok": False, **result}


def work_once(store) -> dict | None:
    job = claim(store)
    return perform(store, job) if job else None


def run_inline(store, job_id: int) -> dict:
    """No worker: perform the job in the request. The row still records what happened."""
    with store.engine.begin() as c:
        row = c.execute(select(jobs).where(jobs.c.id == job_id)).first()
    job = dict(row._mapping)
    with store.engine.begin() as c:
        c.execute(update(jobs).where(jobs.c.id == job_id).values(status="running", started_at=_now(), attempts=1))
    return perform(store, job)


def depth(store) -> dict:
    with store.engine.begin() as c:
        rows = c.execute(select(jobs.c.status).where(jobs.c.status.in_(("queued", "running")))).all()
    return {"queued": sum(r.status == "queued" for r in rows), "running": sum(r.status == "running" for r in rows)}


def start_worker(store, interval_seconds: float = 2.0) -> threading.Thread:
    def loop():
        while True:
            try:
                did = work_once(store)
                store.worker_status = {"last_poll": _now().isoformat(timespec="seconds"), "last_job": bool(did)}
            except Exception as e:  # noqa: BLE001
                print(f"worker: {e}", flush=True)
            if not getattr(store, "worker_status", {}).get("last_job"):
                time.sleep(interval_seconds)
    t = threading.Thread(target=loop, name="payrecon-worker", daemon=True)
    t.start()
    store.worker_running = True
    return t
