from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from payrecon.config import Config
from payrecon.engine import reconcile
from payrecon.evaluate import score
from payrecon.load import load_folder
from payrecon.models import BreakClass, Category, LedgerPosting
from payrecon.synth import generate

START, END, AS_OF = date(2026, 8, 1), date(2026, 8, 31), date(2026, 9, 7)


@pytest.fixture(scope="module")
def month(tmp_path_factory):
    d = tmp_path_factory.mktemp("m")
    truth = generate(11, d)
    return truth, load_folder(d)


def test_finds_every_planted_break(month):
    truth, ds = month
    res = reconcile(ds, START, END, AS_OF)
    sc = score(res, truth)
    assert all(v["fn"] == 0 and v["fp"] == 0 and v["amount_errors"] == 0 for v in sc.values()), sc


def test_proof_is_fully_explained(month):
    _, ds = month
    for p in reconcile(ds, START, END, AS_OF).proofs:
        assert p.unexplained == 0
        assert p.difference == p.explained


def test_every_entry_balances(month):
    _, ds = month
    for b in reconcile(ds, START, END, AS_OF).breaks:
        if b.entry:
            assert b.entry.balanced(), b


def test_many_to_one_bank_credit_is_matched(month):
    truth, ds = month
    res = reconcile(ds, START, END, AS_OF)
    m2o = [m for m in res.matches if m.rule == "many_to_one"]
    assert m2o and set(truth["many_to_one"]) <= {p for m in m2o for p in m.left}


def test_deterministic(month):
    _, ds = month
    a = reconcile(ds, START, END, AS_OF)
    b = reconcile(ds, START, END, AS_OF)
    assert [(x.cls, x.key, x.amount) for x in a.breaks] == [(x.cls, x.key, x.amount) for x in b.breaks]


def test_stray_ledger_posting_surfaces_as_unexplained(month):
    _, ds = month
    stray = LedgerPosting("X1", "1105", date(2026, 8, 15), Decimal("-99.99"), "EUR", "", "Correctie", Category.OTHER)
    res = reconcile(replace(ds, ledger=ds.ledger + [stray]), START, END, AS_OF)
    un = [b for b in res.breaks if b.cls == BreakClass.UNEXPLAINED and b.psp == "stripe"]
    assert un and sum(b.proof_effect for b in un) == Decimal("-99.99")


def test_missing_bank_statement_marks_everything_in_transit_or_missing(month):
    _, ds = month
    res = reconcile(replace(ds, bank=[]), START, END, AS_OF)
    classes = {b.cls for b in res.breaks}
    assert BreakClass.MISSING_PAYOUT in classes
