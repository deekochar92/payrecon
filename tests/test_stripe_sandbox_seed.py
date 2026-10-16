"""Sandbox seeding from Settings (the script's data, created with the workspace's own test key)."""
import importlib.util
from pathlib import Path

import pytest

import payrecon.hosted.seed as seed
import payrecon.hosted.stripe as st
from tests.test_hosted import app, client_for  # noqa: F401 - the app fixture

spec = importlib.util.spec_from_file_location("stripe_seed_script", Path(__file__).parent.parent / "scripts" / "stripe_seed.py")
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def test_plan_and_keys_match_the_script():
    for label in ("2026-10-12", "2026-10-13"):
        assert seed.plan(label) == script.plan(label)
        assert seed.plan(label, dispute=True) == script.plan(label, dispute=True)
        assert seed.refund_key(label, "pi_1", True) == script.refund_key(label, "pi_1", True)
    assert seed.run_label(script.datetime(2026, 10, 12, 22, 30, tzinfo=script.timezone.utc)) == "2026-10-13"


class FakeStripe:
    """Records every call; answers like a sandbox that already holds two seeded, refundable payments."""

    def __init__(self, earlier=True, fail=None, account=None):
        self.calls, self.earlier, self.fail, self.account = [], earlier, fail, account or {}
        self.pis = [{"id": "pi_old1", "amount": 5000, "currency": "eur", "status": "succeeded",
                     "metadata": {"payrecon_seed": "1", "order_id": "ORD-2026091201", "run": "2026-09-12"}},
                    {"id": "pi_old2", "amount": 9000, "currency": "eur", "status": "succeeded",
                     "metadata": {"payrecon_seed": "1", "order_id": "ORD-2026091202", "run": "2026-09-12"}}] if earlier else []

    def __call__(self, key, method, path, params=None, raw=False, idem=None):
        self.calls.append((method, path, params or {}, idem))
        if self.fail:
            raise st.StripeError(self.fail)
        if path == "/payment_intents" and method == "GET":
            return {"data": self.pis}
        if path == "/account":
            return {"id": "acct_1", "settings": {"payouts": {"schedule": {"interval": "daily"}}}, **self.account}
        if path == "/payment_intents":
            pi = {"id": f"pi_new{len(self.calls)}", "amount": params["amount"], "currency": params["currency"],
                  "status": "succeeded", "metadata": params["metadata"]}
            self.pis.insert(0, pi)
            return pi
        return {"id": "ok"}


def test_seed_creates_one_day_with_the_scripts_idempotency_keys(monkeypatch):
    fake = FakeStripe()
    monkeypatch.setattr(seed, "_call", fake)
    r = seed.seed_sandbox("sk_test_x", label="2026-10-12")
    assert r["payments"] == 10 and r["gbp"] == 2 and r["refunds"] == 2 and r["refunds_of_earlier"] and not r["dispute"]
    posts = [c for c in fake.calls if c[0] == "POST"]
    pis = [c for c in posts if c[1] == "/payment_intents"]
    assert [c[3] for c in pis] == [f"payrecon-2026-10-12-pi-{i}" for i in range(1, 11)]
    assert pis[0][2]["metadata"] == {"order_id": "ORD-2026101201", "payrecon_seed": "1", "run": "2026-10-12", "disputed": None}
    assert pis[0][2]["confirm"] == "true" and pis[4][2]["currency"] == "gbp"
    refunds = [c for c in posts if c[1] == "/refunds"]
    assert [c[3] for c in refunds] == ["payrecon-2026-10-12-re-pi_old1-full", "payrecon-2026-10-12-re-pi_old2-part"]
    assert refunds[0][2]["amount"] == 5000 and refunds[1][2]["amount"] == 3000
    assert "Created 10 payments (2 in GBP), 2 refunds of earlier's payments" in seed.describe(r)
    # the same day again: nothing is created, and the owner is told
    again = seed.seed_sandbox("sk_test_x", label="2026-10-12")
    assert again["already"] and again["payments"] == 0 and "come back tomorrow" in seed.describe(again)
    assert not [c for c in fake.calls[len(posts) + 2:] if c[0] == "POST"]


def test_first_seed_adds_the_dispute_and_refunds_its_own_payment(monkeypatch):
    fake = FakeStripe(earlier=False)
    monkeypatch.setattr(seed, "_call", fake)
    r = seed.seed_sandbox("rk_test_x", label="2026-10-12")
    assert r["dispute"] and r["payments"] == 10 and r["refunds"] == 1 and not r["refunds_of_earlier"]
    pis = [c for c in fake.calls if c[0] == "POST" and c[1] == "/payment_intents"]
    assert len(pis) == 11 and pis[-1][2]["payment_method"] == "pm_card_createDispute" and pis[-1][2]["metadata"]["disputed"] == "1"
    assert "1 disputed charge" in seed.describe(r) and "refund of today's payments" in seed.describe(r)


def test_live_keys_are_refused(monkeypatch):
    monkeypatch.setattr(seed, "_call", lambda *a, **k: pytest.fail("must not call Stripe"))
    with pytest.raises(st.StripeError):
        seed.seed_sandbox("sk_live_x")


def test_settings_button_only_in_test_mode_and_reports_the_result(app, monkeypatch):
    a = client_for(app, "Acme BV", "a@acme.test")
    assert "Sandbox data needs" in a.post("/settings/stripe/seed").text
    monkeypatch.setattr(st, "check_key", lambda key: {"mode": "live", "report_type": st.REPORT_TYPE, "data_available_end": 1})
    r = a.post("/settings/stripe", data={"stripe_key": "rk_live_abc123"})
    assert "Connected" in r.text and "Sandbox test data" not in r.text
    assert "Sandbox data needs" in a.post("/settings/stripe/seed").text
    monkeypatch.setattr(st, "check_key", lambda key: {"mode": "test", "report_type": st.REPORT_TYPE, "data_available_end": 1})
    r = a.post("/settings/stripe", data={"stripe_key": "sk_test_abc123"})
    assert "Sandbox test data" in r.text and "Create today's test payments" in r.text
    fake = FakeStripe()
    monkeypatch.setattr(seed, "_call", fake)
    r = a.post("/settings/stripe/seed")
    assert "Created 10 payments (2 in GBP), 2 refunds" in r.text and "sk_test_abc123" not in r.text
    assert any(c[0] == "POST" and c[1] == "/payment_intents" for c in fake.calls)
    with app.state.store.engine.begin() as c:
        from payrecon.hosted.db import audit
        from sqlalchemy import select
        rows = [x.action for x in c.execute(select(audit)).all()]
    assert "stripe_seeded" in rows
    monkeypatch.setattr(seed, "_call", FakeStripe(fail="HTTP 403: This API key does not have the required permissions"))
    r = a.post("/settings/stripe/seed")
    assert "cannot create payments" in r.text and "sk_test_" in r.text


def test_seed_warns_when_stripe_has_payouts_switched_off(monkeypatch):
    """2026-10-16: the sandbox had 2,023.15 available and no payout since 29 Sep; Stripe had paused payouts behind a
    'we need additional information' task. The seed notice now says so instead of promising a payout tomorrow."""
    fake = FakeStripe(account={"payouts_enabled": False, "requirements": {"disabled_reason": "requirements.past_due"}})
    monkeypatch.setattr(seed, "_call", fake)
    r = seed.seed_sandbox("sk_test_x", label="2026-10-16")
    assert r["payouts_enabled"] is False and r["payouts_disabled_reason"] == "requirements.past_due"
    text = seed.describe(r)
    assert "payouts switched off for this sandbox (requirements.past_due)" in text and "View task" in text
    ok = FakeStripe(account={"payouts_enabled": True})
    monkeypatch.setattr(seed, "_call", ok)
    assert "switched off" not in seed.describe(seed.seed_sandbox("sk_test_x", label="2026-10-17"))
