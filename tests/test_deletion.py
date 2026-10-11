"""Linear LEA-55: delete a run, delete a workspace (and its data key)."""
import json
import re

import pytest
from sqlalchemy import select

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.hosted.app import create_hosted_app  # noqa: E402
from payrecon.hosted.db import blobs, decisions, runs, tenants, users  # noqa: E402

SECRET = "unit-test-secret-0123456789"
PW = "correct horse battery"


def signup(app, company, email):
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": company, "email": email, "password": PW}, follow_redirects=False)
    return c


def synthetic(c, seed):
    return c.post("/runs/synthetic", data={"seed": str(seed)}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]


def test_delete_run(tmp_path):
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    store = app.state.store
    a = signup(app, "Acme BV", "a@acme.test")
    r1, r2 = synthetic(a, 1), synthetic(a, 2)
    bid = json.loads(store.get_blob(1, r1, "breaks.json"))["breaks"][0]["id"]
    a.post(f"/runs/{r1}/decide", data={"break_id": bid, "action": "confirm"})
    assert "Delete this run" in a.get(f"/runs/{r1}").text
    assert "to confirm" in a.post(f"/runs/{r1}/delete", data={"confirm": "yes"}).text
    r = a.post(f"/runs/{r1}/delete", data={"confirm": "delete"})
    assert f"Run {r1} (2026-08) and its files are deleted" in r.text
    assert a.get(f"/runs/{r1}").status_code == 404 and a.get(f"/runs/{r2}").status_code == 200
    with store.engine.begin() as c:
        assert c.execute(select(blobs.c.id).where(blobs.c.run_id == r1)).first() is None
        assert c.execute(select(decisions.c.break_id).where(decisions.c.run_id == r1)).first() is None
        assert c.execute(select(blobs.c.id).where(blobs.c.run_id == r2)).first() is not None
    assert store.audit_entries(1)[0]["action"] == "run_deleted"
    # a member cannot delete; another tenant cannot delete
    z = signup(app, "Zeta BV", "z@zeta.test")
    assert z.post(f"/runs/{r2}/delete", data={"confirm": "delete"}).status_code == 404
    link = re.search(r"/invite/[A-Za-z0-9_-]+", a.post("/settings/invite", data={"email": "m@acme.test"}).text).group(0)
    m = TestClient(app, base_url="http://testserver")
    m.post(link, data={"password": PW})
    assert m.post(f"/runs/{r2}/delete", data={"confirm": "delete"}).status_code == 403
    # a run with booked entries stays
    store.record_booking(1, 1, r2, json.loads(store.get_blob(1, r2, "breaks.json"))["breaks"][0]["id"], "exact", 777, {"entry_number": 1})
    assert "booked in Exact Online" in a.post(f"/runs/{r2}/delete", data={"confirm": "delete"}).text
    assert a.get(f"/runs/{r2}").status_code == 200


def test_delete_workspace_destroys_key_and_data(tmp_path):
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    store = app.state.store
    a = signup(app, "Acme BV", "a@acme.test")
    z = signup(app, "Zeta BV", "z@zeta.test")
    ra, rz = synthetic(a, 1), synthetic(z, 1)
    key_before = store.tenant(1).data_key
    assert "Delete this workspace" in a.get("/settings").text
    assert "did not match" in a.post("/settings/delete-workspace", data={"company": "Acme", "password": PW}).text
    assert "did not match" in a.post("/settings/delete-workspace", data={"company": "Acme BV", "password": "wrong wrong wrong"}).text
    r = a.post("/settings/delete-workspace", data={"company": "Acme BV", "password": PW})
    assert "The workspace Acme BV and all its data are deleted" in r.text
    assert "Create an account" in a.get("/").text                        # signed out
    assert "wrong" in a.post("/login", data={"email": "a@acme.test", "password": PW}).text
    with store.engine.begin() as c:
        assert c.execute(select(users.c.id).where(users.c.tenant_id == 1)).first() is None
        assert c.execute(select(runs.c.id).where(runs.c.tenant_id == 1)).first() is None
        assert c.execute(select(blobs.c.id).where(blobs.c.tenant_id == 1)).first() is None
        t = c.execute(select(tenants).where(tenants.c.id == 1)).first()
    assert t.name == "deleted workspace" and t.data_key != key_before
    with pytest.raises(Exception):
        store.keys.tenant(t.data_key)                                     # no longer a wrapped key
    e = store.audit_entries(1)[0]
    assert e["action"] == "workspace_deleted" and e["details"]["runs"] == 1 and e["details"]["by"] == "a@acme.test" and e["who"] == ""
    # the other tenant is untouched; the email can sign up again
    assert z.get(f"/runs/{rz}").status_code == 200
    assert signup(app, "Acme again", "a@acme.test").get("/").text.count("Acme again") >= 1
