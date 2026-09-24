"""A worked example small enough to check by hand (roadmap 3.5, hosted demo).

One PSP (Stripe), one month (August 2026), five sales, one refund, two payouts, and two planted mistakes:
the sale of order ORD-1005 was never booked, and the Stripe fee on the second payout was never booked.
Every record is written out below as plain data; the page shows all of them, the engine's proof, and the
arithmetic a reader needs to confirm the result line by line.

The example is a canonical `dataset.json` bundle (the anonymiser's format), so it goes through the same loader
and the same engine as a real month. Nothing in the engine knows about it.
"""
from __future__ import annotations

import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from .anonymise import dump_dataset, load_dataset
from .config import Config
from .engine import reconcile
from .models import BankLine, Category, Dataset, LedgerPosting, LineType, Payout, Result, SettlementLine

PERIOD_START, PERIOD_END, AS_OF = date(2026, 8, 1), date(2026, 8, 31), date(2026, 9, 7)
PSP = "stripe"
CLEARING = "1105"
COUNTERPARTY = "STRIPE PAYMENTS EUROPE LTD"
PAYOUT_A, PAYOUT_B = "po_example_A", "po_example_B"

D = Decimal


def _line(order, kind, day, gross, fee, payout, ref):
    gross, fee = D(gross), D(fee)
    return SettlementLine(psp=PSP, line_id=f"txn_{ref}", type=kind, gross=gross, fee=fee, net=gross - fee,
                          currency="EUR", event_date=date(2026, 8, day), payout_id=payout,
                          psp_reference=ref, merchant_reference=order)


# ---- Stripe: what the PSP says happened
LINES = [
    _line("ORD-1001", LineType.CHARGE, 3, "100.00", "1.75", PAYOUT_A, "ch_1001"),
    _line("ORD-1002", LineType.CHARGE, 5, "50.00", "1.00", PAYOUT_A, "ch_1002"),
    _line("ORD-1003", LineType.CHARGE, 10, "80.00", "1.45", PAYOUT_A, "ch_1003"),
    _line("ORD-1004", LineType.CHARGE, 18, "120.00", "2.05", PAYOUT_B, "ch_1004"),
    _line("ORD-1002", LineType.REFUND, 20, "-50.00", "0.00", PAYOUT_B, "re_1002"),
    _line("ORD-1005", LineType.CHARGE, 22, "60.00", "1.15", PAYOUT_B, "ch_1005"),
]


def _payout(pid, day):
    amount = sum((l.net for l in LINES if l.payout_id == pid), D("0.00"))
    return Payout(psp=PSP, payout_id=pid, amount=amount, currency="EUR", paid_date=date(2026, 8, day),
                  bank_reference=pid)


PAYOUTS = [_payout(PAYOUT_A, 14), _payout(PAYOUT_B, 28)]

# ---- the bank: both payouts arrived the next day, referenced by payout id
BANK = [
    BankLine(line_id="BANK-0815-1", booking_date=date(2026, 8, 15), amount=PAYOUTS[0].amount, currency="EUR",
             counterparty=COUNTERPARTY, remittance=f"STRIPE {PAYOUT_A}", bank_reference="NL26SEP0000815001"),
    BankLine(line_id="BANK-0829-1", booking_date=date(2026, 8, 29), amount=PAYOUTS[1].amount, currency="EUR",
             counterparty=COUNTERPARTY, remittance=f"STRIPE {PAYOUT_B}", bank_reference="NL26SEP0000829001"),
]


def _post(n, day, amount, category, ref, desc, month=8):
    return LedgerPosting(posting_id=f"2600{n:04d}", account=CLEARING, date=date(2026, month, day),
                         amount=D(amount), currency="EUR", reference=ref, description=desc, category=category)


# ---- the ledger: clearing account 1105 (debit positive). Two things are missing on purpose.
LEDGER = [
    _post(1, 31, "100.00", Category.OPENING, "", "Beginsaldo Tussenrekening Stripe", month=7),
    _post(2, 3, "100.00", Category.SALE, "ORD-1001", "Verkoop ORD-1001"),
    _post(3, 5, "50.00", Category.SALE, "ORD-1002", "Verkoop ORD-1002"),
    _post(4, 10, "80.00", Category.SALE, "ORD-1003", "Verkoop ORD-1003"),
    _post(5, 14, "-4.20", Category.FEE, PAYOUT_A, "Stripe kosten uitbetaling A"),
    _post(6, 15, str(-PAYOUTS[0].amount), Category.PAYOUT, PAYOUT_A, "Uitbetaling Stripe A"),
    _post(7, 18, "120.00", Category.SALE, "ORD-1004", "Verkoop ORD-1004"),
    _post(8, 20, "-50.00", Category.REFUND, "ORD-1002", "Retour ORD-1002"),
    # ORD-1005 (60.00, 22 Aug) is not booked: planted mistake 1 (sale unbooked)
    # the fee on payout B (3.20) is not booked: planted mistake 2 (fee unbooked)
    _post(9, 29, str(-PAYOUTS[1].amount), Category.PAYOUT, PAYOUT_B, "Uitbetaling Stripe B"),
]

PLANTED = [
    {"cls": "sale_unbooked", "what": "The sale of ORD-1005 (60.00 on 22 Aug) is in Stripe's data but not in the ledger."},
    {"cls": "fee_unbooked", "what": "The Stripe fee inside payout B (2.05 + 1.15 = 3.20) was never booked; only payout A's 4.20 was."},
]


def dataset() -> Dataset:
    return Dataset(lines=list(LINES), payouts=list(PAYOUTS), bank=list(BANK), ledger=list(LEDGER))


def write_bundle(path: str | Path) -> None:
    dump_dataset(dataset(), path, {"example": "payrecon worked example", "period": "2026-08"})


def run(cfg: Config | None = None) -> Result:
    """Write the bundle, load it back through the real loader, reconcile. Nothing outlives the call."""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "dataset.json"
        write_bundle(p)
        ds = load_dataset(p)
    return reconcile(ds, PERIOD_START, PERIOD_END, AS_OF, cfg or Config())


def arithmetic() -> dict:
    """The sums a reader redoes by hand, computed from the same records the engine sees."""
    z = D("0.00")
    opening = sum((x.amount for x in LEDGER if x.date < PERIOD_START), z)
    sales = sum((l.gross for l in LINES if l.type == LineType.CHARGE), z)
    refunds = sum((l.gross for l in LINES if l.type == LineType.REFUND), z)
    fees = sum((l.fee for l in LINES), z)
    payouts = sum((p.amount for p in PAYOUTS), z)
    expected = opening + sales + refunds - fees - payouts
    booked = {c: sum((x.amount for x in LEDGER if x.category == c and x.date >= PERIOD_START), z)
              for c in (Category.SALE, Category.REFUND, Category.FEE, Category.PAYOUT)}
    ledger_closing = opening + sum(booked.values(), z)
    return {"opening": opening, "sales": sales, "refunds": refunds, "fees": fees, "payouts": payouts,
            "expected": expected, "booked": booked, "ledger_closing": ledger_closing,
            "difference": ledger_closing - expected,
            "missing_sale": next(l.gross for l in LINES if l.merchant_reference == "ORD-1005"),
            "missing_fee": fees + booked[Category.FEE]}
