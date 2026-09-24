"""Canonical data model. Every parser produces these records; the engine only sees these.

Sign conventions
- SettlementLine.gross: positive for money in (charges), negative for money out (refunds, disputes).
- SettlementLine.fee: positive amount the PSP kept. net = gross - fee.
- Payout.amount: positive amount sent to the bank.
- BankLine.amount: positive = credit to our account.
- LedgerPosting.amount: signed, debit positive, on the PSP clearing account (or bank account).
All money is Decimal, quantised to cents.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Optional

CENT = Decimal("0.01")


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(CENT)


class LineType(str, Enum):
    CHARGE = "charge"
    REFUND = "refund"
    CHARGEBACK = "chargeback"
    CHARGEBACK_FEE = "chargeback_fee"
    FEE = "fee"
    ADJUSTMENT = "adjustment"
    RESERVE = "reserve"
    BALANCE_TRANSFER = "balance_transfer"   # Adyen carry-over between batches; not a P&L movement


class Category(str, Enum):
    OPENING = "opening"
    SALE = "sale"
    REFUND = "refund"
    CHARGEBACK = "chargeback"
    FEE = "fee"
    PAYOUT = "payout"
    FX = "fx"
    OTHER = "other"


class BreakClass(str, Enum):
    FEE_UNBOOKED = "fee_unbooked"
    FX_VARIANCE = "fx_variance"
    REFUND_UNBOOKED = "refund_unbooked"
    REFUND_CROSS_PERIOD = "refund_cross_period"
    CHARGEBACK_UNBOOKED = "chargeback_unbooked"
    SALE_UNBOOKED = "sale_unbooked"
    DUPLICATE_POSTING = "duplicate_posting"
    IN_TRANSIT = "in_transit"
    MISSING_PAYOUT = "missing_payout"
    AMOUNT_MISMATCH = "amount_mismatch"
    UNKNOWN_BANK_CREDIT = "unknown_bank_credit"
    PAYOUT_INTEGRITY = "payout_integrity"
    UNEXPLAINED = "unexplained"


BREAK_LABELS = {
    BreakClass.FEE_UNBOOKED: "Fee unbooked",
    BreakClass.FX_VARIANCE: "FX variance",
    BreakClass.REFUND_UNBOOKED: "Refund unbooked",
    BreakClass.REFUND_CROSS_PERIOD: "Refund cross-period",
    BreakClass.CHARGEBACK_UNBOOKED: "Chargeback unbooked",
    BreakClass.SALE_UNBOOKED: "Sale unbooked",
    BreakClass.DUPLICATE_POSTING: "Duplicate posting",
    BreakClass.IN_TRANSIT: "In transit",
    BreakClass.MISSING_PAYOUT: "Missing payout",
    BreakClass.AMOUNT_MISMATCH: "Amount mismatch",
    BreakClass.UNKNOWN_BANK_CREDIT: "Unknown bank credit",
    BreakClass.PAYOUT_INTEGRITY: "Payout integrity",
    BreakClass.UNEXPLAINED: "Unexplained",
}


@dataclass(frozen=True)
class SettlementLine:
    psp: str
    line_id: str
    type: LineType
    gross: Decimal
    fee: Decimal
    net: Decimal
    currency: str
    event_date: date
    payout_id: Optional[str]
    psp_reference: str = ""
    merchant_reference: str = ""
    original_amount: Optional[Decimal] = None
    original_currency: Optional[str] = None


@dataclass(frozen=True)
class Payout:
    psp: str
    payout_id: str
    amount: Decimal
    currency: str
    paid_date: date
    bank_reference: str = ""
    amount_from_lines: bool = False  # True when the source gives no independent payout amount


@dataclass(frozen=True)
class BankLine:
    line_id: str
    booking_date: date
    amount: Decimal
    currency: str
    counterparty: str
    remittance: str
    bank_reference: str = ""


@dataclass(frozen=True)
class LedgerPosting:
    posting_id: str
    account: str
    date: date
    amount: Decimal
    currency: str
    reference: str
    description: str
    category: Category


@dataclass
class JournalLine:
    account: str
    debit: Decimal
    credit: Decimal
    description: str


@dataclass
class ProposedEntry:
    date: date
    reference: str
    description: str
    lines: list[JournalLine]

    def balanced(self) -> bool:
        return sum(l.debit for l in self.lines) == sum(l.credit for l in self.lines)


@dataclass
class Break:
    cls: BreakClass
    layer: str
    psp: str
    key: str
    amount: Decimal               # absolute size of the issue, in ledger currency
    proof_effect: Decimal         # how much this break moves ledger closing vs expected closing
    explanation: str
    source_ids: list[str] = field(default_factory=list)
    entry: Optional[ProposedEntry] = None


@dataclass
class Match:
    layer: str
    rule: str
    psp: str
    left: list[str]
    right: list[str]


@dataclass
class Proof:
    psp: str
    currency: str
    opening: Decimal
    sales: Decimal
    refunds: Decimal
    chargebacks: Decimal
    fees: Decimal
    other: Decimal
    payouts_arrived: Decimal
    expected_closing: Decimal
    ledger_closing: Decimal
    difference: Decimal
    explained: Decimal
    unexplained: Decimal
    in_transit: Decimal


@dataclass
class Dataset:
    lines: list[SettlementLine]
    payouts: list[Payout]
    bank: list[BankLine]
    ledger: list[LedgerPosting]


@dataclass
class Result:
    period_start: date
    period_end: date
    as_of: date
    matches: list[Match]
    breaks: list[Break]
    proofs: list[Proof]
    stats: dict
