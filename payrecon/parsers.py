"""Parsers from source files into the canonical model.

Formats follow the providers' public documentation:
- Stripe: Payout reconciliation report, itemized (payout_reconciliation.itemized.*), CSV.
- Mollie: Settlements API objects with embedded payments/refunds/chargebacks, exported as JSON.
- Adyen: Settlement details report, CSV.
- Bank: ISO 20022 camt.053 XML (any version; namespace-agnostic).
- Ledger: generic CSV export of the clearing and bank accounts.
Column names are based on the documentation and MUST be checked against a real export
before a pilot; every mapping lives in one place per parser so fixes are local.
"""
from __future__ import annotations

import csv
import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .config import Config
from .models import (BankLine, Category, LedgerPosting, LineType, Payout,
                     SettlementLine, money)


def _d(s: str) -> date:
    s = s.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z",
                "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return datetime.fromisoformat(s.replace("Z", "+00:00")).date()


def _m(s) -> Decimal:
    if s is None or str(s).strip() == "":
        return Decimal("0.00")
    return money(str(s).replace(",", ""))


# ---------------------------------------------------------------- Stripe
STRIPE_TYPES = {
    "charge": LineType.CHARGE,
    "payment": LineType.CHARGE,
    "refund": LineType.REFUND,
    "partial_capture_reversal": LineType.REFUND,
    "dispute": LineType.CHARGEBACK,
    "dispute_reversal": LineType.ADJUSTMENT,
    "fee": LineType.FEE,
    "other_adjustment": LineType.ADJUSTMENT,
}


def parse_stripe(path: str | Path) -> tuple[list[SettlementLine], list[Payout]]:
    lines: list[SettlementLine] = []
    by_payout: dict[str, list[SettlementLine]] = defaultdict(list)
    payout_date: dict[str, date] = {}
    trace: dict[str, str] = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            t = STRIPE_TYPES.get(r["reporting_category"].strip(), LineType.ADJUSTMENT)
            cur = r["currency"].strip().upper()
            cf_cur = (r.get("customer_facing_currency") or "").strip().upper()
            orig_amt = orig_cur = None
            if cf_cur and cf_cur != cur:
                orig_amt, orig_cur = _m(r["customer_facing_amount"]), cf_cur
            pid = r.get("automatic_payout_id", "").strip() or None
            if pid and (r.get("trace_id") or "").strip():
                trace[pid] = r["trace_id"].strip()
            line = SettlementLine(
                psp="stripe", line_id=r["balance_transaction_id"], type=t,
                gross=_m(r["gross"]), fee=_m(r["fee"]), net=_m(r["net"]), currency=cur,
                event_date=_d(r["created"]), payout_id=pid,
                psp_reference=r.get("source_id", ""),
                merchant_reference=(r.get("payment_metadata[order_id]") or "").strip(),
                original_amount=orig_amt, original_currency=orig_cur)
            lines.append(line)
            if pid:
                by_payout[pid].append(line)
                # Stripe docs: automatic_payout_effective_at is the date the payout is expected to
                # arrive in the bank. We use it as the payout date; the L1 window covers both.
                payout_date[pid] = _d(r["automatic_payout_effective_at"])
    payouts = [Payout(psp="stripe", payout_id=pid, amount=sum((l.net for l in ls), Decimal("0.00")),
                      currency=ls[0].currency, paid_date=payout_date[pid], bank_reference=trace.get(pid, pid),
                      amount_from_lines=True)
               for pid, ls in by_payout.items()]
    return lines, payouts


# ---------------------------------------------------------------- Mollie
def parse_mollie(path: str | Path) -> tuple[list[SettlementLine], list[Payout]]:
    data = json.loads(Path(path).read_text())
    settlements = data["settlements"] if isinstance(data, dict) else data
    order_by_payment: dict[str, str] = {}
    for s in settlements:
        for p in s.get("_embedded", {}).get("payments", []):
            order_by_payment[p["id"]] = (p.get("metadata") or {}).get("order_id", "")
    lines: list[SettlementLine] = []
    payouts: list[Payout] = []
    for s in settlements:
        sid = s["id"]
        cur = s["amount"]["currency"]
        emb = s.get("_embedded", {})
        for p in emb.get("payments", []):
            amt = _m(p["settlementAmount"]["value"])
            lines.append(SettlementLine(
                psp="mollie", line_id=p["id"], type=LineType.CHARGE, gross=amt, fee=Decimal("0.00"),
                net=amt, currency=cur, event_date=_d(p["paidAt"]), payout_id=sid,
                psp_reference=p["id"], merchant_reference=order_by_payment.get(p["id"], "")))
        for rf in emb.get("refunds", []):
            amt = _m(rf["settlementAmount"]["value"])
            ref = (rf.get("metadata") or {}).get("order_id") or order_by_payment.get(rf.get("paymentId", ""), "")
            lines.append(SettlementLine(
                psp="mollie", line_id=rf["id"], type=LineType.REFUND, gross=amt, fee=Decimal("0.00"),
                net=amt, currency=cur, event_date=_d(rf["createdAt"]), payout_id=sid,
                psp_reference=rf.get("paymentId", ""), merchant_reference=ref))
        for cb in emb.get("chargebacks", []):
            amt = _m(cb["settlementAmount"]["value"])
            lines.append(SettlementLine(
                psp="mollie", line_id=cb["id"], type=LineType.CHARGEBACK, gross=amt, fee=Decimal("0.00"),
                net=amt, currency=cur, event_date=_d(cb["createdAt"]), payout_id=sid,
                psp_reference=cb.get("paymentId", ""),
                merchant_reference=order_by_payment.get(cb.get("paymentId", ""), "")))
        costs = Decimal("0.00")
        for year in (s.get("periods") or {}).values():
            for month in year.values():
                for c in month.get("costs", []):
                    costs += _m(c["amountGross"]["value"])
        if costs:
            lines.append(SettlementLine(
                psp="mollie", line_id=f"{sid}-costs", type=LineType.FEE, gross=Decimal("0.00"),
                fee=costs, net=-costs, currency=cur, event_date=_d(s["settledAt"]), payout_id=sid,
                psp_reference=sid))
        payouts.append(Payout(psp="mollie", payout_id=sid, amount=_m(s["amount"]["value"]),
                              currency=cur, paid_date=_d(s["settledAt"]),
                              bank_reference=s.get("reference", "")))
    return lines, payouts


# ---------------------------------------------------------------- Adyen
def parse_adyen(path: str | Path) -> tuple[list[SettlementLine], list[Payout]]:
    lines: list[SettlementLine] = []
    payouts: list[Payout] = []
    cb_refs: set[str] = set()
    rows = list(csv.DictReader(open(path, newline="")))
    for r in rows:
        if r["Type"] == "Chargeback":
            cb_refs.add(r["Merchant Reference"])
    for i, r in enumerate(rows):
        t = r["Type"]
        batch = r["Batch Number"].strip()
        pid = f"adyen-batch-{batch}"
        cur = (r["Net Currency"] or r["Gross Currency"]).strip()
        gross = _m(r["Gross Credit (GC)"]) - _m(r["Gross Debit (GC)"])
        net = _m(r["Net Credit (NC)"]) - _m(r["Net Debit (NC)"])
        d = _d(r["Creation Date"])
        if t == "MerchantPayout":
            payouts.append(Payout(psp="adyen", payout_id=pid, amount=-net, currency=cur, paid_date=d,
                                  bank_reference=r["Modification Reference"].strip()))
            continue
        if t == "Settled":
            lt = LineType.CHARGE
        elif t == "Refunded":
            lt = LineType.REFUND
        elif t in ("Chargeback", "SecondChargeback"):
            lt = LineType.CHARGEBACK
        elif t == "Fee":
            lt = LineType.CHARGEBACK_FEE if r["Merchant Reference"] in cb_refs else LineType.FEE
        elif t in ("InvoiceDeduction", "PaymentCost", "MiscCosts"):
            lt = LineType.FEE
        elif t == "ReserveAdjustment":
            lt = LineType.RESERVE
        else:
            lt = LineType.ADJUSTMENT
        if lt in (LineType.FEE, LineType.CHARGEBACK_FEE):
            gross, fee = Decimal("0.00"), -net
        elif lt in (LineType.RESERVE, LineType.ADJUSTMENT) and gross == 0:
            gross, fee = net, Decimal("0.00")      # corrections carry only a net amount
        else:
            fee = gross - net
        lines.append(SettlementLine(
            psp="adyen", line_id=f"adyen-{r['Psp Reference'] or i}-{t}", type=lt, gross=gross,
            fee=fee, net=net, currency=cur, event_date=d, payout_id=pid,
            psp_reference=r["Psp Reference"], merchant_reference=r["Merchant Reference"]))
    return lines, payouts


# ---------------------------------------------------------------- Bank (camt.053)
def _strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def parse_camt053(path: str | Path) -> list[BankLine]:
    root = _strip_ns(ET.parse(path).getroot())
    out: list[BankLine] = []
    for stmt in root.iter("Stmt"):
        for n, e in enumerate(stmt.iter("Ntry")):
            amt_el = e.find("Amt")
            amt = _m(amt_el.text)
            if e.findtext("CdtDbtInd") == "DBIT":
                amt = -amt
            bd = e.find("BookgDt")
            d = _d(bd.findtext("Dt") or bd.findtext("DtTm"))
            name = ""
            for path_ in ("NtryDtls/TxDtls/RltdPties/Dbtr/Nm", "NtryDtls/TxDtls/RltdPties/Dbtr/Pty/Nm",
                          "NtryDtls/TxDtls/RltdPties/Cdtr/Nm"):
                name = e.findtext(path_) or name
                if name:
                    break
            rmt = " ".join(t.text or "" for t in e.iter("Ustrd")).strip()
            ref = e.findtext("AcctSvcrRef") or f"ntry-{n}"
            out.append(BankLine(line_id=ref, booking_date=d, amount=amt,
                                currency=amt_el.get("Ccy", "EUR"), counterparty=name,
                                remittance=rmt, bank_reference=e.findtext("NtryDtls/TxDtls/Refs/EndToEndId") or ""))
    return out


# ---------------------------------------------------------------- Ledger
_KEYWORDS = [
    (re.compile(r"beginsaldo|opening balance", re.I), Category.OPENING),
    (re.compile(r"chargeback|dispute|terugboeking", re.I), Category.CHARGEBACK),
    (re.compile(r"kosten|fee|commission", re.I), Category.FEE),
    (re.compile(r"uitbetaling|payout|settlement", re.I), Category.PAYOUT),
    (re.compile(r"retour|refund|credit", re.I), Category.REFUND),
    (re.compile(r"verkoop|sale|order", re.I), Category.SALE),
    (re.compile(r"koersverschil|fx", re.I), Category.FX),
]


def _category(offset: str, amount: Decimal, description: str, cfg: Config) -> Category:
    if re.search(r"beginsaldo|opening balance", description, re.I):
        return Category.OPENING
    mapped = cfg.offset_categories.get(offset.strip()) if offset else None
    if mapped == "sale_or_refund":
        return Category.SALE if amount > 0 else Category.REFUND
    if mapped:
        return Category(mapped)
    for rx, cat in _KEYWORDS:
        if rx.search(description):
            return cat
    return Category.OTHER


def parse_ledger(path: str | Path, cfg: Config) -> list[LedgerPosting]:
    out: list[LedgerPosting] = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            amt = _m(r.get("debit")) - _m(r.get("credit"))
            desc = r.get("description", "")
            out.append(LedgerPosting(
                posting_id=r["entry_id"], account=r["account"].strip(), date=_d(r["date"]), amount=amt,
                currency=(r.get("currency") or cfg.ledger_currency).strip(),
                reference=(r.get("reference") or "").strip(), description=desc,
                category=_category(r.get("offset_account", ""), amt, desc, cfg)))
    return out
