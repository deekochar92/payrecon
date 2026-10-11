"""Roadmap 6.5 / Linear LEA-72: the LLM layer writes prose only; every amount is checked against the engine."""
import json
from decimal import Decimal

import pytest

from payrecon import llm

LABELS = {"unexplained": "Unexplained", "fee_unbooked": "Fee unbooked"}
RUN = {"period": ["2026-08-01", "2026-08-31"], "as_of": "2026-09-05",
       "proofs": [{"psp": "stripe", "currency": "EUR", "opening": "100.00", "sales": "410.00", "refunds": "-50.00", "chargebacks": "0.00",
                   "fees": "-7.40", "other": "0.00", "payouts_arrived": "-352.60", "expected_closing": "100.00", "ledger_closing": "43.20",
                   "difference": "-56.80", "explained": "-56.80", "unexplained": "0.00", "in_transit": "0.00"}],
       "breaks": [{"id": "0:fee_unbooked:stripe:stripe", "class": "fee_unbooked", "psp": "stripe", "amount": "3.20", "explanation": "Stripe charged 7.40 in fees; 3.20 missing."},
                  {"id": "1:unexplained:stripe:ORD-9", "class": "unexplained", "psp": "stripe", "amount": "12.34", "explanation": "Sale ORD-9 booked at 112.34, PSP gross 100.00."},
                  {"id": "2:unexplained:mollie:x", "class": "unexplained", "psp": "mollie", "amount": "5.00", "explanation": "Refund posting J5 matches no PSP refund."}]}


def test_digest_prompt_and_figures():
    d = llm.digest(RUN, {"0:fee_unbooked:stripe:stripe": {"status": "confirmed"}}, LABELS)
    assert d["classes"] == {"Fee unbooked": {"count": 1, "open": 0, "amount": "3.20"}, "Unexplained": {"count": 2, "open": 2, "amount": "17.34"}}
    assert [u["break_id"] for u in d["unexplained"]] == ["1:unexplained:stripe:ORD-9", "2:unexplained:mollie:x"]
    p = llm.prompt(d)
    assert "2026-08-01 to 2026-08-31" in p and "ORD-9" in p and "hypotheses" in p
    f = llm.figures(d)
    assert {Decimal("410.00"), Decimal("56.80"), Decimal("17.34"), Decimal("12.34"), Decimal("100.00")} <= f


def test_amounts_are_found_in_every_common_notation():
    assert llm.amounts_in("€1,234.56 and 56,80 and -7.40 and 1.234,56 and 100 euro and 2026-08-31 and ORD-1005") == \
        [Decimal("1234.56"), Decimal("56.80"), Decimal("7.40"), Decimal("1234.56")]
    assert llm.verify("the gap of 56.80 equals the fee of 7.40", {Decimal("56.80"), Decimal("7.40")}) == []
    assert llm.verify("roughly 57.00 is missing", {Decimal("56.80")}) == ["57.00"]


def test_check_drops_text_with_invented_numbers():
    d = llm.digest(RUN, {}, LABELS)
    out = llm.check({"summary": "Stripe reconciles except 56.80, explained by the breaks below.",
                     "hypotheses": [{"break_id": "1:unexplained:stripe:ORD-9", "text": "ORD-9 was booked with VAT: 112.34 includes 12.34 of VAT on a 100.00 sale. Check the sales invoice."},
                                    {"break_id": "2:unexplained:mollie:x", "text": "Posting J5 is probably a refund of about 5.50 that Mollie refunded in September."},
                                    {"break_id": "9:nope", "text": "x"}]}, d)
    assert out["summary"].startswith("Stripe reconciles")
    assert list(out["hypotheses"]) == ["1:unexplained:stripe:ORD-9"]
    assert [x["reason"] for x in out["dropped"]] == ["amount(s) not from the engine: 5.50", "unknown break"]
    out = llm.check({"summary": "About 60.00 open.", "hypotheses": []}, d)
    assert out["summary"] == "" and out["dropped"][0]["reason"].startswith("summary mentions")


def test_hosted_explain_route_stores_checked_output(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from payrecon.hosted import llm as lm
    from payrecon.hosted.app import create_hosted_app
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", "unit-test-secret-0123456789")
    store = app.state.store
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    run_id = c.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "Month-end summary" not in c.get(f"/runs/{run_id}").text
    assert "not enabled on this server" in c.post(f"/runs/{run_id}/explain").text
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-used")
    assert "Write the summary" in c.get(f"/runs/{run_id}").text
    seen = {}

    def fake_complete(system, user, schema):
        seen["system"], seen["user"], seen["schema"] = system, user, schema
        d = json.loads(user.split("Unexplained items (write one hypothesis per break_id):\n", 1)[1].rsplit("\n\nReturn JSON", 1)[0])
        total = json.loads(user.split("Clearing-account proof per PSP", 1)[1].split(":\n", 1)[1].split("\n\nBreaks per class", 1)[0])[0]["sales"]
        return ({"summary": f"Sales of {total} reconcile; the breaks below explain the rest. Nothing is booked by this text.",
                 "hypotheses": [{"break_id": u["break_id"], "text": f"Check the {u['psp']} dashboard for {u['amount']}."} for u in d]
                 + [{"break_id": "x", "text": "invented 999.99"}]}, {"model": "test-model", "input_tokens": 10, "output_tokens": 5})
    monkeypatch.setattr(lm, "complete", fake_complete)
    r = c.post(f"/runs/{run_id}/explain", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("#summary")
    assert "never invent, round or recompute" in seen["system"] and seen["schema"] == llm.SCHEMA
    out = json.loads(store.get_blob(1, run_id, "llm.json"))
    assert out["usage"]["model"] == "test-model" and out["dropped"] == [{"break_id": "x", "reason": "unknown break"}]
    assert len(out["hypotheses"]) == out["unexplained"]
    page = c.get(f"/runs/{run_id}").text
    assert "reconcile; the breaks below explain the rest" in page and "Write it again" in page and "test-model" in page
    assert any(e["action"] == "explained" and e["details"]["input_tokens"] == 10 for e in store.audit_entries(1))
    monkeypatch.setattr(lm, "complete", lambda *a: (_ for _ in ()).throw(lm.LLMError("the model declined this request")))
    assert "AI summary failed: the model declined" in c.post(f"/runs/{run_id}/explain").text
