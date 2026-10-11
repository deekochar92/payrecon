# payrecon — M0 reconciliation engine

![tests](https://github.com/deekochar92/payrecon/actions/workflows/tests.yml/badge.svg)

Multi-PSP payout reconciliation for EU finance teams. This first milestone (M0) matches Stripe, Mollie and Adyen settlement data against a camt.053 bank statement and the ledger's PSP clearing accounts. For each clearing account it proves the balance to the cent. Every difference comes out as one of 12 classified breaks, with a plain-language explanation and a proposed journal entry.

## Quick start

```bash
pip install -e .[dev]         # pytest + httpx for tests; the engine itself is stdlib-only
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

Outputs: `report.html` (clearing proof and break list), `journal_entries.csv` (Exact Online Import Service layout, see below), `breaks.json`.

The technical roadmap lives in [`ROADMAP.md`](ROADMAP.md).

## Layout

| File | What it does |
| --- | --- |
| `models.py` | Canonical records (SettlementLine, Payout, BankLine, LedgerPosting, Break, Proof) and sign conventions |
| `parsers.py` | Stripe itemized payout reconciliation CSV, Mollie settlements JSON, Adyen settlement details CSV, camt.053, ledger CSV, Exact Online JSON and CSV exports |
| `engine.py` | L2 payout integrity, L1 payout ↔ bank (reference, amount+date, many-to-one), L3 lines ↔ ledger (order ref, daily totals), clearing proof |
| `explain.py` | Templated explanations: exact by construction, no LLM |
| `entries.py` | Proposed correcting entries per break class |
| `config.py` | Chart of accounts, PSP counterparty names, windows, tolerance (override with JSON) |
| `synth.py` | Synthetic month generator writing real-format files, plus `ground_truth.json` of planted breaks |
| `evaluate.py` | Scores the engine against ground truth |
| `report.py` | HTML, JE CSV and JSON outputs |
| `anonymise.py` | Salted-hash anonymiser and the canonical `dataset.json` bundle |
| `detect.py` | Content-based format detection for every accepted file type |
| `web/` | FastAPI upload page and review screen: detect, reconcile, review, download (optional `[web]` extra); `web/demo.py` is the stateless hosted demo |
| `review.py` | Decisions on breaks (confirm / change / dismiss / comment), stored per run |
| `export.py` | Excel workbook and decision-aware entry selection (optional `[export]` extra) |

## Local web app (roadmap 3.2)

```bash
pip install -e .                      # brings fastapi, uvicorn, jinja2, openpyxl; the engine itself needs none of them
python -m payrecon serve --port 8765  # open http://127.0.0.1:8765
```

Drop the exports on the page: formats are detected from file contents (`payrecon/detect.py`), never from names, and the detection table shows the evidence. One file per source (Stripe, Mollie, Adyen, camt.053, ledger) or a single anonymised bundle; a tenant config from `config/` can be selected. Each run is stored under `payrecon_runs/<id>/` with its inputs and outputs; the report, `journal_entries.csv` and `breaks.json` are downloadable. "Run synthetic month" reconciles a generated month with planted breaks for demos.

The run page is the review screen (roadmap 3.3): breaks are grouped by class and each one can be confirmed, changed to another class, dismissed or commented. Decisions are saved as `payrecon_runs/<id>/decisions.json`, keyed by the stable break id from `breaks.json`; they never alter an amount or the proof, only the label and status, and they are the raw material for rule learning later (6.4).

## Hosted demo (roadmap 3.5)

`python -m payrecon serve --demo` runs the stateless demo: synthetic months only, no upload, nothing stored on the server, review decisions kept in the visitor's browser. The same app deploys to Vercel from this repo: `main.py` at the repo root exposes `app` for Vercel's FastAPI preset, `vercel.json` pins the Frankfurt region, dependencies come from `pyproject.toml` (Vercel installs from it; `requirements.txt` mirrors them). Connect the GitHub repo in Vercel (it detects FastAPI), deploy; every push to `main` redeploys.

`/demo/example` is the worked example (`payrecon/example.py`): one PSP, five sales, one refund, two payouts and two planted mistakes, written out as a `dataset.json` bundle and run through the normal loader and engine. The page lists every input record, the proof, the breaks and the hand arithmetic, so a reader can confirm the reconciliation line by line; a test pins the figures.

## Hosted app (roadmap 6.1, 6.2)

```bash
pip install -e .[hosted]
PAYRECON_SECRET='a long random string' DATABASE_URL=sqlite:///payrecon_hosted.db python -m payrecon serve --hosted
```

`payrecon/hosted/` is the multi-tenant version: sign up creates a company workspace, every user belongs to one tenant, and every uploaded file, every output and every connector credential is stored in the database as a Fernet token under a data key that exists only for that tenant (wrapped by `PAYRECON_SECRET`). The engine runs on a temporary folder that is deleted after each call; downloads are regenerated from the stored inputs. Settings hold the tenant's chart of accounts (the `Config` fields) and a Stripe restricted key; with the key set, a run can pull the itemized payout reconciliation report for the period from Stripe's Reporting API instead of uploading it. Every sign-in, run, decision, download and settings change lands in the audit log. Settings also hold a schedule (roadmap 6.6): on a chosen day the Stripe report for last month is pulled into a *draft* run that waits for the bank statement and ledger; a daily check compares this month's Stripe data with last month's and raises alerts on the workspace page (fee-rate jump, new disputes, reserves or adjustments). The scheduler is a thread in the web process. Users (Linear LEA-73/74): the first account is the workspace owner; owners invite colleagues by email as owner or member (members run, review and download; owners change settings, connections and members), roles can be changed, members removed, and passwords reset by link. Email goes through any SMTP relay set by `PAYRECON_SMTP_URL` (`smtp://user:pass@host:587` with STARTTLS or `smtps://…:465`) and `PAYRECON_MAIL_FROM`; links use `PAYRECON_PUBLIC_URL`. Without those variables the app still works: invitation links are shown on screen instead of sent, and nothing is emailed. With them, new alerts and the draft-ready notice are emailed to every member as one digest per scheduler pass.

Exact Online connection (roadmap 6.3, `payrecon/hosted/exact.py`): with `EXACT_CLIENT_ID` / `EXACT_CLIENT_SECRET` (from Exact's App Center, redirect URI `https://<host>/connect/exact/callback`) set on the server, Settings shows "Connect Exact Online". The user logs in at Exact, picks the administration, and from then on a run (or a draft completion) reads the period's ledger from the API: transaction lines on the clearing accounts, the whole entries they belong to, and an opening balance from `financial/ReportingBalance`, written in the OData shape the existing parser reads. Tokens are stored encrypted per tenant and rotated on every refresh. The chart of accounts can be loaded to suggest account codes on the settings page. Adyen (LEA-60): a report download user (Customer Area) stored encrypted per tenant; at run time payrecon walks the settlement details reports batch by batch from the first batch number you give until Adyen has no more, keeps the batches of the period and hands the parser one CSV. Bank without upload (LEA-61): the bank entries of the period can be read from Exact's bank journal instead of uploading a camt.053 (they are written as a minimal camt.053 internally, so matching is unchanged). With Stripe and Exact connected, the scheduled monthly run needs no upload at all (LEA-66): report, ledger and bank are pulled, the month is reconciled, and the workspace shows "month ready" with the break count plus one alert per payout the bank has not received. Write-back (LEA-69): on a run page, "Book in Exact Online" posts every confirmed proposed entry that is not yet booked as a general journal entry in the memorial journal, one per break with the break id in the notes; each posting is recorded with Exact's entry number before the next one, so a click can never book twice, and a booked break's decision is frozen.

Months in context and closing (Linear LEA-56/70): a run page shows last month's run next to it: closing balance against this month's opening per PSP, whether last month's in-transit payouts arrived, and which breaks were already raised last month. When every break has a decision an owner closes the period, which locks the decisions and makes that run the reference for next month; with Exact connected, "Re-check against the ledger now" shows the proof against the ledger as it is after booking.

Month-end summary (roadmap 6.5, Linear LEA-72): with `ANTHROPIC_API_KEY` set, "Write the summary" on a run page asks Claude for a controller's summary of the month and one hypothesis per unexplained item (what to look for, where). The model sees only what the run page shows (proof, counts, explanations), never the files; every amount in its text is checked against the engine's figures and any sentence with a number the engine did not produce is dropped before display. It proposes nothing to book.

Rules (roadmap 6.4, Linear LEA-71): the workspace learns from decisions. Breaks of the same shape (class, PSP, explanation with numbers blanked) that were always decided the same way, at least twice and never otherwise, become a proposed rule on the Rules page, shown with its examples and what it would have done on past runs. An owner accepts it; from then on it pre-decides matching open breaks, marked "by rule", and a person can still overrule each one. Rules never change an amount or the proof.

Sign-in (Linear LEA-75): optional TOTP second factor per user with recovery codes (Account page), which an owner can require for the whole workspace; five failed attempts per email and client address block sign-in for 15 minutes; the Account page lists sessions and signs out all others.

Background jobs (Linear LEA-68): a run or a draft completion is queued and performed by a worker thread; the browser follows a progress page until the run opens. Without a worker (local development, tests) the job runs inside the request. Jobs are claimed atomically, so several web instances can share one database.

Operations (Linear LEA-76, `payrecon/hosted/ops.py`): `/health` reports database, scheduler's last pass, email and Exact configuration and the running commit (503 when the database is unreachable; Render's health check points at it). `python -m payrecon.hosted.ops dump backup.json` writes every table to one file with the tenant data still encrypted, `restore` loads it into an empty database, and `verify` decrypts one blob per tenant to prove that a backup and `PAYRECON_SECRET` still fit together (the restore drill). Unexpected errors are printed to the host log and written to the tenant's audit log as a failed `error` entry; the audit page shows the scheduler's last pass.

Deployment: `render.yaml` is a Render blueprint (one Docker web service plus Postgres, both in Frankfurt). In Render choose New > Blueprint, pick this repo, deploy. `PAYRECON_SECRET` is generated once by the blueprint: back it up with the database, the data cannot be read without it. The container runs `uvicorn payrecon.hosted.entry:app`; any host that runs a container with `DATABASE_URL` and `PAYRECON_SECRET` works the same.

## Private by design

The engine runs on files, offline: the package imports no network module (a test enforces it), and nothing is uploaded anywhere. When a month has to leave the customer's machine (a hosted demo, a pilot review), send the anonymised bundle instead of the exports:

```bash
python -m payrecon anonymise --folder exports/ --out anon/       # parses locally, writes anon/dataset.json
python -m payrecon run --period 2026-08 --folder anon/ --out out/  # same breaks, same proof, to the cent
```

What the bundle contains: canonical records only. Every reference (order ids, PSP ids, payout ids, bank and ledger references) is replaced by a salted HMAC-SHA256 token, consistently, so PSP lines and ledger postings still match; bank remittance and ledger descriptions are reduced to the hashed references they mention; non-PSP counterparties are hashed; PSP counterparties become `STRIPE`/`MOLLIE`/`ADYEN`. Names, addresses and emails never enter the canonical model. Amounts, currencies, dates and account codes are unchanged. The salt is written to `payrecon_salt.txt` next to where you run the command, reused for later months (cross-period refunds keep matching) and must stay with the customer.

## Stripe test data (roadmap 1.4)

```bash
export STRIPE_SECRET_KEY=sk_test_...     # test key only; live keys are refused
python scripts/stripe_seed.py --dry-run  # show what would be created
python scripts/stripe_seed.py            # once a day for three days (days count in Europe/Amsterdam): ~10 payments (some GBP), refunds, one dispute
python scripts/stripe_seed.py --report   # a few days after day 3: runs the itemized payout report, waits, downloads it
python scripts/stripe_seed.py --fetch frr_...   # download an earlier report run
```

No terminal needed: add the test key as repository secret `STRIPE_TEST_MODE` and use Actions > "stripe seed" > Run workflow (mode `dry-run`, then `seed` once a day for three days, then `report` a few days after day 3; the sandbox pays out the next business day); seed and report runs commit their json and csv to the branch. The Reporting API works in the sandbox (verified 2026-09-26).

Each run writes `stripe_seed_out/stripe_seed_<date>.json` with the order ids and Stripe ids; keep it next to the downloaded itemized payout reconciliation CSV, they become the fixture and its ground truth.

## Ledger inputs

Three layouts are accepted for `--ledger` (detected automatically):

- **Exact Online REST** `financialtransaction/TransactionLines` JSON (`.json`).
- **Exact Online CSV export** (Import/Export > Transactions): UTF-16, tab-separated, Dutch amounts, as the trial administration produces it. Needs at least the GL account code, `AmountDC`, `EntryDate` and `EntryNumber` columns; `OffsetGLCode`, `TransactionType`, `YourRef` and `LineNumber` are used when included. Without `YourRef`, set `reference_pattern` in the tenant config to pull the order reference out of the description.
- **Generic CSV** with columns `entry_id, date, account, offset_account, description, reference, debit, credit, currency`.

For the Exact layouts, lines sharing an entry form one booking; a clearing-account line takes its category from the offset lines of the same entry (via `offset_categories`, preferring the line that mirrors its amount). Opening balance = Exact type 10, a "Beginbalans"/"Beginsaldo" description, or simply all postings before the period start.

`config/exact_sample_tenant.json` maps the engine onto the chart of accounts of Exact's sample administration (bank 1021, receivables 1300, fees 4406, differences 9999); the three clearing accounts and the reserve account are the ones a tenant creates.

## Excel export and the Exact import file (roadmap 3.4)

`breaks.xlsx` (openpyxl) has four sheets: **Proof** (the clearing-account proof per PSP), **Breaks** (class, status, amount, explanation, proposed entry, comments, break id), **Entries** (the lines the import file holds) and **Review** (decision counts). On the run page the "with your decisions applied" downloads regenerate the workbook and the import files from the current `decisions.json`: dismissed breaks are left out everywhere; a re-classified break stays in the workbook under its new label but its proposed entry is not exported, because the engine proposed it for the old class; "confirmed only" narrows the import file to confirmed breaks.

## Journal entries file

`journal_entries.csv` follows Exact Online's Import/Export (CSV) > Journal entries (Import Service) layout: `EntryNumber;Journal;Year;Period;EntryDate;GLAccount;Description;Amount FC;Remarks`, semicolon-separated, `dd-mm-yyyy`, `Amount FC` signed (debit positive) with the decimal separator from the tenant config. In Exact's wizard (Import/Export > Financial > Memorial entries > Import) choose: no header lines per booking, new booking at a changing value in column 1, separator `;`, decimal `,`, the file has no header row by default (`csv_header_row`); map Document number, Diary: Code, Financial year and Period on the header step and the line fields on the next. Verified: 17 bookings imported into a trial administration with 0 errors. Sale-side corrections are posted to the suspense account, not to Debiteuren: Exact requires a customer relation on sub-ledger lines, which a correcting entry cannot supply; the finance user matches the suspense posting to the open item.

## Known limits (M0)

- The Mollie parser follows public documentation only; Stripe (sandbox itemized payout report), Adyen, camt.053 and Exact Online have been run against real files (see `tests/fixtures/`). Adyen `Refunded` and `MerchantPayout` rows are still verified against the docs example only.
- Synthetic results are 100% because the generator and the engine share the same accounting conventions. That is a regression test, not evidence of real-world accuracy.
- One ledger currency (EUR). Settlement in other currencies, partial captures, split payments, VAT on PSP fees and weekend payout batching are not handled yet.
- A posted reserve reclassification (Dr 1150 / Cr clearing) is not yet recognised in the next period's proof.
- The LLM layer is not wired; unexplained items are listed as such.
