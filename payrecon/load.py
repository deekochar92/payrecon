"""Load a folder (or explicit files) of source exports into a Dataset."""
from __future__ import annotations

from pathlib import Path

from .config import Config
from .models import Dataset, LedgerPosting
from .parsers import (is_exact_export, parse_adyen, parse_camt053, parse_exact_csv,
                      parse_exact_transactionlines, parse_ledger, parse_mollie, parse_stripe)


def load_ledger(path: str | Path, cfg: Config) -> list[LedgerPosting]:
    """Exact REST JSON by extension, Exact CSV export by its header, else the generic ledger CSV."""
    if str(path).endswith(".json"):
        return parse_exact_transactionlines(path, cfg)
    if is_exact_export(path):
        return parse_exact_csv(path, cfg)
    return parse_ledger(path, cfg)


def load(stripe=None, mollie=None, adyen=None, bank=None, ledger=None, cfg: Config | None = None) -> Dataset:
    cfg = cfg or Config()
    lines, payouts = [], []
    for path, fn in ((stripe, parse_stripe), (mollie, parse_mollie), (adyen, parse_adyen)):
        if path:
            ls, ps = fn(path)
            lines += ls
            payouts += ps
    led = load_ledger(ledger, cfg) if ledger else []
    return Dataset(lines=lines, payouts=payouts, bank=parse_camt053(bank) if bank else [], ledger=led)


def load_folder(folder: str | Path, cfg: Config | None = None) -> Dataset:
    f = Path(folder)
    pick = lambda name: str(f / name) if (f / name).exists() else None  # noqa: E731
    if pick("dataset.json"):                      # an anonymised bundle (payrecon anonymise)
        from .anonymise import load_dataset
        return load_dataset(f / "dataset.json")
    return load(stripe=pick("stripe_payout_reconciliation.csv"), mollie=pick("mollie_settlements.json"),
                adyen=pick("adyen_settlement_details.csv"), bank=pick("bank_camt053.xml"),
                ledger=pick("exact_transactionlines.json") or pick("exact_transactions.csv")
                or pick("ledger_export.csv"), cfg=cfg)
