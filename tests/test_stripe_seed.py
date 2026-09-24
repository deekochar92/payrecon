"""Offline checks of scripts/stripe_seed.py: the plan is deterministic and the form encoding matches
Stripe's bracket syntax. No network; the script refuses to run without a test key anyway."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("stripe_seed", Path(__file__).parent.parent / "scripts" / "stripe_seed.py")
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)


def test_plan_is_deterministic_and_shaped():
    a, b = seed.plan("2026-09-24", dispute=True), seed.plan("2026-09-24", dispute=True)
    assert a == b and len(a) == 11
    assert [p["currency"] for p in a[:10]].count("gbp") == 2
    assert a[-1]["payment_method"] == "pm_card_createDispute" and a[-1]["order_id"] == "ORD-2026092499"
    assert all(800 <= p["amount"] <= 25000 for p in a[:10])
    assert len({p["order_id"] for p in a}) == 11 and a[0]["order_id"] == "ORD-2026092401"
    assert seed.plan("2026-09-25") != seed.plan("2026-09-24")


def test_flatten_uses_stripe_bracket_syntax():
    assert seed.flatten({"amount": 100, "confirm": True, "payment_method_types": ["card"],
                         "metadata": {"order_id": "ORD-1", "skip": None},
                         "settings": {"payouts": {"schedule": {"interval": "daily"}}}}) == [
        ("amount", "100"), ("confirm", "true"), ("payment_method_types[0]", "card"),
        ("metadata[order_id]", "ORD-1"), ("settings[payouts][schedule][interval]", "daily")]


def test_refuses_live_keys():
    with pytest.raises(SystemExit):
        seed.Stripe("sk_live_abc")
    seed.Stripe("sk_test_abc")


def test_main_requires_key(monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    with pytest.raises(SystemExit):
        seed.main([])
