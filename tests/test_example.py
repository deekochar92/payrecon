"""The worked example (hosted demo): figures a reader can check by hand, reached through the real loader and engine."""
from decimal import Decimal

import pytest

from payrecon import example
from payrecon.models import BreakClass


def test_example_numbers_match_the_hand_arithmetic():
    res = example.run()
    p, = res.proofs
    assert (p.opening, p.sales, p.refunds, p.fees, p.payouts_arrived) == (
        Decimal("100.00"), Decimal("410.00"), Decimal("-50.00"), Decimal("-7.40"), Decimal("-352.60"))
    assert p.expected_closing == Decimal("100.00") and p.ledger_closing == Decimal("43.20")
    assert p.difference == Decimal("-56.80") and p.explained == Decimal("-56.80") and p.unexplained == 0
    found = {(b.cls, b.amount, b.proof_effect) for b in res.breaks}
    assert found == {(BreakClass.SALE_UNBOOKED, Decimal("60.00"), Decimal("-60.00")),
                     (BreakClass.FEE_UNBOOKED, Decimal("3.20"), Decimal("3.20"))}
    assert res.stats["unexplained"] == 0 and res.stats["in_transit"] == 0
    a = example.arithmetic()
    assert a["expected"] == p.expected_closing and a["ledger_closing"] == p.ledger_closing
    assert a["missing_fee"] - a["missing_sale"] == p.difference


def test_payouts_equal_net_of_their_lines_and_bank_matches():
    for p in example.PAYOUTS:
        assert p.amount == sum(l.net for l in example.LINES if l.payout_id == p.payout_id)
    assert {b.amount for b in example.BANK} == {p.amount for p in example.PAYOUTS}


pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.web.demo import create_demo_app  # noqa: E402


def test_example_page_and_downloads():
    c = TestClient(create_demo_app())
    assert "worked example" in c.get("/").text
    page = c.get("/demo/example").text
    assert "Can you find the two mistakes" in page and "ORD-1005" in page and "€43.20" in page and "€-56.80" not in page
    assert "-€56.80" in page and "Sale unbooked" in page and "Fee unbooked" in page
    assert c.get("/demo/example/dataset.json").json()["format"] == "payrecon-dataset/1"
    csv = c.get("/demo/example/journal_entries.csv").text
    assert csv.count("\n") == 4 and "60,00" in csv and "3,20" in csv
    assert c.get("/demo/example/breaks.xlsx").content[:2] == b"PK"
    assert c.get("/demo/example/breaks.json").json()["stats"]["breaks"] == 2
    assert c.get("/demo/example/nope").status_code == 404
    assert c.get("/demo/7").status_code == 200  # numeric seeds still work after the new route
