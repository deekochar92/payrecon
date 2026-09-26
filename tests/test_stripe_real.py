"""Roadmap 1.4 / 1.5: the real Stripe sandbox report against the seed script's ground truth.

Skips until a report exists. Two sources, in order:
  tests/fixtures/stripe_test_mode_itemized.csv      the final fixture: every seeded object must be in it
  stripe_seed_out/stripe_payout_reconciliation_itemized_7_*.csv   a download from the workflow: rows may still
                                                   be missing while payouts are pending, so coverage is reported
                                                   and only the rows present are checked
Ground truth: stripe_seed_out/stripe_seed_*.json (order ids, minor-unit amounts, currencies, Stripe ids).
"""
import json
from decimal import Decimal
from pathlib import Path

import pytest

from payrecon.detect import detect
from payrecon.models import LineType
from payrecon.parsers import parse_stripe

ROOT = Path(__file__).parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "stripe_test_mode_itemized.csv"
OUT = ROOT / "stripe_seed_out"


def _report() -> tuple[Path, bool]:
    if FIXTURE.exists():
        return FIXTURE, True
    downloads = sorted(OUT.glob("stripe_payout_reconciliation_itemized_7_*.csv"))
    if downloads:
        return downloads[-1], False
    pytest.skip("no Stripe sandbox report yet (run the 'stripe seed' workflow in mode report)")


def _truth() -> dict:
    t = {"payments": {}, "refunds": {}, "dispute": None}
    for p in sorted(OUT.glob("stripe_seed_*.json")):
        d = json.loads(p.read_text())
        for x in d["payments"]:
            t["payments"][x["order_id"]] = x
        for x in d["refunds"]:
            t["refunds"].setdefault(x["order_id"], []).append(x)
        if d.get("dispute"):
            t["dispute"] = d["dispute"]
    assert t["payments"], "no ground truth in stripe_seed_out/"
    return t


def _major(minor: int) -> Decimal:
    return (Decimal(minor) / 100).quantize(Decimal("0.01"))


def test_stripe_sandbox_report_matches_seed_ground_truth():
    path, strict = _report()
    truth = _truth()
    assert detect(path).kind == "stripe", "content detection must recognise the real report"
    lines, payouts = parse_stripe(path)
    assert lines, f"{path.name} has no rows: payouts have not been paid yet, run report again in a few days"

    # basic integrity of what the parser produced
    assert len({l.line_id for l in lines}) == len(lines), "balance_transaction_id must be unique"
    assert all(l.currency == "EUR" for l in lines), "settlement currency of this account is EUR"
    assert all(l.payout_id for l in lines), "the itemized payout report lists only paid-out transactions"
    for p in payouts:
        assert p.amount == sum(l.net for l in lines if l.payout_id == p.payout_id)

    charges = {l.merchant_reference: l for l in lines if l.type == LineType.CHARGE}
    refunds = {}
    for l in lines:
        if l.type == LineType.REFUND:
            refunds.setdefault(l.merchant_reference, []).append(l)
    disputes = [l for l in lines if l.type == LineType.CHARGEBACK]

    # every charge in the report must be one we seeded, with the right amount and currency
    assert charges, "no charge rows"
    for order, l in charges.items():
        x = truth["payments"].get(order) or (truth["dispute"] if truth["dispute"]["order_id"] == order else None)
        assert x, f"charge {order} in the report was not seeded"
        assert l.psp_reference == x["payment_intent"] or l.psp_reference.startswith("ch_"), (order, l.psp_reference)
        if x["currency"] == "eur":
            assert l.gross == _major(x["amount"]) and l.original_currency is None, (order, l)
        else:
            assert l.original_currency == x["currency"].upper() and l.original_amount == _major(x["amount"]), (order, l)
            assert l.gross > 0 and l.gross != _major(x["amount"]), "GBP charge settles in EUR at Stripe's rate"
        assert l.fee > 0, f"charge {order} carries no Stripe fee"

    # refunds present must match their seed record (full = whole amount, partial = the recorded amount)
    for order, ls in refunds.items():
        assert order in truth["refunds"], f"refund of {order} was not seeded"
        seeded = truth["refunds"][order]
        if seeded[0]["currency"] == "eur":
            assert {-l.gross for l in ls} == {_major(x["amount"]) for x in seeded}, (order, ls)
        else:
            assert all(l.original_currency == "GBP" and l.gross < 0 for l in ls), (order, ls)

    for l in disputes:
        assert truth["dispute"] and l.merchant_reference == truth["dispute"]["order_id"], l
        assert l.gross < 0

    # coverage: strict for the committed fixture, informative for an early download
    missing_charges = set(truth["payments"]) - set(charges)
    missing_refunds = set(truth["refunds"]) - set(refunds)
    print(f"\n{path.name}: {len(lines)} rows, {len(payouts)} payouts; charges {len(charges)}/{len(truth['payments'])}, "
          f"refunds {len(refunds)}/{len(truth['refunds'])}, dispute {'yes' if disputes else 'no'}")
    if strict:
        assert not missing_charges, f"charges missing from the fixture: {sorted(missing_charges)}"
        assert not missing_refunds, f"refunds missing from the fixture: {sorted(missing_refunds)}"
        assert disputes, "the disputed charge is missing from the fixture"
