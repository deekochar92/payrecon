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
- `payrecon/hosted/`: the multi-tenant hosted app (roadmap 6.1/6.2/6.6): `db.py` schema (SQLAlchemy Core; Postgres or SQLite), `crypto.py` per-tenant keys, `auth.py`, `app.py` routes + `Store`, `stripe.py` Reporting API connector, `adyen.py` settlement report download per batch (LEA-60), `schedule.py` monthly drafts + daily alerts + scheduler thread, `exact.py` Exact Online OAuth + ledger read + GeneralJournalEntries write-back (6.3), `mail.py` SMTP mailer + message texts (LEA-74), `ops.py` health + backup dump/restore/verify (LEA-76), `jobs.py` background jobs + worker thread (LEA-68; inline without a worker), `entry.py` ASGI entry (scheduler + worker threads); `Dockerfile`, `render.yaml`
- `payrecon/llm.py`: LLM layer, pure part (digest, prompt, schema, amount check; roadmap 6.5); `payrecon/hosted/llm.py` makes the one SDK call
- `payrecon/periods.py`: month in context (opening check, in-transit follow-up, carried breaks) and closing rules (LEA-56/70), pure
- `payrecon/rules.py`: rule learning from decisions (signature, propose, replay, apply; roadmap 6.4), pure
- `payrecon/review.py`: decisions on breaks, `decisions.json` per run (roadmap 3.3)
- `payrecon/export.py`: Excel workbook and decision-aware entry selection (roadmap 3.4, optional `[export]` extra)
- `payrecon/report.py`: HTML report, `journal_entries.csv` in Exact's Import Service layout, breaks JSON
- `payrecon/synth.py`: synthetic month generator in official formats (including the Exact CSV layout) with planted breaks and ground truth
- `payrecon/evaluate.py`: scoring against ground truth
- `config/exact_sample_tenant.json`: tenant config for Exact's sample administration chart of accounts
- `scripts/stripe_seed.py`: seeds a Stripe test account and downloads the real Stripe report (roadmap 1.4); offline tests in `tests/test_stripe_seed.py`; `tests/test_stripe_real.py` verifies the downloaded report against the ground truth (skips until the CSV exists)
- `tests/fixtures/`: Adyen docs rows and full published sample, Mollie docs settlement, ABN AMRO camt.053 sample, Exact Online trial exports (transactions, GL accounts)

## Current step (update when it changes)
Phase 3 (M1 demo slice), opened by the owner on 2026-09-24; of the two Phase 1 leftovers only Mollie remains. 3.1 to 3.4 are done. `journal_entries.csv` imported into the Exact trial on 2026-09-24 (17 bookings, 0 errors) via Import/Export > Financial > Memorial entries > Import: no header lines per booking, new booking at a changing value in column 1, `;`, decimal `,`, headerless file (`csv_header_row` now defaults to False), header fields mapped by hand (Document number, Diary: Code, Financial year, Period), line fields on the next step. Constraints learned: memorial lines on Debiteuren need a relation (sale-side entries use `suspense`); GL accounts must exist. 3.5 code is done: `payrecon/web/demo.py` (stateless, synthetic only, decisions in localStorage) with root `main.py` (Vercel FastAPI preset entry point) + `vercel.json` (region fra1, headers only; rewrites are application routes under this preset, so none) + `requirements.txt`. Live as Vercel project payrecon-ddc8 since 2026-09-24 (every push to `main` redeploys). Phase 3 gate passed on 2026-09-24 (outsider ran the demo, decided on a break, downloaded the Exact file, no help). Owner decision 2026-10-09: build the product end to end ahead of the gates; Mollie, pilots and the one-pager parked. Phase 6 started: 6.1 code done (`payrecon/hosted/`, `python -m payrecon serve --hosted`, tests in `tests/test_hosted.py`), 6.2 Stripe connector done; live on Render at https://payrecon-ot7p.onrender.com since 2026-10-09 (`render.yaml`; every push to `main` redeploys). 6.6 done for what the Stripe data allows (`payrecon/hosted/schedule.py`: monthly draft + daily alerts, scheduler thread started by `entry.py`). 6.3 read side built (`payrecon/hosted/exact.py`; `EXACT_CLIENT_ID`/`EXACT_CLIENT_SECRET`/`EXACT_COUNTRY` env) and verified against the trial administration on 2026-10-11 through the owner's internal App Center app (LEA-58 done; no developer licence needed for one's own administration). The product backlog now lives in Linear (project PayRecon, LEA-41..83; this file and ROADMAP.md stay the technical source of truth). 2026-10-11: Exact's developer licence asks for a VAT number, so the business registration (LEA-83) is on the critical path for LEA-58; the owner said to keep building and to park owner-blocked items as Linear issues. Users and email done (LEA-73/74/67: roles, invitations, password reset, SMTP via env, alert digests; tests in `tests/test_users_mail.py`). Schema note: live Postgres is created by `metadata.create_all`, which never alters existing tables; add new tables, not new columns, until a migration step exists. Operations built (LEA-76: `/health`, backup dump/restore/verify CLI, 500s logged to audit; owner verifies Render backups and runs one `verify`). Write-back done and verified with a real posting into the trial on 2026-10-11 (LEA-69, `bookings` table). Deletion done (LEA-55: run and workspace, key destroyed). Rule learning done (LEA-71, `/rules`). Months in context + close period done (LEA-56/70, `closures` table, re-check via Exact). 2FA, rate limit and sessions done (LEA-75). Bank via Exact done and verified on the trial's July 2026 (LEA-61 step 1, `bank_camt`, 2026-10-11: nine bank lines, one per transaction); the automatic month (LEA-66) and the Adyen report download (LEA-60, `payrecon/hosted/adyen.py`) built but not yet seen live (LEA-66 needs Stripe connected plus the monthly schedule on; LEA-60 an Adyen test account). Onboarding checklist done (LEA-82). LLM layer built (LEA-72: prose only, every amount checked against the engine; owner sets `ANTHROPIC_API_KEY`). Job queue done (LEA-68). Everything buildable without owner input is built; what remains needs the owner: business registration (LEA-83), automatic month on a real administration (LEA-66) and the open-banking decision (LEA-61 step 2), email provider (LEA-74), Anthropic key (LEA-72), Adyen test account (LEA-60), Mollie export (LEA-46/59), monitoring and backup check (LEA-76), pricing decision (LEA-80, then LEA-81 billing), pilots (LEA-79), one-pager brackets (LEA-77), domain (LEA-78).

Hosting decision (delegated 2026-10-09): Render, Frankfurt, Docker web service + managed Postgres via `render.yaml`; all tenant data as Fernet blobs in Postgres under a per-tenant key wrapped by `PAYRECON_SECRET`; the demo stays on Vercel. The `payrecon/hosted/` package is the only code that imports a database driver or a network module; the engine stays stdlib-only (a test scans the top-level package).

Stack decision (owner delegated, 2026-09-24): FastAPI + Jinja2 for the web layer; the engine, parsers and CLI import only the standard library. The web libraries are base dependencies in pyproject.toml because Vercel installs from it and ignores requirements.txt (found 2026-09-24). M1 runs locally (`payrecon serve`); the same app is hosted on synthetic data in 3.5.

Still open from Phase 1:
- Mollie has no real file yet. Settlements do not exist in Mollie test mode (business-operations endpoints are live-only), so it takes one real settled payment on a live account (export from Administration > Settlements) or a merchant's export. Expect a CSV from the Dashboard rather than the Settlements API JSON the parser reads; add a CSV parser with that file as its fixture.
- Stripe 1.4 closed 2026-10-09: `tests/fixtures/stripe_test_mode_itemized.csv` + `stripe_seed_out/*.json`, strict test in `tests/test_stripe_real.py`.

Verified against real files:
- ABN AMRO camt.053 (2013 sample): Sts, batched TxDtls, entries without NtryDtls, duplicate AcctSvcrRef, Strd references, AddtlNtryInf tags
- Exact Online Transactions CSV: UTF-16 tab layout, Dutch amounts, dd-mm-yyyy, AmountDC debit positive, multi-line bank entries
- Adyen: Balancetransfer, Settled (EUR, USD with FX), Fee rows; a whole batch nets to 0.00
- Exact Online memorial import: `journal_entries.csv` layout books in a trial administration

- Stripe sandbox itemized payout report (full, 37 rows, 3 payouts, 2026-10-09): timestamps `YYYY-MM-DD HH:MM:SS`, columns in the requested order, `source_id` is the charge id (`ch_`), not the payment intent; GBP rows carry `customer_facing_amount` in GBP with `gross`/`fee`/`net` in EUR; the dispute row has gross -61.98, fee 20.00 (the dispute fee), net -81.98; a refund of a GBP charge settles at a slightly different EUR amount than the charge (36.43 vs 36.49); the sandbox pays out the next business day, not after 3 days; the dispute withdrawal was paid out (25 Sep) before the disputed charge itself (29 Sep); a restricted key needs Reporting > Financial Reports: Write and Files: Read (the result download is a file; found on the first live pull from the hosted app, 2026-10-11)
- Exact Online REST API (trial administration, 2026-10-11): `system/Divisions` has no `HID`; `bulk/Financial/TransactionLines` rejects `$filter` on `GLAccountCode` (filter on the `GLAccount` guid from `financial/GLAccounts`); `financial/ReportingBalance` accepts the guid filter and returned August's closing as September's opening; AmountDC debit positive as in the CSV export; 17 memorial bookings read back as 17 postings; `generaljournalentry/GeneralJournalEntries` POST (JournalCode, FinancialYear/Period, lines with GLAccount guid, AmountFC debit positive / credit negative, Notes) booked the first real entries into journal 90 the same day; they land as status Open ("To process" in Exact, a person finalises them), dated at the line's event date in period 9, with Exact document numbers 26900004/5; the re-check read them back (closing 86.90 → 281.88 to the cent); `financialtransaction/BankEntryLines` (July 2026 of the trial): one EntryID/EntryNumber is a whole bank statement whose lines are different transactions (nine payees in one entry), AmountDC of the offset lines is negative for money in, AccountName carries the counterparty and is empty for lines without a relation; `bank_camt` therefore groups by entry + date + counterparty, not by entry; the two payrecon bookings came back without a usable reference (no YourRef, the workspace had no reference pattern) and were not matched to their Stripe charges: fixed by writing `ref:<reference>` into Notes, reading Notes back, and an amount + date match for unreferenced sale postings when the pair is unique on the day; after that, the September month tied out end to end (36 entries booked in one click, re-check difference 0.00)

Unverified so far:
- Adyen Refunded and MerchantPayout rows (docs example only)
- Exact Type codes on the CSV export (the default column set has no TransactionType column)
