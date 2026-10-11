"""Linear LEA-56 (month in context) and LEA-70 (close the period, proof after booking)."""
import json
import re

import pytest

from payrecon import periods as pe

P = lambda psp, opening, closing: {"psp": psp, "opening": opening, "ledger_closing": closing, "expected_closing": closing, "difference": "0.00"}  # noqa: E731
B = lambda i, cls, psp, key, amount="10.00": {"id": f"{i}:{cls}:{psp}:{key}", "class": cls, "psp": psp, "key": key, "amount": amount, "explanation": "x"}  # noqa: E731


def test_context_opening_transit_and_carried():
    prev = {"proofs": [P("stripe", "100.00", "250.50"), P("mollie", "0.00", "40.00")],
            "breaks": [B(0, "in_transit", "stripe", "po_1"), B(1, "missing_payout", "mollie", "tr_9"), B(2, "in_transit", "adyen", "batch_3"),
                       B(3, "fee_unbooked", "stripe", "stripe"), B(4, "unknown_bank_credit", "stripe", "bank-77")],
            "decisions": {"2:in_transit:adyen:batch_3": {"status": "dismissed"}, "3:fee_unbooked:stripe:stripe": {"status": "confirmed"},
                          "4:unknown_bank_credit:stripe:bank-77": {"status": "open"}},
            "arrived_payouts": []}
    cur = {"proofs": [P("stripe", "250.50", "300.00"), P("mollie", "41.00", "50.00"), P("adyen", "0.00", "0.00")],
           "breaks": [B(0, "missing_payout", "mollie", "tr_9"), B(1, "unknown_bank_credit", "stripe", "bank-77"), B(2, "fee_unbooked", "stripe", "stripe")],
           "decisions": {}, "arrived_payouts": ["po_1", "po_2"]}
    ctx = pe.context(prev, cur)
    assert [(o["psp"], o["ok"], o["difference"]) for o in ctx["opening"]] == [("stripe", True, "0.00"), ("mollie", False, "1.00")]
    assert ctx["in_transit"] == [
        {"payout": "po_1", "psp": "stripe", "amount": "10.00", "was": "in_transit", "arrived": True, "still_open": False},
        {"payout": "tr_9", "psp": "mollie", "amount": "10.00", "was": "missing_payout", "arrived": False, "still_open": True}]
    assert {c["id"]: c["previous_status"] for c in ctx["carried"]} == {
        "0:missing_payout:mollie:tr_9": "open", "1:unknown_bank_credit:stripe:bank-77": "open", "2:fee_unbooked:stripe:stripe": "confirmed"}
    assert ctx["ok"] is False
    assert pe.context(None, cur) is None
    assert pe.previous_period("2026-01") == "2025-12" and pe.previous_period("2026-10") == "2026-09"
    assert pe.can_close(cur["breaks"], {}) == (False, 3)
    assert pe.can_close(cur["breaks"], {b["id"]: {"status": "dismissed"} for b in cur["breaks"]}) == (True, 0)


@pytest.fixture()
def hosted(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from payrecon.hosted.app import create_hosted_app
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", "unit-test-secret-0123456789")
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    return app, c


def decide_all(c, store, run_id, action="confirm"):
    for b in json.loads(store.get_blob(1, run_id, "breaks.json"))["breaks"]:
        c.post(f"/runs/{run_id}/decide", data={"break_id": b["id"], "action": action})


def test_close_reopen_and_context_between_months(hosted, tmp_path):
    app, c = hosted
    store = app.state.store
    aug = c.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    page = c.get(f"/runs/{aug}").text
    assert "Last month" not in page and "Close 2026-08" in page and "still open" in page and "Close period</button>" not in page
    assert "still need a decision" in c.post(f"/runs/{aug}/close").text
    decide_all(c, store, aug)
    page = c.get(f"/runs/{aug}").text
    assert "every break has a decision" in page and "Close period</button>" in page
    r = c.post(f"/runs/{aug}/close")
    assert "Period 2026-08 is closed" in r.text and "Decisions are locked" in r.text
    cl = store.closure(1, "2026-08")
    assert cl["run_id"] == aug and cl["email"] == "a@acme.test" and cl["data"]["breaks"] > 0 and cl["data"]["proofs"]
    assert "already closed" in c.post(f"/runs/{aug}/close").text
    bid = json.loads(store.get_blob(1, aug, "breaks.json"))["breaks"][0]["id"]
    assert "period is closed" in c.post(f"/runs/{aug}/decide", data={"break_id": bid, "action": "reopen"}).text
    assert store.decisions(aug)[bid]["status"] == "confirmed"
    assert "closes a period" in c.post(f"/runs/{aug}/delete", data={"confirm": "delete"}).text
    assert 'closed</span>' in c.get("/").text
    # September: the same files uploaded as 2026-09 (nothing in period, but the context wiring is exercised)
    from payrecon.synth import generate
    generate(3, tmp_path / "m")
    files = [("files", (n, (tmp_path / "m" / n).read_bytes())) for n in
             ("stripe_payout_reconciliation.csv", "mollie_settlements.json", "adyen_settlement_details.csv", "bank_camt053.xml", "exact_transactionlines.json")]
    r = c.post("/runs", data={"period": "2026-09", "as_of": "2026-10-05"}, files=files, follow_redirects=False)
    assert r.status_code == 303
    sep = r.headers["location"].rsplit("/", 1)[1]
    page = c.get(f"/runs/{sep}").text
    assert "Last month" in page and aug in page and "Closing last month" in page
    ctx_prev = store.run_json(1, aug)
    assert store.previous_run(1, "2026-09")["id"] == aug
    ctx = pe.context(ctx_prev, store.run_json(1, sep))
    assert ctx and len(ctx["opening"]) == 3 and ctx["in_transit"]            # August had in-transit payouts
    # reopen (owner), then a decision is possible again; member cannot close or reopen
    assert "Period reopened" in c.post(f"/runs/{aug}/reopen").text and store.closure(1, "2026-08") is None
    c.post(f"/runs/{aug}/decide", data={"break_id": bid, "action": "reopen"})
    assert store.decisions(aug)[bid]["status"] == "open"
    assert "not closed" in c.post(f"/runs/{aug}/reopen").text
    from fastapi.testclient import TestClient
    link = re.search(r"/invite/[A-Za-z0-9_-]+", c.post("/settings/invite", data={"email": "m@acme.test"}).text).group(0)
    m = TestClient(app, base_url="http://testserver")
    m.post(link, data={"password": "correct horse battery"})
    assert m.post(f"/runs/{aug}/close").status_code == 403 and "Close 2026-08" not in m.get(f"/runs/{aug}").text
    actions = [e["action"] for e in store.audit_entries(1)]
    assert "period_closed" in actions and "period_reopened" in actions


def test_recheck_reads_the_ledger_again(hosted, tmp_path, monkeypatch):
    app, c = hosted
    store = app.state.store
    import payrecon.hosted.app as hosted_app
    from payrecon.hosted import exact as ex
    import time
    monkeypatch.setenv("EXACT_CLIENT_ID", "cid")
    monkeypatch.setenv("EXACT_CLIENT_SECRET", "cs")
    store.set_connector(1, 1, "exact", json.dumps({"access_token": "at", "refresh_token": "rt", "expires_at": int(time.time()) + 600}),
                        {"division": 777, "divisions": [], "user": "Fin", "connected": "2026-10-11", "gl_accounts": []})
    from payrecon.synth import generate
    generate(3, tmp_path / "m")
    ledger = (tmp_path / "m" / "exact_transactionlines.json").read_bytes()
    monkeypatch.setattr(ex, "ledger_json", lambda client, div, accounts, start, end, gl_ids=None: ledger)
    files = [("files", (n, (tmp_path / "m" / n).read_bytes())) for n in
             ("stripe_payout_reconciliation.csv", "mollie_settlements.json", "adyen_settlement_details.csv", "bank_camt053.xml")]
    run_id = c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07", "exact_fetch": "1"}, files=files, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    assert "Re-check against the ledger now" in c.get(f"/runs/{run_id}").text
    r = c.post(f"/runs/{run_id}/recheck")
    assert "Proof against the ledger now" in r.text and r.text.count("<td class=\"num ") >= 3
    assert any(e["action"] == "rechecked" and set(e["details"]["differences"]) == {"stripe", "mollie", "adyen"} for e in store.audit_entries(1))
    # the same ledger again gives the same proofs as the stored run
    stored = {p["psp"]: p["difference"] for p in json.loads(store.get_blob(1, run_id, "breaks.json"))["proofs"]}
    again = {p["psp"]: str(p["difference"]) for p in store.recheck(1, run_id, ("exact_2026-08.json", ledger))}
    assert again == stored
    monkeypatch.setattr(ex, "ledger_json", lambda *a: (_ for _ in ()).throw(ex.ExactError("boom")))
    assert "Re-check failed: boom" in c.post(f"/runs/{run_id}/recheck").text
