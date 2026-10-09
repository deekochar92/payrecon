"""Tenant configuration: chart of accounts mapping, PSP counterparty names, tolerances.

Defaults use Dutch-style account numbers; every value can be overridden with a JSON file.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path


@dataclass
class Config:
    ledger_currency: str = "EUR"
    # PSP -> clearing account ("tussenrekening")
    clearing_accounts: dict = field(default_factory=lambda: {
        "stripe": "1105", "mollie": "1106", "adyen": "1107",
    })
    bank_account: str = "1100"
    accounts: dict = field(default_factory=lambda: {
        "receivables": "1300",
        "psp_fees": "4410",
        "bank_charges": "4411",
        "chargeback_losses": "4420",
        "sales_returns": "8010",
        "fx_result": "8900",
        "suspense": "2999",
        "psp_reserve": "1150",
    })
    # offset account -> ledger category (for ledger exports that carry the offset account)
    offset_categories: dict = field(default_factory=lambda: {
        "1300": "sale_or_refund",
        "4410": "fee",
        "4420": "chargeback",
        "1100": "payout",
        "8900": "fx",
    })
    # substrings (upper-case) that identify a PSP as bank counterparty
    counterparty_aliases: dict = field(default_factory=lambda: {
        "stripe": ["STRIPE"],
        "mollie": ["MOLLIE"],
        "adyen": ["ADYEN"],
    })
    # regex that finds the webshop order reference in a ledger description when the export has no
    # YourRef column (Exact's Transactions CSV export by default); group 1 if present, else the match
    reference_pattern: str | None = None
    # journal entries file (Exact Import Service layout): memorial journal code and number format
    memorial_journal: str = "90"
    csv_decimal_separator: str = ","
    csv_header_row: bool = False  # Exact's import wizard reads line 1 as data; a headerless file imported cleanly
    payout_arrival_window_days: int = 5
    missing_after_business_days: int = 3
    max_payouts_per_bank_credit: int = 4
    tolerance: Decimal = Decimal("0.01")

    @classmethod
    def load(cls, path: str | None) -> "Config":
        return cls.from_dict(json.loads(Path(path).read_text())) if path else cls()

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        cfg = cls()
        for k, v in data.items():
            if not hasattr(cfg, k):
                continue
            if k == "tolerance":
                v = Decimal(str(v))
            setattr(cfg, k, v)
        return cfg

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in self.__dataclass_fields__}
        d["tolerance"] = str(self.tolerance)
        return d

    def psp_for_counterparty(self, name: str) -> str | None:
        up = (name or "").upper()
        for psp, aliases in self.counterparty_aliases.items():
            if any(a in up for a in aliases):
                return psp
        return None

    def psp_for_clearing(self, account: str) -> str | None:
        for psp, acc in self.clearing_accounts.items():
            if acc == account:
                return psp
        return None
