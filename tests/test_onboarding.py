"""Linear LEA-82: the getting-started checklist on the workspace page."""
import pytest

from payrecon.hosted import onboarding as ob


def test_steps_are_ordered_and_finish_on_accounts_plus_real_run():
    items = ob.steps({})
    assert [s["key"] for s in items] == ["accounts", "psp", "ledger", "trial", "real", "team"]
    assert not any(s["done"] for s in items) and ob.next_step(items)["key"] == "accounts" and not ob.finished(items)
    items = ob.steps({"config_saved": True, "stripe": True, "synthetic_runs": 1, "real_runs": 1})
    assert ob.finished(items) and ob.next_step(items)["key"] == "ledger"
    assert ob.steps({"exact_available": True})[2]["title"] == "Connect Exact Online"
    assert ob.steps({})[2]["title"].startswith("Export the ledger") and ob.steps({})[2]["href"] is None
    assert ob.steps({"pending_invites": 1})[5]["done"] and ob.steps({"members": 2})[5]["done"]


def test_checklist_on_the_workspace_page(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from payrecon.hosted.app import create_hosted_app
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", "unit-test-secret-0123456789")
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    page = c.get("/").text
    assert "Getting started" in page and "0 of 6 done" in page and "next: <a href=\"/settings\">Check the chart of accounts" in page
    c.post("/settings", data={})                                   # saving the defaults counts
    c.post("/runs/synthetic", data={"seed": "1"})
    page = c.get("/").text
    assert "2 of 6 done" in page and "✓ <b>Check the chart of accounts" in page and "next: <a href=\"/settings\">Connect Stripe" in page
    # a real run plus saved accounts finishes the list
    from payrecon.synth import generate
    generate(3, tmp_path / "m")
    files = [("files", (n, (tmp_path / "m" / n).read_bytes())) for n in ("stripe_payout_reconciliation.csv", "bank_camt053.xml", "exact_transactionlines.json")]
    c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}, files=files)
    assert "Getting started" not in c.get("/").text
    # a fresh workspace can hide it; the hide survives other policy changes
    c2 = TestClient(app, base_url="http://testserver")
    c2.post("/signup", data={"company": "Beta BV", "email": "b@beta.test", "password": "correct horse battery"}, follow_redirects=False)
    assert "Getting started" in c2.get("/").text
    assert c2.post("/onboarding/dismiss", follow_redirects=False).status_code == 303
    assert "Getting started" not in c2.get("/").text
    c2.post("/settings/policy", data={})
    assert app.state.store.policy(2) == {"onboarding_dismissed": True, "require_2fa": False}
