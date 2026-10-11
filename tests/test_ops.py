"""Linear LEA-76: health endpoint, backup dump/restore/verify, error logging."""
import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.hosted import ops  # noqa: E402
from payrecon.hosted.app import create_hosted_app  # noqa: E402
from payrecon.hosted.db import connect  # noqa: E402

SECRET = "unit-test-secret-0123456789"


def test_health_and_error_logging(tmp_path, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abcdef1234567890")
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    c = TestClient(app, base_url="http://testserver", raise_server_exceptions=False)
    h = c.get("/health")
    assert h.status_code == 200
    body = h.json()
    assert body["ok"] and body["database"] == "ok" and body["commit"] == "abcdef123456" and body["scheduler"] == "not started"
    assert body["mail"] is False
    # an unexpected exception becomes a plain 500 page and an audit row for the user
    c.post("/signup", data={"company": "Acme", "email": "a@acme.test", "password": "correct horse battery"})
    store = app.state.store
    monkeypatch.setattr(store, "list_runs", lambda *a, **k: 1 / 0)
    r = c.get("/")
    assert r.status_code == 500 and "Something went wrong" in r.text and "ZeroDivisionError" not in r.text
    e = store.audit_entries(1)[0]
    assert e["action"] == "error" and not e["ok"] and "ZeroDivisionError" in e["details"]["error"]
    # database gone: 503
    store.engine.dispose()
    (tmp_path / "t.db").unlink()
    monkeypatch.setattr(store.engine, "connect", lambda: (_ for _ in ()).throw(RuntimeError("connection refused")))
    h = c.get("/health")
    assert h.status_code == 503 and h.json()["database"].startswith("error: connection refused")


def test_dump_restore_verify_round_trip(tmp_path, monkeypatch):
    app = create_hosted_app(f"sqlite:///{tmp_path}/a.db", SECRET)
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"})
    run_id = c.post("/runs/synthetic", data={"seed": "2"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    store = app.state.store
    data = ops.dump(store.engine)
    assert data["format"] == ops.FORMAT and len(data["tables"]["blobs"]) >= 3 and data["tables"]["runs"][0]["id"] == run_id
    # ciphertext in the dump, never plaintext
    text = json.dumps(data)
    assert "Clearing-account proof" not in text and "$b64" in text
    # the drill, from the live database and from the file
    assert ops.verify(store.engine, SECRET)["Acme BV"].endswith(" bytes")
    assert ops.verify(store.engine, SECRET, data)["Acme BV"].endswith(" bytes")
    with pytest.raises(Exception):
        ops.verify(store.engine, "wrong-secret-wrong-secret", data)
    # restore into a fresh database; the app reads it with the same secret
    out = tmp_path / "backup.json"
    out.write_text(json.dumps(data))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/b.db")
    monkeypatch.setenv("PAYRECON_SECRET", SECRET)
    assert ops.main(["restore", str(out)]) == 0
    assert ops.main(["verify", str(out)]) == 0
    app2 = create_hosted_app(f"sqlite:///{tmp_path}/b.db", SECRET)
    c2 = TestClient(app2, base_url="http://testserver")
    r = c2.post("/login", data={"email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Clearing-account proof" in c2.get(f"/runs/{run_id}").text
    # a non-empty target is refused; a foreign file is refused
    with pytest.raises(ValueError, match="not empty"):
        ops.restore(connect(f"sqlite:///{tmp_path}/b.db"), data)
    with pytest.raises(ValueError, match="not a payrecon backup"):
        ops.restore(connect(f"sqlite:///{tmp_path}/c.db"), {"format": "x"})
    out2 = tmp_path / "d.json"
    assert ops.main(["dump", str(out2)]) == 0 and json.loads(out2.read_text())["tables"]["users"]
    assert ops.main([]) == 2
