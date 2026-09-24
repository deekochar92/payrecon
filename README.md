# payrecon — M0 reconciliation engine

![tests](https://github.com/deekochar92/payrecon/actions/workflows/tests.yml/badge.svg)

Multi-PSP payout reconciliation for EU finance teams. This first milestone (M0) matches Stripe, Mollie and Adyen settlement data against a camt.053 bank statement and the ledger's PSP clearing accounts. For each clearing account it proves the balance to the cent. Every difference comes out as one of 12 classified breaks, with a plain-language explanation and a proposed journal entry.

## Quick start

```bash
pip install pytest            # only dependency, for tests; the engine is stdlib-only
python -m payrecon demo --seed 3 --out demo_out     # synthetic month -> demo_out/report.html
python -m payrecon eval --seeds 20                   # precision/recall on planted breaks
python -m pytest -q
```

Reconcile real exports:

```bash
python -m payrecon run --period 2026-08 --as-of 2026-09-07 \
  --stripe stripe_payout_reconciliation.csv --mollie mollie_settlements.json \
  --adyen adyen_settlement_details.csv --bank bank_camt053.xml --ledger ledger_export.csv \
  [--config tenant.json] --out out/
```

Outputs: `report.html` (clearing proof and break list), `journal_entries.csv` (semicolon-separated, Exact-style import layout), `breaks.json`.

## Layout

| File | What it does |
| --- | --- |
| `models.py` | Canonical records (SettlementLine, Payout, BankLine, LedgerPosting, Break, Proof) and sign conventions |
| `parsers.py` | Stripe itemized payout reconciliation CSV, Mollie settlements JSON, Adyen settlement details CSV, camt.053, ledger CSV |
| `engine.py` | L2 payout integrity, L1 payout ↔ bank (reference, amount+date, many-to-one), L3 lines ↔ ledger (order ref, daily totals), clearing proof |
| `explain.py` | Templated explanations: exact by construction, no LLM |
| `entries.py` | Proposed correcting entries per break class |
| `config.py` | Chart of accounts, PSP counterparty names, windows, tolerance (override with JSON) |
| `synth.py` | Synthetic month generator writing real-format files, plus `ground_truth.json` of planted breaks |
| `evaluate.py` | Scores the engine against ground truth |
| `report.py` | HTML, JE CSV and JSON outputs |

## Ledger CSV expected columns

`entry_id, date, account, offset_account, description, reference, debit, credit, currency`. Rows on the clearing accounts (1105/1106/1107 by default). Categories come from `offset_account` (1300 sale/refund by sign, 4410 fee, 4420 chargeback, 1100 payout), with keyword fallback on the description. Opening balance = all postings before the period start.

## Known limits (M0)

- Parser column names follow public documentation and **must be checked against a real export** before a pilot.
- Synthetic results are 100% because the generator and the engine share the same accounting conventions. That is a regression test, not evidence of real-world accuracy.
- One ledger currency (EUR). Settlement in other currencies, partial captures, split payments, VAT on PSP fees and weekend payout batching are not handled yet.
- A posted reserve reclassification (Dr 1150 / Cr clearing) is not yet recognised in the next period's proof.
- The LLM layer is not wired; unexplained items are listed as such.
