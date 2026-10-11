"""Plain-language explanations. Templates filled with engine facts: exact by construction.
The LLM layer (llm.py) only ever adds prose for UNEXPLAINED breaks; it never changes numbers here."""
from __future__ import annotations

from decimal import Decimal

from .models import BreakClass, LineType

PSP_NAMES = {"stripe": "Stripe", "mollie": "Mollie", "adyen": "Adyen"}


def eur(x: Decimal, cur: str = "EUR") -> str:
    sym = {"EUR": "€", "GBP": "£", "USD": "$"}.get(cur, cur + " ")
    sign = "-" if x < 0 else ""
    return f"{sign}{sym}{abs(x):,.2f}"


def _d(d) -> str:
    return d.strftime("%-d %b %Y") if d else "—"


def explain(cls: BreakClass, psp: str, f: dict) -> str:
    name = PSP_NAMES.get(psp, psp.title())
    if cls == BreakClass.FEE_UNBOOKED:
        if f["fees_booked"] == 0:
            return (f"{name} charged {eur(f['fee_total'])} in fees between {_d(f['start'])} and "
                    f"{_d(f['end'])}; none are booked on the clearing account.")
        return (f"{name} charged {eur(f['fee_total'])} in fees this period but only "
                f"{eur(f['fees_booked'])} is booked; {eur(f['gap'])} is missing.")
    if cls == BreakClass.FX_VARIANCE:
        direction = "more" if f["diff"] > 0 else "less"
        return (f"{f['count']} {f['currency']} sales were booked at the ledger's exchange rate, which "
                f"values them {eur(abs(f['diff']))} {direction} than the euro amounts {name} actually "
                f"settled at its own conversion rate.")
    if cls == BreakClass.REFUND_UNBOOKED:
        l = f["line"]
        return (f"Refund of {eur(-l.gross, l.currency)} on order {l.merchant_reference} "
                f"({_d(l.event_date)}) was paid out by {name} but is not booked.")
    if cls == BreakClass.REFUND_CROSS_PERIOD:
        l, o = f["line"], f["original"]
        when = f"a sale from {_d(o.event_date)}" if o else "a sale from an earlier period"
        return (f"Refund of {eur(-l.gross, l.currency)} on {_d(l.event_date)} for order "
                f"{l.merchant_reference} relates to {when}; it is not booked and affects revenue "
                f"cut-off for that earlier period.")
    if cls == BreakClass.CHARGEBACK_UNBOOKED:
        ls = f["lines"]
        dispute = -sum((l.gross for l in ls if l.type == LineType.CHARGEBACK), Decimal("0"))
        fee = f["total"] - dispute
        fee_txt = f" plus a {eur(fee)} dispute fee" if fee else ""
        return (f"The customer disputed order {ls[0].merchant_reference}: {name} took back "
                f"{eur(dispute)}{fee_txt} on {_d(ls[0].event_date)}. Not booked.")
    if cls == BreakClass.SALE_UNBOOKED:
        l = f["line"]
        return (f"{name} charge {l.psp_reference or l.line_id} for {eur(l.gross, l.currency)} "
                f"(order {l.merchant_reference}, {_d(l.event_date)}) has no booking.")
    if cls == BreakClass.DUPLICATE_POSTING:
        x = f["posting"]
        return (f"Order {x.reference} ({eur(x.amount)}) is booked twice; posting {x.posting_id} "
                f"on {_d(x.date)} is the duplicate.")
    if cls == BreakClass.IN_TRANSIT:
        p = f["payout"]
        if f["arrived"]:
            return (f"{name} payout {p.payout_id} ({eur(p.amount)}) was paid on {_d(p.paid_date)} and "
                    f"reached the bank on {_d(f['arrived'])}, after period end. No action.")
        return (f"{name} payout {p.payout_id} ({eur(p.amount)}) was paid on {_d(p.paid_date)} and "
                f"is not yet due in the bank. No action.")
    if cls == BreakClass.MISSING_PAYOUT:
        p = f["payout"]
        if f.get("no_bank"):   # nothing to check against: say so instead of blaming the PSP
            return (f"{name} payout {p.payout_id} ({eur(p.amount)}) paid on {_d(p.paid_date)} was due by {_d(f['due'])}. "
                    f"No bank statement is in this run, so its arrival could not be checked: add the bank statement "
                    f"or read it from Exact Online's bank journal.")
        return (f"{name} payout {p.payout_id} ({eur(p.amount)}) paid on {_d(p.paid_date)} was due "
                f"by {_d(f['due'])} and has not arrived. Contact {name}.")
    if cls == BreakClass.AMOUNT_MISMATCH:
        p, b = f["payout"], f["bank"]
        gap = p.amount - b.amount
        side = "short" if gap > 0 else "over"
        hint = "; likely a bank charge" if 0 < gap <= Decimal("25") else ""
        return (f"{name} payout {p.payout_id} of {eur(p.amount)} arrived as {eur(b.amount)} on "
                f"{_d(b.booking_date)}, {eur(abs(gap))} {side}{hint}.")
    if cls == BreakClass.UNKNOWN_BANK_CREDIT:
        b = f["bank"]
        where = " It is booked on the clearing account." if f["booked"] else ""
        return (f"{eur(b.amount)} from {b.counterparty} on {_d(b.booking_date)} "
                f"(\"{b.remittance}\") matches no payout in the {name} data.{where}")
    if cls == BreakClass.PAYOUT_INTEGRITY:
        p, diff = f["payout"], f["diff"]
        if diff < 0:
            return (f"{name} payout {p.payout_id} ({eur(p.amount)}) is {eur(-diff)} below the "
                    f"{eur(f['lines_net'])} net of its transactions: a reserve was withheld.")
        return (f"{name} payout {p.payout_id} ({eur(p.amount)}) is {eur(diff)} above the net of the "
                f"transactions in the export: lines are missing from the report.")
    return f.get("text", "Unexplained difference.")
