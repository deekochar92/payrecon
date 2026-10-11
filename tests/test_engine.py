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


def test_unreferenced_sale_posting_matches_its_charge_by_amount_and_date(month):
    """A sale booked without the order number (by hand, or by payrecon into a ledger with no reference pattern,
    as on the trial administration 2026-10-11) still matches when amount and date single it out. The day is made
    busy enough that the daily-total fallback cannot explain it, so the amount + date rule has to."""
    from collections import Counter, defaultdict
    from payrecon.models import LineType
    _, ds = month
    cfg = Config()
    acct = cfg.clearing_accounts["stripe"]
    charges = [l for l in ds.lines if l.psp == "stripe" and l.type == LineType.CHARGE]
    posts_by_ref = {x.reference: x for x in ds.ledger if x.account == acct and x.category == Category.SALE and x.reference}
    by_day = defaultdict(list)
    for c in charges:
        if c.merchant_reference in posts_by_ref:
            by_day[c.event_date].append(c)
    day, cs = next((d, cs) for d, cs in sorted(by_day.items()) if len(cs) >= 6)
    amounts = Counter(c.gross for c in cs)
    target = next(c for c in cs if amounts[c.gross] == 1)
    post = posts_by_ref[target.merchant_reference]
    dropped = {posts_by_ref[c.merchant_reference].posting_id for c in cs if c is not target}        # 5+ sales unbooked
    ledger = [replace(x, reference="") if x is post else x for x in ds.ledger if x.posting_id not in dropped]
    base, res = reconcile(ds, START, END, AS_OF), reconcile(replace(ds, ledger=ledger), START, END, AS_OF)
    assert len(res.breaks) == len(base.breaks) + len(dropped)
    assert any(m.rule == "amount_date" and m.right == [post.posting_id] for m in res.matches)
    # two charges of the same amount on the same day are not guessed at: the posting stays unexplained
    twin = replace(target, line_id="twin", merchant_reference="ORD-TWIN")
    res3 = reconcile(replace(ds, lines=ds.lines + [twin], ledger=ledger), START, END, AS_OF)
    assert not any(post.posting_id in m.right for m in res3.matches)
    assert any(b.cls == BreakClass.UNEXPLAINED and post.posting_id in b.source_ids for b in res3.breaks)


def test_missing_bank_statement_marks_everything_in_transit_or_missing(month):
    _, ds = month
    res = reconcile(replace(ds, bank=[]), START, END, AS_OF)
    classes = {b.cls for b in res.breaks}
    assert BreakClass.MISSING_PAYOUT in classes
    missing = [b for b in res.breaks if b.cls == BreakClass.MISSING_PAYOUT]
    assert all("No bank statement is in this run" in b.explanation for b in missing)
    with_bank = [b for b in reconcile(ds, START, END, AS_OF).breaks if b.cls == BreakClass.MISSING_PAYOUT]
    assert all("Contact" in b.explanation for b in with_bank)


def test_exact_csv_export_reconciles_like_the_rest_json(month, tmp_path_factory):
    """The generator writes the same ledger as REST JSON and as Exact's Transactions CSV export; both
    must give the same breaks and proofs. The CSV has no YourRef column, so the order reference comes
    from the description via cfg.reference_pattern."""
    from payrecon.load import load
    d = tmp_path_factory.mktemp("csv")
    generate(11, d)
    cfg = Config(reference_pattern=r"ORD-\d+")
    via_json = reconcile(load(ledger=str(d / "exact_transactionlines.json"), cfg=cfg), START, END, AS_OF, cfg)
    via_csv = reconcile(load(ledger=str(d / "exact_transactions.csv"), cfg=cfg), START, END, AS_OF, cfg)
    key = lambda r: [(b.cls, b.psp, b.key, b.amount, b.proof_effect) for b in r.breaks]  # noqa: E731
    assert key(via_csv) == key(via_json) and via_csv.proofs == via_json.proofs
    truth, ds = month
    full = reconcile(replace(ds, ledger=load(ledger=str(d / "exact_transactions.csv"), cfg=cfg).ledger),
                     START, END, AS_OF, cfg)
    sc = score(full, truth)
    assert all(v["fn"] == 0 and v["fp"] == 0 and v["amount_errors"] == 0 for v in sc.values()), sc


def test_journal_entries_file_uses_exact_import_layout(month, tmp_path):
    import csv
    from payrecon.report import ENTRY_COLUMNS, write_entries
    _, ds = month
    res = reconcile(ds, START, END, AS_OF)
    write_entries(res, tmp_path / "je.csv", Config(csv_header_row=True))
    with open(tmp_path / "je.csv", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    assert list(rows[0]) == ENTRY_COLUMNS and rows and rows[0]["Journal"] == "90"
    by_entry = {}
    for r in rows:
        assert len(r["Description"]) <= 60 and r["GLAccount"] and len(r["EntryDate"].split("-")[2]) == 4
        by_entry[r["EntryNumber"]] = by_entry.get(r["EntryNumber"], Decimal("0")) + Decimal(r["Amount FC"].replace(",", "."))
    assert all(v == 0 for v in by_entry.values())   # debit positive, credit negative: every entry sums to 0
