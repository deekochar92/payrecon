"""Parsers from source files into the canonical model.

Formats follow the providers' public documentation:
- Stripe: Payout reconciliation report, itemized (payout_reconciliation.itemized.*), CSV.
- Mollie: Settlements API objects with embedded payments/refunds/chargebacks, exported as JSON.
- Adyen: Settlement details report, CSV.
- Bank: ISO 20022 camt.053 XML (any version; namespace-agnostic).
- Ledger: generic CSV export of the clearing and bank accounts, Exact Online REST TransactionLines
  JSON, or an Exact Online Import/Export > Transactions CSV export.
Every mapping lives in one place per parser so fixes are local. Verified against real files so far
(see tests/test_official_samples.py): Adyen published sample report, ABN AMRO camt.053 sample,
Exact Online trial exports. Stripe and Mollie still follow the documentation only.
"""
from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime, timedelta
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
def _meta_order(meta) -> str:
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return ""
    if isinstance(meta, dict) and meta.get("order_id") is not None:
        return str(meta["order_id"])
    return ""


def parse_mollie(path: str | Path) -> tuple[list[SettlementLine], list[Payout]]:
    data = json.loads(Path(path).read_text())
    settlements = data["settlements"] if isinstance(data, dict) else data
    order_by_payment: dict[str, str] = {}
    for s in settlements:
        for p in s.get("_embedded", {}).get("payments", []):
            order_by_payment[p["id"]] = _meta_order(p.get("metadata"))
    lines: list[SettlementLine] = []
    payouts: list[Payout] = []
    for s in settlements:
        sid = s["id"]
        cur = s["amount"]["currency"]
        emb = s.get("_embedded", {})
        for p in emb.get("payments", []):
            # payment.settlementAmount is deprecated (removed 2027-01-01); use amount for EUR settlements
            amt = _m((p.get("settlementAmount") or p["amount"])["value"])
            lines.append(SettlementLine(
                psp="mollie", line_id=p["id"], type=LineType.CHARGE, gross=amt, fee=Decimal("0.00"),
                net=amt, currency=cur, event_date=_d(p["paidAt"]), payout_id=sid,
                psp_reference=p["id"], merchant_reference=order_by_payment.get(p["id"], "")))
        for rf in emb.get("refunds", []):
            amt = _m(rf["settlementAmount"]["value"])
            ref = _meta_order(rf.get("metadata")) or order_by_payment.get(rf.get("paymentId", ""), "")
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
        raw = Decimal("0")
        for year in (s.get("periods") or {}).values():
            for month in year.values():
                for c in month.get("costs", []):
                    raw += Decimal(str(c["amountGross"]["value"]))   # 4 decimals; round once
        costs = money(raw)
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
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8-sig")))
    for r in rows:
        if r["Type"].strip() in ("Chargeback", "SecondChargeback"):
            cb_refs.add(r["Merchant Reference"])
    fee_cols = ("Commission (NC)", "Markup (NC)", "Scheme Fees (NC)", "Interchange (NC)", "Payment Fees (NC)",
                "DCC Markup (NC)")
    for i, r in enumerate(rows):
        t = r["Type"].strip()
        batch = r["Batch Number"].strip()
        pid = f"adyen-batch-{batch}"
        cur = (r.get("Net Currency") or r.get("Gross Currency") or "EUR").strip()
        gc = (r.get("Gross Currency") or "").strip()
        gross_gc = _m(r.get("Gross Credit (GC)")) - _m(r.get("Gross Debit (GC)"))
        net = _m(r.get("Net Credit (NC)")) - _m(r.get("Net Debit (NC)"))
        fees = sum((_m(r.get(c)) for c in fee_cols), Decimal("0.00"))
        d = _d(r["Creation Date"])
        if t == "MerchantPayout":
            m = re.search(r"TX\w+?XT", r.get("Modification Reference", ""))
            payouts.append(Payout(psp="adyen", payout_id=pid, amount=-net, currency=cur, paid_date=d,
                                  bank_reference=m.group(0) if m else r.get("Modification Reference", "").strip()))
            continue
        if t == "Balancetransfer":
            lines.append(SettlementLine(
                psp="adyen", line_id=f"adyen-bt-{batch}-{i}", type=LineType.BALANCE_TRANSFER, gross=net,
                fee=Decimal("0.00"), net=net, currency=cur, event_date=d, payout_id=pid,
                psp_reference=r.get("Modification Merchant Reference", "")))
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
        orig_amt = orig_cur = None
        if lt in (LineType.FEE, LineType.CHARGEBACK_FEE):
            gross, fee = Decimal("0.00"), -net
        elif lt in (LineType.CHARGE, LineType.REFUND, LineType.CHARGEBACK):
            # net includes the fee columns: gross in net currency = net + fees (debits: fees make net more negative)
            gross, fee = net + fees, fees
            if gc and gc != cur:
                orig_amt, orig_cur = abs(gross_gc), gc
        else:
            gross, fee = net, Decimal("0.00")      # corrections, reserves: only a net amount
        lines.append(SettlementLine(
            psp="adyen", line_id=f"adyen-{r['Psp Reference'] or i}-{t}", type=lt, gross=gross,
            fee=fee, net=net, currency=cur, event_date=d, payout_id=pid,
            psp_reference=r["Psp Reference"], merchant_reference=r["Merchant Reference"],
            original_amount=orig_amt, original_currency=orig_cur))
    return lines, payouts


# ---------------------------------------------------------------- Bank (camt.053)
def _strip_ns(root: ET.Element) -> ET.Element:
    for el in root.iter():
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


# Dutch banks (ABN AMRO, Rabobank, ING) put a "/TAG/value/TAG/value" string in AddtlNtryInf; it is the
# only place with a counterparty name or remittance text on entries that carry no NtryDtls.
_ADDTL_TAGS = re.compile(r"/(TRTP|RTYP|IBAN|BIC|NAME|REMI|EREF|MARF|CSID|RTRN|PREF|NRTX|PIND)/")


def _addtl(e: ET.Element) -> dict:
    text = (e.findtext("AddtlNtryInf") or "").strip()
    parts = _ADDTL_TAGS.split(text)
    tags = {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
    tags["_raw"] = text
    return tags


def parse_camt053(path: str | Path) -> list[BankLine]:
    """ISO 20022 camt.053 (any version). Only booked entries (Sts BOOK) count; pending ones are skipped.

    AcctSvcrRef is not unique within a statement (ABN AMRO reuses it for a batch and its single-item
    twin), so line_id gets a suffix on repeats. Counterparty and remittance fall back, in order, to the
    structured creditor reference (Strd/CdtrRefInf/Ref) and the /NAME/ and /REMI/ tags in AddtlNtryInf.
    """
    root = _strip_ns(ET.parse(path).getroot())
    out: list[BankLine] = []
    seen: dict[str, int] = defaultdict(int)
    for stmt in root.iter("Stmt"):
        for n, e in enumerate(stmt.iter("Ntry")):
            sts = (e.findtext("Sts/Cd") or e.findtext("Sts") or "BOOK").strip()
            if sts != "BOOK":
                continue
            amt_el = e.find("Amt")
            amt = _m(amt_el.text)
            if e.findtext("CdtDbtInd") == "DBIT":
                amt = -amt
            bd = e.find("BookgDt")
            d = _d(bd.findtext("Dt") or bd.findtext("DtTm"))
            addtl = _addtl(e)
            name = ""
            for path_ in ("NtryDtls/TxDtls/RltdPties/Dbtr/Nm", "NtryDtls/TxDtls/RltdPties/Dbtr/Pty/Nm",
                          "NtryDtls/TxDtls/RltdPties/Cdtr/Nm", "NtryDtls/TxDtls/RltdPties/Cdtr/Pty/Nm"):
                name = e.findtext(path_) or name
                if name:
                    break
            name = name or addtl.get("NAME", "")
            rmt = " ".join(t.text or "" for t in e.iter("Ustrd")).strip()
            if not rmt:
                rmt = " ".join((t.text or "").strip() for t in e.iterfind("NtryDtls/TxDtls/RmtInf/Strd/CdtrRefInf/Ref"))
            rmt = rmt.strip() or addtl.get("REMI") or ("" if "NAME" in addtl else addtl["_raw"])
            ref = e.findtext("AcctSvcrRef") or f"ntry-{n}"
            seen[ref] += 1
            if seen[ref] > 1:
                ref = f"{ref}-{seen[ref]}"
            out.append(BankLine(line_id=ref, booking_date=d, amount=amt,
                                currency=amt_el.get("Ccy", "EUR"), counterparty=name,
                                remittance=rmt, bank_reference=e.findtext("NtryDtls/TxDtls/Refs/EndToEndId") or ""))
    return out


# ---------------------------------------------------------------- Ledger
_OPENING = re.compile(r"beginsaldo|beginbalans|opening balance", re.I)   # Exact NL: "Beginbalans"
_KEYWORDS = [
    (_OPENING, Category.OPENING),
    (re.compile(r"chargeback|dispute|terugboeking", re.I), Category.CHARGEBACK),
    (re.compile(r"kosten|fee|commission", re.I), Category.FEE),
    (re.compile(r"uitbetaling|payout|settlement", re.I), Category.PAYOUT),
    (re.compile(r"retour|refund|credit", re.I), Category.REFUND),
    (re.compile(r"verkoop|sale|order", re.I), Category.SALE),
    (re.compile(r"koersverschil|fx", re.I), Category.FX),
]


def _category(offset: str, amount: Decimal, description: str, cfg: Config) -> Category:
    if _OPENING.search(description):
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


# ---------------------------------------------------------------- Exact Online TransactionLines
_ODATA_DATE = re.compile(r"/Date\((-?\d+)")


def _exact_date(v) -> date:
    m = _ODATA_DATE.search(str(v))
    if m:
        return (datetime(1970, 1, 1) + timedelta(milliseconds=int(m.group(1)))).date()
    return _d(str(v)[:10])


def _entry_category(others: list[tuple[str, Decimal]], amt: Decimal, desc: str, cfg: Config,
                    explicit_offset: str = "") -> Category:
    """Category of a clearing-account line from the rest of its entry: (gl code, amount) pairs.

    A bank-statement entry in Exact holds many lines (the sample export has one with 17), so among the
    mapped offset accounts the line that mirrors our amount wins; otherwise the first mapped one.
    """
    if explicit_offset:
        return _category(explicit_offset, amt, desc, cfg)
    mapped = [(code, a) for code, a in others if code in cfg.offset_categories]
    if mapped:
        code = next((c for c, a in mapped if a == -amt), mapped[0][0])
        return _category(code, amt, desc, cfg)
    return _category("", amt, desc, cfg)


def _reference(explicit: str, desc: str, cfg: Config, notes: str = "") -> str:
    """YourRef when the export has it; else the reference payrecon wrote into the line's Notes when it booked the
    entry ("payrecon <break id> ref:<reference>"); else the order reference found in the description."""
    if explicit.strip():
        return explicit.strip()
    m = (re.search(r"\bref:(\S+)", notes or "")                                        # written since 2026-10-11
         or re.search(r"payrecon \d+:(?:sale_unbooked|refund_unbooked|refund_cross_period):\w+:(\S+)", notes or ""))
    if m:                                                                                # older bookings: the break id's key
        return m.group(1)
    if cfg.reference_pattern:
        m = re.search(cfg.reference_pattern, desc)
        if m:
            return m.group(1) if m.groups() else m.group(0)
    return ""


def parse_exact_transactionlines(path: str | Path, cfg: Config) -> list[LedgerPosting]:
    """Exact Online REST financialtransaction/TransactionLines (OData v2 JSON: {"d": {"results": [...]}}).

    Lines sharing an EntryID form one booking. For each line on a PSP clearing account the category
    is taken from the other lines of the same entry (their GLAccountCode via cfg.offset_categories).
    Type 10 = opening balance. AmountDC is signed: debit positive.
    """
    data = json.loads(Path(path).read_text())
    rows = data["d"]["results"] if isinstance(data, dict) and "d" in data else data
    by_entry: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_entry[r["EntryID"]].append(r)
    clearing = set(cfg.clearing_accounts.values())
    out: list[LedgerPosting] = []
    for entry, rs in by_entry.items():
        for r in rs:
            code = str(r["GLAccountCode"]).strip()
            if code not in clearing:
                continue
            amt = money(r["AmountDC"])
            desc = r.get("Description") or ""
            if int(r.get("Type") or 0) == 10:
                cat = Category.OPENING
            else:
                others = [(str(o["GLAccountCode"]).strip(), money(o["AmountDC"])) for o in rs if o is not r]
                cat = _entry_category([(c, a) for c, a in others if c != code], amt, desc, cfg)
            out.append(LedgerPosting(
                posting_id=f"{r.get('EntryNumber')}-{r.get('LineNumber')}", account=code,
                date=_exact_date(r["Date"]), amount=amt, currency=r.get("Currency") or cfg.ledger_currency,
                reference=_reference(str(r.get("YourRef") or ""), desc, cfg, str(r.get("Notes") or "")), description=desc,
                category=cat))
    return out


# ---------------------------------------------------------------- Exact Online CSV export (Import/Export > Transactions)
# Verified against an Exact Online trial export (tests/fixtures/exact_transactions_export.csv):
# UTF-16 LE with BOM, tab-separated, every field quoted, dates dd-mm-yyyy, amounts in the
# administration's locale ("21.078,00", negatives as " -55.000,00"), and a combined column such as
# "GLAccountCodeDescription" exported as two columns, "...Code" and "...Description".
_EXACT_COLUMNS = {
    "gl": ("GLAccountCode", "GLAccountCodeDescriptionCode", "GLAccount"),
    "amount": ("AmountDC", "Amount"),
    "date": ("EntryDate", "Date"),
    "entry": ("EntryNumber", "EntryID"),
    "description": ("Description",),
    "yourref": ("YourRef",),
    "offset": ("OffsetGLCode", "OffsetGLCodeDescriptionCode"),
    "type": ("TransactionType", "Type"),
    "line": ("LineNumber",),
    "currency": ("Currency",),
}


def read_exact_export(path: str | Path) -> list[dict]:
    """Rows of an Exact Online CSV export, whatever its encoding (UTF-16 or UTF-8) and delimiter."""
    raw = Path(path).read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig")
    head = text.split("\n", 1)[0]
    delim = "\t" if "\t" in head else ";" if head.count(";") > head.count(",") else ","
    rows = list(csv.DictReader(io.StringIO(text, newline=""), delimiter=delim))
    return [{(k or "").strip().replace(" ", ""): (v or "") for k, v in r.items()} for r in rows]


def is_exact_export(path: str | Path) -> bool:
    try:
        cols = read_exact_export(path)[0].keys() if Path(path).stat().st_size else []
    except (UnicodeDecodeError, IndexError):
        return False
    return any(c in cols for c in _EXACT_COLUMNS["amount"]) and any(c in cols for c in _EXACT_COLUMNS["gl"])


def _exact_amount(s: str) -> Decimal:
    """'21.078,00', ' -55.000,00', '1,234.56', '1234.56' -> Decimal. AmountDC always carries 2 decimals,
    so a lone separator followed by exactly 3 digits is a thousands separator."""
    s = s.replace("\xa0", "").replace(" ", "").strip()
    if not s:
        return Decimal("0.00")
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", "") if re.search(r",\d{3}$", s) else s.replace(",", ".")
    elif re.search(r"\.\d{3}$", s):
        s = s.replace(".", "")
    return money(s)


def parse_exact_csv(path: str | Path, cfg: Config) -> list[LedgerPosting]:
    """Exact Online Import/Export > Transactions CSV. Same entry logic as the REST parser: lines sharing
    an EntryNumber form one booking; the clearing line's category comes from its offset lines. The
    export's column set is user-chosen, so every column but gl code, amount, date and entry is optional
    (OffsetGLCode, TransactionType, YourRef and LineNumber are used when present)."""
    rows = read_exact_export(path)
    if not rows:
        return []
    cols = {k: next((c for c in cands if c in rows[0]), None) for k, cands in _EXACT_COLUMNS.items()}
    missing = [k for k in ("gl", "amount", "date", "entry") if cols[k] is None]
    if missing:
        raise ValueError(f"Exact export lacks columns for {missing}; header is {sorted(rows[0])}")
    get = lambda r, k: r.get(cols[k], "") if cols[k] else ""  # noqa: E731
    by_entry: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_entry[get(r, "entry").strip()].append(r)
    clearing = set(cfg.clearing_accounts.values())
    out: list[LedgerPosting] = []
    for entry, rs in by_entry.items():
        for i, r in enumerate(rs, start=1):
            code = get(r, "gl").strip()
            if code not in clearing:
                continue
            amt = _exact_amount(get(r, "amount"))
            desc = get(r, "description").strip()
            if get(r, "type").strip() == "10":
                cat = Category.OPENING
            else:
                others = [(get(o, "gl").strip(), _exact_amount(get(o, "amount"))) for o in rs if o is not r]
                cat = _entry_category([(c, a) for c, a in others if c != code], amt, desc, cfg,
                                      explicit_offset=get(r, "offset").strip())
            line_no = get(r, "line").strip() or str(i)
            out.append(LedgerPosting(
                posting_id=f"{entry}-{line_no}", account=code, date=_d(get(r, "date")), amount=amt,
                currency=get(r, "currency").strip() or cfg.ledger_currency,
                reference=_reference(get(r, "yourref"), desc, cfg), description=desc, category=cat))
    return out
