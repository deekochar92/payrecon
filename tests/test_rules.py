"""Roadmap 6.4 / Linear LEA-71: rules learned from decisions, replayed before activation, applied to new runs."""
import json

import pytest

from payrecon import rules as rl

B = lambda i, cls, psp, expl, amount="10.00": {"id": f"{i}:{cls}:{psp}:k{i}", "class": cls, "psp": psp,  # noqa: E731
                                                "explanation": expl, "amount": amount}


def test_signature_blanks_numbers_and_keeps_counterparties():
    a = B(1, "unknown_bank_credit", "stripe", "Bank credit of €1,234.56 on 3 Aug 2026 from PAYPAL EUROPE with text 'PP-1234 Settlement' is not a Stripe payout.")
    b = B(2, "unknown_bank_credit", "stripe", "Bank credit of €99.00 on 17 Aug 2026 from PAYPAL EUROPE with text 'PP-9981 Settlement' is not a Stripe payout.")
    c = B(3, "unknown_bank_credit", "stripe", "Bank credit of €99.00 on 17 Aug 2026 from ACME INSURANCE with text 'premium' is not a Stripe payout.")
    assert rl.signature(a) == rl.signature(b) != rl.signature(c)
    assert rl.normalise("ORD-1005 at €60.00 on 2026-08-31") == "ord# at # on #"


def test_propose_requires_unanimous_support_and_ignores_rule_made_decisions():
    runs = [
        ([B(1, "sale_unbooked", "stripe", "Sale ORD-1 of €60.00 is not booked."), B(2, "fee_unbooked", "mollie", "Mollie charged €7.40 in fees; none booked.")],
         {"1:sale_unbooked:stripe:k1": {"status": "confirmed"}, "2:fee_unbooked:mollie:k2": {"status": "dismissed", "comments": [{"text": "VAT"}]}}),
        ([B(3, "sale_unbooked", "stripe", "Sale ORD-2 of €12.00 is not booked."), B(4, "fee_unbooked", "mollie", "Mollie charged €1.00 in fees; none booked.")],
         {"3:sale_unbooked:stripe:k3": {"status": "confirmed"}, "4:fee_unbooked:mollie:k4": {"status": "confirmed"}}),
        ([B(5, "in_transit", "adyen", "Payout x left on 30 Aug and arrived 2 Sep.")], {"5:in_transit:adyen:k5": {"status": "dismissed", "rule": "abc"}}),
    ]
    props = rl.propose(runs)
    assert [p["class"] for p in props] == ["sale_unbooked"] and props[0]["support"] == 2 and props[0]["status_to"] == "confirmed"
    assert len(props[0]["examples"]) == 2 and props[0]["id"] == rl.rule_id(props[0]["signature"])
    assert rl.propose(runs, existing={props[0]["id"]}) == []
    assert rl.propose(runs, min_support=3) == []
    # a change-to rule carries the class
    runs2 = [([B(1, "unknown_bank_credit", "stripe", "from X")], {"1:unknown_bank_credit:stripe:k1": {"status": "changed", "new_class": "in_transit"}}),
             ([B(2, "unknown_bank_credit", "stripe", "from X")], {"2:unknown_bank_credit:stripe:k2": {"status": "changed", "new_class": "in_transit"}})]
    p = rl.propose(runs2)[0]
    assert p["status_to"] == "changed" and p["new_class"] == "in_transit"
    assert "re-classify it as In transit" in rl.describe(p, {"in_transit": "In transit"})
    # replay and apply
    rep = rl.replay(props[0], runs + [([B(9, "sale_unbooked", "stripe", "Sale ORD-9 of €1.00 is not booked.")], {"9:sale_unbooked:stripe:k9": {"status": "dismissed"}})])
    assert rep == {"covered": 3, "agree": 2, "disagree": 1, "disagreements": [{"id": "9:sale_unbooked:stripe:k9", "amount": "10.00", "decided": "dismissed", "new_class": None}]}
    made = rl.apply(props, [B(7, "sale_unbooked", "stripe", "Sale ORD-7 of €5.00 is not booked."), B(8, "sale_unbooked", "stripe", "x")],
                    {"8:sale_unbooked:stripe:k8": {"status": "open"}}, "2026-10-11T00:00:00")
    assert set(made) == {"7:sale_unbooked:stripe:k7"} and made["7:sale_unbooked:stripe:k7"]["rule"] == props[0]["id"]
    assert rl.apply(props, [B(7, "sale_unbooked", "stripe", "x")], {"7:sale_unbooked:stripe:k7": {"status": "dismissed"}}, "t") == {}


@pytest.fixture()
def hosted(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from payrecon.hosted.app import create_hosted_app
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", "unit-test-secret-0123456789")
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    return app, c


def test_hosted_rules_flow(hosted):
    app, c = hosted
    store = app.state.store
    runs = [c.post("/runs/synthetic", data={"seed": str(s)}, follow_redirects=False).headers["location"].rsplit("/", 1)[1] for s in (1, 2, 3)]
    assert "Nothing to propose yet" in c.get("/rules").text
    breaks = {rid: json.loads(store.get_blob(1, rid, "breaks.json"))["breaks"] for rid in runs}
    sigs = [{rl.signature(b) for b in bs} for bs in breaks.values()]
    shared = sorted(sigs[0] & sigs[1] & sigs[2])
    assert shared, "the synthetic months share at least one break shape"
    sig = shared[0]
    # dismiss every break of that shape on runs 1 and 2 ("we know this one"); run 3 stays open
    for rid in runs[:2]:
        for b in breaks[rid]:
            if rl.signature(b) == sig:
                c.post(f"/runs/{rid}/decide", data={"break_id": b["id"], "action": "dismiss", "comment": "known"})
    page = c.get("/rules").text
    assert "new proposal(s)" in page and "dismiss it" in page
    proposed = store.rules(1, "proposed")
    mine = next(r for r in proposed if r["signature"] == sig)
    assert mine["status_to"] == "dismissed" and mine["support"] >= 2 and mine["replay"]["disagree"] == 0
    assert mine["replay"]["covered"] >= mine["support"] + 1          # run 3's open break is covered too
    assert c.get("/rules").text.count('value="active">Accept') == len(proposed)   # idempotent on reload
    # accept: applied to run 3's open breaks now, and to every new run
    r = c.post(f"/rules/{mine['id']}", data={"status": "active"})
    open3 = [b["id"] for b in breaks[runs[2]] if rl.signature(b) == sig]
    assert "Rule active" in r.text and f"Applied to {len(open3)} open break(s)" in r.text
    assert all(store.decisions(runs[2])[bid] == {**store.decisions(runs[2])[bid], "status": "dismissed", "rule": mine["id"]} for bid in open3)
    new_run = c.post("/runs/synthetic", data={"seed": "1"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    auto = {k: v for k, v in store.decisions(new_run).items() if v.get("rule") == mine["id"]}
    assert auto and all(v["status"] == "dismissed" for v in auto.values())
    page = c.get(f"/runs/{new_run}").text
    assert "by rule" in page and f'data-count="dismissed">{len(auto)}<' in page
    assert any(e["action"] == "rules_applied" and e["details"]["decisions"] == len(auto) for e in store.audit_entries(1))
    # rule-made decisions do not feed new proposals; a person can overrule one (reopen) like any decision
    before = len(store.rules(1))
    c.get("/rules")
    assert len(store.rules(1)) == before
    bid = next(iter(auto))
    c.post(f"/runs/{new_run}/decide", data={"break_id": bid, "action": "reopen"})
    assert store.decisions(new_run)[bid]["status"] == "open" and "rule" not in store.decisions(new_run)[bid]
    # disable; unknown rule; a member can look but not change
    assert "Rule disabled" in c.post(f"/rules/{mine['id']}", data={"status": "disabled"}).text
    assert "no such rule" in c.post("/rules/zzz", data={"status": "active"}).text
    import re
    from fastapi.testclient import TestClient
    link = re.search(r"/invite/[A-Za-z0-9_-]+", c.post("/settings/invite", data={"email": "m@acme.test"}).text).group(0)
    m = TestClient(app, base_url="http://testserver")
    m.post(link, data={"password": "correct horse battery"})
    assert m.get("/rules").status_code == 200
    assert m.post(f"/rules/{mine['id']}", data={"status": "active"}).status_code == 403
