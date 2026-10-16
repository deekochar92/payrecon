"""Sandbox test data from the hosted app: the same payments `scripts/stripe_seed.py` creates, run from Settings.

The owner cannot always run the script on a machine of their own, and a key must never travel through a chat
or a repository; so a workspace whose Stripe connection is in test mode gets a button that seeds the sandbox
with the connected key. The key then has to be able to create payments (the sandbox's secret key, sk_test_,
or a restricted key with Payment Intents and Refunds: Write); live keys are refused twice, here and by the
button only being shown for test mode.

Idempotency keys are the script's (`payrecon-<label>-pi-<n>`, `payrecon-<label>-re-<pi>-<full|part>`), so a
day seeded from either side is never seeded twice; a run on an already seeded day creates nothing and says so.
One run is one day's payout: ~10 card payments (every fifth in GBP, settled in EUR), one full and one partial
refund of earlier seeded payments (so a refund lands in a later month than its sale), and, when the sandbox
has no seeded payments yet, one charge that Stripe disputes at once. Stripe's test payment-method tokens are
used, never card numbers.
"""
from __future__ import annotations

import random
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .stripe import StripeError, _call

PAYMENTS_PER_RUN = 10


def run_label(now: datetime | None = None) -> str:
    """The owner's calendar day in Europe/Amsterdam, as the script labels its runs."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(ZoneInfo("Europe/Amsterdam")).date().isoformat()


def plan(label: str, n_payments: int = PAYMENTS_PER_RUN, gbp_every: int = 5, dispute: bool = False) -> list[dict]:
    """Deterministic payments for one run; must stay identical to scripts/stripe_seed.py's plan (a test checks)."""
    rng = random.Random(label)
    digits = "".join(ch for ch in label if ch.isdigit()) or "0"
    out = []
    for i in range(1, n_payments + 1):
        gbp = i % gbp_every == 0
        out.append({"order_id": f"ORD-{digits}{i:02d}", "currency": "gbp" if gbp else "eur",
                    "amount": rng.randint(800, 25000), "payment_method": "pm_card_bypassPending",
                    "description": f"Order ORD-{digits}{i:02d}"})
    if dispute:
        out.append({"order_id": f"ORD-{digits}99", "currency": "eur", "amount": rng.randint(3000, 9000),
                    "payment_method": "pm_card_createDispute", "description": f"Order ORD-{digits}99 (disputed)"})
    return out


def refund_key(label: str, payment_intent: str, full: bool) -> str:
    return f"payrecon-{label}-re-{payment_intent}-{'full' if full else 'part'}"


def _seeded(key: str) -> list[dict]:
    """Seeded payment intents the sandbox already holds (newest first), refundable or not."""
    res = _call(key, "GET", "/payment_intents", {"limit": 100})
    return [pi for pi in res.get("data", []) if (pi.get("metadata") or {}).get("payrecon_seed") == "1"]


def seed_sandbox(key: str, label: str | None = None, n_payments: int = PAYMENTS_PER_RUN) -> dict:
    """Creates one day's test data on the sandbox and reports what was created; never on a live key."""
    if not key.startswith(("sk_test_", "rk_test_")):
        raise StripeError("the connected key is not a test key; sandbox data is only created in test mode")
    label = label or run_label()
    earlier = _seeded(key)
    if any((pi.get("metadata") or {}).get("run") == label for pi in earlier):
        return {"label": label, "already": True, "payments": 0, "gbp": 0, "refunds": 0, "dispute": False}
    acct = _call(key, "GET", "/account")
    schedule = ((acct.get("settings") or {}).get("payouts") or {}).get("schedule") or {}
    refundable = [pi for pi in earlier if pi.get("status") == "succeeded"
                  and (pi.get("metadata") or {}).get("refunded") != "1" and (pi.get("metadata") or {}).get("disputed") != "1"]
    payments = plan(label, n_payments, dispute=not earlier)
    created = []
    for i, p in enumerate(payments, start=1):
        disputed = p["payment_method"] == "pm_card_createDispute"
        pi = _call(key, "POST", "/payment_intents", {
            "amount": p["amount"], "currency": p["currency"], "confirm": "true", "payment_method": p["payment_method"],
            "payment_method_types": ["card"], "description": p["description"],
            "metadata": {"order_id": p["order_id"], "payrecon_seed": "1", "run": label, "disputed": "1" if disputed else None},
        }, idem=f"payrecon-{label}-pi-{i}")
        if not disputed:
            created.append(pi)
    targets = refundable[:2] or [c for c in created if c.get("currency") == "eur"][:1]
    refunds = 0
    for j, pi in enumerate(targets, start=1):
        full = j == 1
        amount = pi["amount"] if full else max(100, pi["amount"] // 3)
        _call(key, "POST", "/refunds", {"payment_intent": pi["id"], "amount": amount,
                                        "metadata": {"order_id": (pi.get("metadata") or {}).get("order_id"), "payrecon_seed": "1",
                                                     "partial": None if full else "1"}},
              idem=refund_key(label, pi["id"], full))
        _call(key, "POST", f"/payment_intents/{pi['id']}", {"metadata": {"refunded": "1"}}, idem=f"payrecon-{label}-flag-{pi['id']}")
        refunds += 1
    return {"label": label, "already": False, "payments": len(created), "gbp": sum(p["currency"] == "gbp" for p in payments),
            "refunds": refunds, "refunds_of_earlier": bool(refundable), "dispute": not earlier,
            "payout_schedule": schedule.get("interval"), "account": acct.get("id"),
            "payouts_enabled": acct.get("payouts_enabled", True),
            "payouts_disabled_reason": (acct.get("requirements") or {}).get("disabled_reason")}


def describe(r: dict) -> str:
    if r["already"]:
        return (f"The sandbox already has the test payments of {r['label']}; one run per day, so come back "
                f"tomorrow for another payout.")
    parts = [f"{r['payments']} payments ({r['gbp']} in GBP)"]
    if r["refunds"]:
        parts.append(f"{r['refunds']} refund{'s' if r['refunds'] > 1 else ''} of "
                     f"{'earlier' if r.get('refunds_of_earlier') else 'today'}'s payments")
    if r["dispute"]:
        parts.append("1 disputed charge")
    text = f"Created {', '.join(parts)} in the Stripe sandbox for {r['label']}. They pay out on the next business day"
    if r.get("payout_schedule") and r["payout_schedule"] != "daily":
        text += (f"; the sandbox's payout schedule is {r['payout_schedule']}, not daily, so change it in the Stripe "
                 f"Dashboard (Settings > Payouts) or the report will not list them")
    if r.get("payouts_enabled") is False:
        reason = r.get("payouts_disabled_reason") or "no reason given"
        text += (f". Stripe has payouts switched off for this sandbox ({reason}): the money stays in the available balance, "
                 f"no automatic payout happens and the payout report stays empty. Open the task banner in the Stripe "
                 f"Dashboard (Balances > View task) and complete it; payouts resume with the next daily cycle")
    return text + "."
