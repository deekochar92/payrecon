# payrecon: context for Claude Code sessions

## What this is
Multi-PSP payout reconciliation for EU mid-market finance teams. Inputs:
- Stripe, Mollie and Adyen settlement exports
- a camt.053 bank statement
- the ledger (Exact Online TransactionLines, or CSV)

Output: a proof, to the cent, of each PSP clearing account. Every difference is classified into one of 12 break classes, with an explanation and a proposed journal entry.

## Rules
- Numbers come from deterministic code. An LLM may write prose, but never an amount that gets booked.
- Money is `Decimal`, quantised to cents. Never use floats in the engine.
- Every parser change gets a test fixture from a real or official sample file (`tests/fixtures/`).
- `python -m pytest -q` and `python -m payrecon eval --seeds 20` must stay green. The eval must find 100% of planted breaks with 0 false positives.
- Never commit real customer data. Anonymised fixtures only.
- Excluded market: betting/iGaming operators (owner's employment contract).
- Stay on the build checklist order; don't add side features that aren't on it.

## Where things are
- `payrecon/engine.py`: L2 payout integrity, L1 payout to bank, L3 lines to ledger, clearing proof
- `payrecon/parsers.py`: Stripe itemized.7 CSV, Mollie settlements JSON, Adyen settlement details CSV, camt.053, Exact TransactionLines JSON, ledger CSV
- `payrecon/synth.py`: synthetic month generator in official formats with planted breaks and ground truth
- `payrecon/evaluate.py`: scoring against ground truth
- Planning docs (checklist, product design, deep dive) live in the owner's Claude project "Future Product". The **Payrecon Build Checklist** there is the source of truth for what to build next.

## Current step (update when it changes)
Phase 1, format validation:
- 1.3: real public samples. ABN AMRO camt.053 zip, Adyen full sample report, Exact Online trial export.
- 1.4: Stripe test-mode itemized payout reconciliation report.
- 1.5: fix the parsers against those files and add them as fixtures.

Unverified so far:
- Stripe CSV column order and timestamp format
- Adyen Refunded and MerchantPayout rows
- a verbatim Dutch camt.053 file
- Exact Type codes and AmountDC sign
