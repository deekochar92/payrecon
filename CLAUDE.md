# payrecon: context for Claude Code sessions

## What this is
Multi-PSP payout reconciliation for EU mid-market finance teams. Inputs:
- Stripe, Mollie and Adyen settlement exports
- a camt.053 bank statement
- the ledger (Exact Online TransactionLines JSON, Exact Online Transactions CSV export, or generic CSV)

Output: a proof, to the cent, of each PSP clearing account. Every difference is classified into one of 12 break classes, with an explanation and a proposed journal entry.

## Source of truth
**`ROADMAP.md`** in the repo root is the technical source of truth: what to build next, in which order, and the gates (⛔) where the owner confirms the business side. Tick items there as they close and update "Current step" below. Business, legal and sales work lives in the owner's Claude project "Future Product" (Payrecon Build Checklist); the two only meet at the gates.

## Rules
- Numbers come from deterministic code. An LLM may write prose, but never an amount that gets booked.
- Money is `Decimal`, quantised to cents. Never use floats in the engine.
- Every parser change gets a test fixture from a real or official sample file (`tests/fixtures/`).
- `python -m pytest -q` and `python -m payrecon eval --seeds 20` must stay green. The eval must find 100% of planted breaks with 0 false positives.
- Never commit real customer data. Anonymised fixtures only.
- Excluded market: betting/iGaming operators (owner's employment contract).
- Stay on the roadmap order; don't add side features that aren't on it.

## Where things are
- `payrecon/engine.py`: L2 payout integrity, L1 payout to bank, L3 lines to ledger, clearing proof
- `payrecon/parsers.py`: Stripe itemized.7 CSV, Mollie settlements JSON, Adyen settlement details CSV, camt.053, Exact TransactionLines JSON, Exact Transactions CSV export (`parse_exact_csv`), ledger CSV
- `payrecon/load.py`: picks the ledger parser by extension/header
- `payrecon/anonymise.py`: salted-hash anonymiser and the canonical `dataset.json` bundle (`payrecon anonymise`, roadmap 3.1)
- `payrecon/detect.py`: content-based format detection (roadmap 3.2)
- `payrecon/web/app.py` + `templates/`: FastAPI upload page and review screen, runs stored under `payrecon_runs/<id>/`
- `payrecon/example.py`: the hand-checkable worked example shown at `/demo/example` (canonical records, two planted mistakes, arithmetic for the page)
- `payrecon/review.py`: decisions on breaks, `decisions.json` per run (roadmap 3.3)
- `payrecon/export.py`: Excel workbook and decision-aware entry selection (roadmap 3.4, optional `[export]` extra)
- `payrecon/report.py`: HTML report, `journal_entries.csv` in Exact's Import Service layout, breaks JSON
- `payrecon/synth.py`: synthetic month generator in official formats (including the Exact CSV layout) with planted breaks and ground truth
- `payrecon/evaluate.py`: scoring against ground truth
- `config/exact_sample_tenant.json`: tenant config for Exact's sample administration chart of accounts
- `scripts/stripe_seed.py`: seeds a Stripe test account and downloads the real Stripe report (roadmap 1.4); offline tests in `tests/test_stripe_seed.py`; `tests/test_stripe_real.py` verifies the downloaded report against the ground truth (skips until the CSV exists)
- `tests/fixtures/`: Adyen docs rows and full published sample, Mollie docs settlement, ABN AMRO camt.053 sample, Exact Online trial exports (transactions, GL accounts)

## Current step (update when it changes)
Phase 3 (M1 demo slice), opened by the owner on 2026-09-24 with two Phase 1 items still pending. 3.1 to 3.4 are done. `journal_entries.csv` imported into the Exact trial on 2026-09-24 (17 bookings, 0 errors) via Import/Export > Financial > Memorial entries > Import: no header lines per booking, new booking at a changing value in column 1, `;`, decimal `,`, headerless file (`csv_header_row` now defaults to False), header fields mapped by hand (Document number, Diary: Code, Financial year, Period), line fields on the next step. Constraints learned: memorial lines on Debiteuren need a relation (sale-side entries use `suspense`); GL accounts must exist. 3.5 code is done: `payrecon/web/demo.py` (stateless, synthetic only, decisions in localStorage) with root `main.py` (Vercel FastAPI preset entry point) + `vercel.json` (region fra1, headers only; rewrites are application routes under this preset, so none) + `requirements.txt`. Live as Vercel project payrecon-ddc8 since 2026-09-24 (every push to `main` redeploys). Phase 3 gate passed on 2026-09-24 (outsider ran the demo, decided on a break, downloaded the Exact file, no help). Open in order: 3.6 ledger conventions (waits on customer calls), 4.5 security one-pager (drafted in `docs/security.md`, owner fills the brackets), plus the Phase 1 leftovers below.

Stack decision (owner delegated, 2026-09-24): FastAPI + Jinja2 for the web layer; the engine, parsers and CLI import only the standard library. The web libraries are base dependencies in pyproject.toml because Vercel installs from it and ignores requirements.txt (found 2026-09-24). M1 runs locally (`payrecon serve`); the same app is hosted on synthetic data in 3.5.

Still open from Phase 1:
- 1.4: Stripe test mode. `scripts/stripe_seed.py` is written; the owner runs it (once a day, three days) and downloads the itemized payout reconciliation report. Then run `parse_stripe` against that file, check it against the `stripe_seed_*.json` ground truth, and add both as fixtures (this closes 1.5 for Stripe). All three days seeded (2026-09-24/25/26; see `stripe_seed_out/`); day labels follow Europe/Amsterdam; the sandbox's payout schedule was switched to daily automatic via live mode. The Reporting API works in the sandbox. First report downloaded 2026-09-26: 24 rows, one payout, days 1 and 2 complete (20/30 charges, 3/5 refunds, the dispute), all matching the ground truth via `tests/test_stripe_real.py`. Remaining: run `report` again around 2026-09-28 so day 3's payout is included, then copy the CSV to `tests/fixtures/stripe_test_mode_itemized.csv` (strict coverage) and tick 1.4 and Stripe in 1.5. Watch for: `payment_metadata[order_id]` only present if the column was selected, `automatic_payout_id` empty for manual payouts, GBP rows with `customer_facing_currency=gbp` and `currency=eur`.
- Mollie has no real file yet; a settlement export from a Mollie test account would close it.

Verified against real files:
- ABN AMRO camt.053 (2013 sample): Sts, batched TxDtls, entries without NtryDtls, duplicate AcctSvcrRef, Strd references, AddtlNtryInf tags
- Exact Online Transactions CSV: UTF-16 tab layout, Dutch amounts, dd-mm-yyyy, AmountDC debit positive, multi-line bank entries
- Adyen: Balancetransfer, Settled (EUR, USD with FX), Fee rows; a whole batch nets to 0.00
- Exact Online memorial import: `journal_entries.csv` layout books in a trial administration

- Stripe sandbox itemized payout report (2026-09-26, first 24 rows): timestamps `YYYY-MM-DD HH:MM:SS`, columns in the requested order, `source_id` is the charge id (`ch_`), not the payment intent; GBP rows carry `customer_facing_amount` in GBP with `gross`/`fee`/`net` in EUR; the dispute row has gross -61.98, fee 20.00 (the dispute fee), net -81.98; a refund of a GBP charge settles at a slightly different EUR amount than the charge (36.43 vs 36.49); the sandbox paid out about 11 hours after the first charges, not 3 days

Unverified so far:
- Adyen Refunded and MerchantPayout rows (docs example only)
- Exact Type codes on the CSV export (the default column set has no TransactionType column)
