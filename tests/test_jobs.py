"""Linear LEA-68: background jobs for runs and draft completion; atomic claims; inline mode without a worker."""
import json
import re

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.hosted import jobs as jq  # noqa: E402
from payrecon.hosted.app import create_hosted_app  # noqa: E402

SECRET = "unit-test-secret-0123456789"


@pytest.fixture()
def hosted(tmp_path):
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    from payrecon.synth import generate
    generate(3, tmp_path / "m")
    files = [("files", (n, (tmp_path / "m" / n).read_bytes())) for n in ("stripe_payout_reconciliation.csv", "bank_camt053.xml", "exact_transactionlines.json")]
    return app, c, files


def test_worker_mode_queues_then_runs(hosted):
    app, c, files = hosted
    store = app.state.store
    store.worker_running = True                    # as if start_worker had been called; we drive it by hand
    r = c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}, files=files, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/jobs/")
    job_url = r.headers["location"]
    page = c.get(job_url).text
    assert "Queued" in page and 'http-equiv="refresh"' in page
    job = jq.get(store, 1, int(job_url.rsplit("/", 1)[1]))
    assert job["status"] == "queued" and job["kind"] == "run" and "payload" not in job
    assert c.get("/health").json()["jobs"] == {"queued": 1, "running": 0}
    # another tenant cannot see it
    z = TestClient(app, base_url="http://testserver")
    z.post("/signup", data={"company": "Zeta", "email": "z@zeta.test", "password": "correct horse battery"}, follow_redirects=False)
    assert z.get(job_url).status_code == 404
    # one worker pass performs it; a second pass finds nothing
    out = jq.work_once(store)
    assert out["ok"] and out["run_id"]
    assert jq.work_once(store) is None
    r = c.get(job_url, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{out['run_id']}"
    assert store.run_meta(1, out["run_id"])["stats"]["unexplained"] == 0
    # a bad file: the job fails with the detection table, and the job page shows it
    r = c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"},
               files=[("files", ("notes.txt", b"hello"))] + files[:1], follow_redirects=False)
    assert jq.work_once(store)["ok"] is False
    page = c.get(r.headers["location"]).text
    assert "notes.txt" in page and "unknown" in page.lower()
    # a crash inside a performer fails the job and is logged; the worker survives
    store.performers["run"] = lambda t, u, p: 1 / 0
    c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}, files=files, follow_redirects=False)
    out = jq.work_once(store)
    assert out["ok"] is False and "unexpected error (ZeroDivisionError)" in out["error"]
    assert any(e["action"] == "job_failed" and not e["ok"] for e in store.audit_entries(1))


def test_claim_is_atomic_and_drafts_complete_through_jobs(hosted, monkeypatch):
    app, c, files = hosted
    store = app.state.store
    j1 = jq.enqueue(store, 1, 1, "run", {"period": "2026-08", "as_of": "2026-09-07", "files": [], "stripe_fetch": False})
    j2 = jq.enqueue(store, 1, 1, "run", {"period": "2026-08", "as_of": "2026-09-07", "files": [], "stripe_fetch": False})
    a = jq.claim(store)
    b = jq.claim(store)
    assert a["id"] == j1 and b["id"] == j2 and a["status"] == "running" and jq.claim(store) is None
    assert jq.perform(store, a)["error"] == "Choose at least one file."
    assert jq.get(store, 1, j1)["status"] == "failed" and jq.get(store, 1, j2)["status"] == "running"
    # draft completion as a job (inline mode here)
    import payrecon.hosted.stripe as st
    from payrecon.hosted import schedule as sch
    from datetime import datetime, timezone
    monkeypatch.setattr(st, "check_key", lambda key: {"mode": "test", "report_type": st.REPORT_TYPE})
    c.post("/settings/stripe", data={"stripe_key": "rk_test_abc123"})
    c.post("/settings/schedule", data={"monthly_enabled": "1", "monthly_day": "3"})
    stripe_csv = files[0][1][1]
    done = sch.tick(store, datetime(2026, 9, 3, 9, tzinfo=timezone.utc), lambda k, s, e: stripe_csv)
    draft = done["drafts"][0]
    r = c.post(f"/runs/{draft}/complete", data={"as_of": "2026-09-07"}, files=files[1:], follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/runs/")
    new_id = r.headers["location"].rsplit("/", 1)[1]
    assert store.run_meta(1, new_id)["completed_from"] == draft
    assert jq.get(store, 1, 3)["kind"] == "complete" and jq.get(store, 1, 3)["status"] == "done"
    assert "Upload the bank statement" in c.post(f"/runs/{draft}/complete", data={"as_of": "2026-09-07"}).text
