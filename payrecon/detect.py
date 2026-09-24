"""Format auto-detection by content, never by file name (roadmap 3.2).

Each source format has a signature in its first bytes: a CSV header, a JSON key, an XML root. The detector
reads at most 64 KB, decodes UTF-8/UTF-16 as needed and returns the kind plus the evidence, so the upload
page can show *why* a file was taken for what it is.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

KINDS = {
    "stripe": "Stripe payout reconciliation report (itemized CSV)",
    "mollie": "Mollie settlements (JSON)",
    "adyen": "Adyen settlement details report (CSV)",
    "camt053": "Bank statement (ISO 20022 camt.053 XML)",
    "exact_json": "Exact Online TransactionLines (REST JSON)",
    "exact_csv": "Exact Online Transactions export (CSV)",
    "ledger_csv": "Ledger export (generic CSV)",
    "dataset": "payrecon anonymised dataset bundle (JSON)",
}
ROLE = {"stripe": "stripe", "mollie": "mollie", "adyen": "adyen", "camt053": "bank",
        "exact_json": "ledger", "exact_csv": "ledger", "ledger_csv": "ledger", "dataset": "dataset"}


@dataclass(frozen=True)
class Detection:
    kind: str            # a key of KINDS, or "unknown"
    evidence: str

    @property
    def label(self) -> str:
        return KINDS.get(self.kind, "Unknown format")

    @property
    def role(self) -> str | None:
        return ROLE.get(self.kind)


def _head_text(path: Path, n: int = 65536) -> str:
    raw = path.read_bytes()[:n]
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="ignore")
    return raw.decode("utf-8-sig", errors="ignore")


def _header_cols(line: str) -> set[str]:
    delim = "\t" if "\t" in line else ";" if line.count(";") > line.count(",") else ","
    return {c.strip().strip('"').strip() for c in line.split(delim)}


def detect(path: str | Path) -> Detection:
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        return Detection("unknown", "empty file")
    text = _head_text(p).lstrip()
    if not text:
        return Detection("unknown", "no readable text")

    if text.startswith("<"):
        if "BkToCstmrStmt" in text:
            m = re.search(r"camt\.053\.001\.(\d+)", text)
            return Detection("camt053", f"BkToCstmrStmt root, camt.053.001.{m.group(1) if m else '?'}")
        return Detection("unknown", "XML without BkToCstmrStmt (not a camt.053 statement)")

    if text.startswith(("{", "[")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8-sig"))
        except ValueError as e:
            return Detection("unknown", f"invalid JSON: {e}")
        if isinstance(doc, dict) and doc.get("format") == "payrecon-dataset/1":
            return Detection("dataset", "format payrecon-dataset/1")
        rows = doc.get("d", {}).get("results") if isinstance(doc, dict) and isinstance(doc.get("d"), dict) else doc
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and "GLAccountCode" in rows[0] \
                and "AmountDC" in rows[0]:
            return Detection("exact_json", "records with GLAccountCode and AmountDC")
        stl = doc.get("settlements") if isinstance(doc, dict) else doc
        if isinstance(stl, list) and stl and isinstance(stl[0], dict) and stl[0].get("resource") == "settlement":
            return Detection("mollie", f"{len(stl)} settlement object(s) with resource=settlement")
        if isinstance(doc, dict) and doc.get("resource") == "settlement":
            return Detection("mollie", "a single settlement object")
        return Detection("unknown", "JSON without a known signature")

    first = text.splitlines()[0]
    cols = _header_cols(first)
    if {"balance_transaction_id", "reporting_category"} <= cols:
        return Detection("stripe", "header has balance_transaction_id and reporting_category")
    if {"Psp Reference", "Merchant Account", "Batch Number"} <= cols:
        return Detection("adyen", "header has Psp Reference, Merchant Account, Batch Number")
    if "AmountDC" in cols and any(c in cols for c in ("GLAccountCode", "GLAccountCodeDescriptionCode", "GLAccount")):
        return Detection("exact_csv", "header has AmountDC and a GL account column")
    if {"entry_id", "account", "debit", "credit"} <= cols:
        return Detection("ledger_csv", "header has entry_id, account, debit, credit")
    return Detection("unknown", f"CSV header not recognised: {', '.join(sorted(cols))[:120]}")
