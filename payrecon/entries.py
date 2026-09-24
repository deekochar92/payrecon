"""Proposed correcting journal entries, one per break where an entry is appropriate."""
from __future__ import annotations

from decimal import Decimal

from .config import Config
from .explain import PSP_NAMES
from .models import Break, BreakClass, JournalLine, LineType, ProposedEntry

Z = Decimal("0.00")


def _two(date, ref, desc, dr, cr, amount) -> ProposedEntry:
    return ProposedEntry(date, ref, desc, [JournalLine(dr, amount, Z, desc),
                                           JournalLine(cr, Z, amount, desc)])


def entry_for(b: Break, f: dict, cfg: Config) -> ProposedEntry | None:
    a = cfg.accounts
    clr = cfg.clearing_accounts.get(b.psp, "????")
    name = PSP_NAMES.get(b.psp, b.psp.title())
    c = b.cls
    if c == BreakClass.FEE_UNBOOKED:
        return _two(f["end"], f"{b.psp}-fees", f"{name} fees {f['start']:%b %Y}", a["psp_fees"], clr, f["gap"])
    if c == BreakClass.FX_VARIANCE:
        d = f["diff"]
        desc = f"{name} FX variance {f['currency']}"
        return (_two(f["end"], b.key, desc, a["fx_result"], clr, d) if d > 0
                else _two(f["end"], b.key, desc, clr, a["fx_result"], -d))
    if c in (BreakClass.REFUND_UNBOOKED, BreakClass.REFUND_CROSS_PERIOD):
        l = f["line"]
        return _two(l.event_date, l.merchant_reference, f"{name} refund order {l.merchant_reference}",
                    a["sales_returns"], clr, -l.gross)
    if c == BreakClass.CHARGEBACK_UNBOOKED:
        ls = f["lines"]
        dispute = -sum((l.gross for l in ls if l.type == LineType.CHARGEBACK), Z)
        fee = f["total"] - dispute
        desc = f"{name} chargeback order {b.key}"
        lines = [JournalLine(a["chargeback_losses"], dispute, Z, desc)]
        if fee:
            lines.append(JournalLine(a["psp_fees"], fee, Z, desc + " (fee)"))
        lines.append(JournalLine(clr, Z, f["total"], desc))
        return ProposedEntry(ls[0].event_date, b.key, desc, lines)
    # Receivables (1300) is a sub-ledger in Exact: a memorial line on it needs a customer relation, which a
    # correcting entry cannot know (found in the 3.4 import test). Sale-side corrections therefore go to the
    # suspense account, from where the finance user matches them to the open item in the ERP.
    if c == BreakClass.SALE_UNBOOKED:
        l = f["line"]
        return _two(l.event_date, l.merchant_reference, f"{name} receipt order {l.merchant_reference} (match to invoice)",
                    clr, a["suspense"], l.gross)
    if c == BreakClass.DUPLICATE_POSTING:
        x = f["posting"]
        return _two(x.date, x.reference, f"Reverse duplicate {x.posting_id} (match to invoice)", a["suspense"], clr,
                    x.amount)
    if c == BreakClass.AMOUNT_MISMATCH:
        gap = f["payout"].amount - f["bank"].amount
        if gap > 0:
            return _two(f["bank"].booking_date, b.key, f"Bank charge on {name} payout {b.key}",
                        a["bank_charges"], clr, gap)
        return None
    if c == BreakClass.UNKNOWN_BANK_CREDIT and f["booked"]:
        u = f["bank"]
        return _two(u.booking_date, u.line_id, f"Reclass unidentified {name} credit to suspense",
                    clr, a["suspense"], u.amount)
    if c == BreakClass.PAYOUT_INTEGRITY and f["diff"] < 0:
        return _two(f["payout"].paid_date, b.key, f"{name} reserve withheld on {b.key}",
                    a["psp_reserve"], clr, -f["diff"])
    return None
