"""Anonymiser and the canonical dataset bundle (roadmap 3.1).

Privacy design: the source exports are parsed on the customer's machine; only canonical records leave it.
- every reference (order ids, PSP ids, payout ids, bank references, ledger references) is replaced by an
  HMAC-SHA256 of it under a salt that stays with the customer, so the same order gets the same token on the
  PSP side and in the ledger and matching still works;
- free text (bank remittance, ledger descriptions, PSP descriptions) is reduced to the hashed references it
  contained; names, addresses and emails never make it into the canonical model in the first place;
- bank counterparties become the PSP name when they are a PSP, else a hashed token;
- amounts, currencies, dates and account codes are untouched, so the anonymised month reconciles to the cent
  with the same breaks (only their keys are hashed).
The salt is written to a file next to the input and reused on later months, so cross-period references keep
matching. Never send the salt with the bundle.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

from .config import Config
from .models import BankLine, Category, Dataset, LedgerPosting, LineType, Payout, SettlementLine

PSP_LABEL = {"stripe": "STRIPE", "mollie": "MOLLIE", "adyen": "ADYEN"}


class Hasher:
    def __init__(self, salt: str):
        self._key = salt.encode()

    def __call__(self, value: str) -> str:
        value = (value or "").strip()
        if not value:
            return ""
        return "H" + hmac.new(self._key, value.upper().encode(), hashlib.sha256).hexdigest()[:16].upper()


def load_or_create_salt(path: str | Path) -> str:
    p = Path(path)
    if p.exists():
        return p.read_text().strip()
    salt = secrets.token_hex(32)
    p.write_text(salt + "\n")
    return salt


def anonymise(ds: Dataset, cfg: Config, salt: str) -> Dataset:
    h = Hasher(salt)
    refs: set[str] = set()
    for l in ds.lines:
        refs.update(x for x in (l.line_id, l.psp_reference, l.merchant_reference) if x)
    for p in ds.payouts:
        refs.update(x for x in (p.payout_id, p.bank_reference) if x)
    for b in ds.bank:
        refs.update(x for x in (b.line_id, b.bank_reference) if x)
    for x in ds.ledger:
        refs.update(y for y in (x.reference,) if y)
    refs = {r for r in refs if len(r) >= 4}          # short tokens would match inside unrelated text
    by_len = sorted(refs, key=len, reverse=True)

    def text(s: str) -> str:
        """Free text -> the hashed references it mentions (longest first, each once), nothing else."""
        up = (s or "").upper()
        found = []
        for r in by_len:
            if r.upper() in up:
                found.append(h(r))
                up = up.replace(r.upper(), " ")
        return " ".join(found)

    lines = [replace(l, line_id=h(l.line_id), psp_reference=h(l.psp_reference),
                     merchant_reference=h(l.merchant_reference), payout_id=h(l.payout_id) or None)
             for l in ds.lines]
    payouts = [replace(p, payout_id=h(p.payout_id), bank_reference=h(p.bank_reference)) for p in ds.payouts]
    bank = []
    for b in ds.bank:
        psp = cfg.psp_for_counterparty(b.counterparty)
        bank.append(replace(b, line_id=h(b.line_id), counterparty=PSP_LABEL.get(psp, psp.upper()) if psp
                            else h(b.counterparty), remittance=text(b.remittance),
                            bank_reference=h(b.bank_reference)))
    ledger = [replace(x, posting_id=h(x.posting_id), reference=h(x.reference),
                      description=(x.category.value + " " + text(x.description)).strip()) for x in ds.ledger]
    return Dataset(lines=lines, payouts=payouts, bank=bank, ledger=ledger)


# ---------------------------------------------------------------- canonical bundle (dataset.json)
def _enc(o):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, date):
        return o.isoformat()
    if isinstance(o, (LineType, Category)):
        return o.value
    raise TypeError(type(o))


def dump_dataset(ds: Dataset, path: str | Path, meta: dict | None = None) -> None:
    doc = {"format": "payrecon-dataset/1", "meta": meta or {},
           "lines": [l.__dict__ for l in ds.lines], "payouts": [p.__dict__ for p in ds.payouts],
           "bank": [b.__dict__ for b in ds.bank], "ledger": [x.__dict__ for x in ds.ledger]}
    Path(path).write_text(json.dumps(doc, default=_enc, indent=1))


def load_dataset(path: str | Path) -> Dataset:
    doc = json.loads(Path(path).read_text())
    if doc.get("format") != "payrecon-dataset/1":
        raise ValueError(f"{path}: not a payrecon dataset bundle")
    d = lambda s: date.fromisoformat(s) if s else None  # noqa: E731
    m = lambda s: Decimal(s) if s is not None else None  # noqa: E731
    lines = [SettlementLine(psp=r["psp"], line_id=r["line_id"], type=LineType(r["type"]), gross=m(r["gross"]),
                            fee=m(r["fee"]), net=m(r["net"]), currency=r["currency"], event_date=d(r["event_date"]),
                            payout_id=r["payout_id"], psp_reference=r["psp_reference"],
                            merchant_reference=r["merchant_reference"], original_amount=m(r["original_amount"]),
                            original_currency=r["original_currency"]) for r in doc["lines"]]
    payouts = [Payout(psp=r["psp"], payout_id=r["payout_id"], amount=m(r["amount"]), currency=r["currency"],
                      paid_date=d(r["paid_date"]), bank_reference=r["bank_reference"],
                      amount_from_lines=r["amount_from_lines"]) for r in doc["payouts"]]
    bank = [BankLine(line_id=r["line_id"], booking_date=d(r["booking_date"]), amount=m(r["amount"]),
                     currency=r["currency"], counterparty=r["counterparty"], remittance=r["remittance"],
                     bank_reference=r["bank_reference"]) for r in doc["bank"]]
    ledger = [LedgerPosting(posting_id=r["posting_id"], account=r["account"], date=d(r["date"]),
                            amount=m(r["amount"]), currency=r["currency"], reference=r["reference"],
                            description=r["description"], category=Category(r["category"])) for r in doc["ledger"]]
    return Dataset(lines=lines, payouts=payouts, bank=bank, ledger=ledger)
