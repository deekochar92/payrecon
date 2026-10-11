# payrecon technical roadmap

This is the source of truth for **technical** work. Claude Code owns it: tick items here, keep it in order, and update CLAUDE.md's "Current step" when an item closes.
Business, legal and sales work lives in the owner's Claude project "Future Product" (Payrecon Build Checklist). The two lists only meet at the **gates** marked ⛔; don't start the next phase until the owner confirms the business side of the gate.

## Phase 1: Format validation with real sample files
Gate ⛔: every parser has read at least one real file without code changes, or the fix is committed with that file as a test fixture.

- [x] 1.1 Code in GitHub (5 commits pushed)
- [x] 1.2 GitHub Actions green: tests plus the 20-month synthetic eval on every push
- [x] 1.3 Real public samples received from the owner: ABN AMRO camt.053 zip, Adyen full sample report, Exact Online Transactions CSV export plus its Diagram, GL accounts export, Memorial entries import Diagram
- [x] 1.4 Stripe test mode (closed 2026-10-09):
  - [x] write `scripts/stripe_seed.py`, which creates test payments (EUR and GBP), refunds and a dispute through the Stripe API with the owner's test key (stdlib only; refuses live keys; idempotent per day; sets the test payout schedule to daily; run once a day for three days)
  - [x] the owner runs it and downloads the itemized payout reconciliation report. Closed 2026-10-09: `tests/fixtures/stripe_test_mode_itemized.csv` (37 rows, 3 payouts: 25 Sep, 28 Sep, 29 Sep) holds every seeded object and `tests/test_stripe_real.py` checks it strictly against the three ground-truth files. Learned from the full report: payouts leave the next business day in the sandbox; the chargeback (dispute withdrawal, with a 20.00 dispute fee) landed in the 25 Sep payout while the disputed charge itself was paid out on 29 Sep, so a chargeback can precede its own sale in payout order. Status: all three days seeded (2026-09-24/25/26: 30 payments, 6 in GBP, 1 dispute, 5 refunds of which 2 partial and 1 in GBP), ground truth in `stripe_seed_out/`; the run label follows Europe/Amsterdam since a late-evening re-run collided with UTC 'today'. The Reporting API accepts `payout_reconciliation.itemized.7` in the sandbox (first run 2026-09-26 succeeded); `report` mode now waits and downloads the CSV into `stripe_seed_out/`. First download 2026-09-26: 24 rows in one payout (days 1 and 2 complete, dispute included), every row matches the ground truth and the parser needed no change; the sandbox paid out within a day, so day 3 should be in a report run from about 2026-09-28. Learned: the account is a Stripe *sandbox*; its payout schedule mirrors the live-mode setting (set to daily automatic in live mode on 2026-09-24), and `POST /v1/account` is live-key only, so the script cannot change it. Remaining: `report` again around 2026-09-28 (browser: "stripe seed" workflow, mode report); `tests/test_stripe_real.py` checks the downloaded CSV against all ground-truth files as soon as it exists (skips until then), then copy the CSV to `tests/fixtures/stripe_test_mode_itemized.csv` with the `stripe_seed_*.json` ground-truth files
- [ ] 1.5 Validate the parsers:
  - [x] run each real file through its parser and fix what breaks (Adyen: no change needed; camt.053: Sts filter, unique line ids, AddtlNtryInf/Strd fallbacks; Exact: new CSV parser, offset chosen by mirrored amount in multi-line entries; Stripe: sandbox report 2026-10-09, no change needed). Mollie waits for a real settlement export (settlements do not exist in Mollie test mode).
  - [x] add `parse_exact_csv`, a sample tenant config (`config/exact_sample_tenant.json`) and the Memorial-entry import layout for `journal_entries.csv`
  - [x] add fixtures and tests (`tests/fixtures/abnamro_camt053_sample.xml`, `adyen_official_sample.csv` full batch, `exact_transactions_export.csv`, `exact_glaccounts_export.csv`, `stripe_test_mode_itemized.csv` with `stripe_seed_out/*.json` as ground truth)
  - Done when: pytest is green and the eval still shows 100% found with 0 false positives (holds; only Mollie remains, see above)

## Phase 3: M1 demo slice
(Phase 2, contacts, is business-only and runs in parallel.)
Owner decision 2026-09-24: Phase 3 opened while 1.4 (Stripe report) and the Mollie real file stay open; those two close when the files arrive.
Gate ⛔: someone other than the owner gets a correct report from their own files in 30 minutes, without help. Confirmed by the owner on 2026-09-24 on the hosted demo (see 3.5).

- [x] 3.1 Private-by-design local run, plus an anonymiser (strip names and emails, hash order IDs). The anonymised output must still reconcile to the cent. (`payrecon anonymise` writes a canonical `dataset.json` with salted-HMAC references; `run --folder` accepts it; tests prove identical proofs and breaks and no source identifiers in the bundle.)
- [x] 3.2 Upload page with format auto-detection for all sample and synthetic files (`payrecon serve`, FastAPI + Jinja2 as the optional `[web]` extra; `detect.py` recognises every fixture and synthetic file by content; failed detections are explained on the page)
- [x] 3.3 Review screen: breaks grouped by class; confirm, change or dismiss; comments (on the run page; decisions in `decisions.json` per run keyed by stable break id; amounts untouched)
- [x] 3.4 Excel export of breaks, and a journal-entry file that imports into an Exact trial company
  - [x] Excel export (`breaks.xlsx`: Proof, Breaks, Entries, Review) and decision-aware import files (`journal_entries_reviewed.csv`, `journal_entries_confirmed.csv`) on the run page
  - [x] owner imports `journal_entries.csv` into the Exact trial administration (Import/Export > Financial > Memorial entries > Import) and reports what the wizard rejects; tick when an entry books. First attempt 2026-09-24: wizard path is No (no header lines) > To a changing value > column 1; header fields auto-map; `;` and decimal `,` are accepted once set in the wizard. Findings fixed: (a) the header row is imported as data unless skipped (`csv_header_row` config, default on); (b) postings to Debiteuren 1300 need a customer relation, so sale-side corrections now go to the suspense account (entries.py); (c) unknown GL accounts fail with "Required: General ledger account": the trial needs 1105/1106/1107/1150 created. Second attempt 2026-09-24: 17 bookings imported, 0 errors (headerless file, GL accounts 1105/1106/1107/1150 created in the trial). Import definition can be saved in Exact for one-click reuse.
- [x] 3.5 Hosted demo on synthetic data, EU hosting (the owner owns the account)
  - [x] stateless demo app (`serve --demo`, `payrecon/web/demo.py`): no upload, nothing stored, decisions in the browser; Vercel deploy files (root `main.py` for the FastAPI preset, `vercel.json` region fra1, `requirements.txt`). Owner decision 2026-09-24: Vercel, stateless; EU-owned hosting revisited for real data in 6.1.
  - [x] owner connects the repo in Vercel and deploys (project payrecon-ddc8, live 2026-09-24 after three fixes: no `runtime` key in `vercel.json`, no rewrites under the FastAPI preset, web libraries as base dependencies because Vercel installs from `pyproject.toml`)
  - [x] worked example on the demo (`/demo/example`, owner request 2026-09-24): one PSP, six lines, two payouts, two planted mistakes, every record shown, hand arithmetic next to the engine's proof; figures pinned by `tests/test_example.py`
  - [x] gate test passed 2026-09-24 (owner's report): an outside person ran the hosted demo, decided on a break and downloaded the Exact file without help. Note: this exercised the screens on synthetic data; the "own files" half of the gate repeats with the first pilot's exports in 5.1.
- [ ] 3.6 Ledger-convention options: per-order vs daily totals, net-of-fee booking, VAT on fees. Add a test for each convention the owner reports from customer calls.

## Phase 4 (technical part)
- [ ] 4.5 Security one-pager: hosting, encryption, access, deletion, sub-processors (draft for the owner)
  - [x] draft written 2026-09-24: `docs/security.md` (describes M1 as it is; bracketed company details and retention periods for the owner to fill; keep it updated when 6.1/6.3/6.5 land)
  - [ ] owner fills the brackets and approves the wording

## Phase 5: Real data (technical part)
Gate ⛔: 3 paid pilots (a business decision; the owner confirms).

- [ ] 5.1 First real month, run locally or anonymised. Target ≥95% of breaks correctly classified and ≤5% of the difference unexplained.
- [ ] 5.2 Second and third real months, from different PSP/ERP combinations

## Phase 6: Close the loop for pilots (M2–M3)
Gate ⛔: a pilot closes a month with the product at least one day faster than before.
Owner decision 2026-10-09: build the product end to end ahead of the Phase 5/6 gates ("we only have a demo yet"); Mollie, pilots and the security one-pager parked until the owner has the details. Hosting delegated to Claude: Render (Frankfurt) with managed Postgres, deployed from GitHub via `render.yaml`; encrypted blobs in Postgres, no separate file storage; the container is host-agnostic.

- [ ] 6.1 Hosted multi-tenant version: accounts, tenant isolation, encrypted storage, audit log
  - [x] `payrecon/hosted/`: sign-up/login (scrypt, server-side sessions), one tenant per company, runs and blobs scoped by tenant, per-tenant Fernet data key wrapped by `PAYRECON_SECRET`, audit table, settings screen for the chart of accounts, `Dockerfile` + `render.yaml`; tests in `tests/test_hosted.py` (isolation, encryption at rest, wrong-secret refusal, CSRF origin check)
  - [x] owner created the Render blueprint: live at https://payrecon-ot7p.onrender.com (2026-10-09; first deploy raced the database, fixed by waiting at startup). Owner to confirm `PAYRECON_SECRET` is backed up.
  - [x] user management (Linear LEA-73/74, 2026-10-11): owner and member roles, invitations by email link (7 days, single use), password reset by link (2 hours, single use, signs out other sessions), remove a member, last-owner rule; email through any SMTP relay via `PAYRECON_SMTP_URL` / `PAYRECON_MAIL_FROM` / `PAYRECON_PUBLIC_URL`, with an on-screen fallback for the invitation link when the server has no email. Owner: create the provider account and set the three variables on Render.
- [ ] 6.2 API connectors: Stripe Reporting API, Mollie Settlements API, Adyen report download
  - [x] Stripe: restricted key stored encrypted per tenant (Settings), report pulled for the period at run time (`payrecon/hosted/stripe.py`)
  - [x] Adyen (Linear LEA-60, built 2026-10-11): report download user stored encrypted per tenant (Settings), settlement details report per batch pulled by walking batch numbers from a first batch until Adyen's 404, merged into one CSV for the parser; run form checkbox and the scheduled month. Against the published sample; the first download from a test account verifies it (owner: request the test account)
  - [ ] Mollie (needs the live settlement export first, see 1.5)
- [ ] 6.3 Exact Online connection: read, then approved write-back (the owner registers the app in Exact's App Center)
  - [x] read side built (Linear LEA-58, 2026-10-09): OAuth2 code flow, encrypted per-tenant tokens rotated on refresh, division picker, chart of accounts loaded into the settings page, period ledger via `bulk/Financial/TransactionLines` (clearing-account hits, then whole entries) plus opening balance from `financial/ReportingBalance`, emitted in the OData shape the parser reads; run and draft forms read the ledger from Exact. Tests against recorded shapes in `tests/test_exact_connector.py`.
  - [ ] owner registers the app (redirect URI `https://payrecon-ot7p.onrender.com/connect/exact/callback`), sets `EXACT_CLIENT_ID` / `EXACT_CLIENT_SECRET` on Render; first real connection against the trial administration verifies the endpoints and the opening balance
  - [x] write-back built (Linear LEA-69, 2026-10-11): "Book in Exact Online" on the run page posts every confirmed, not yet booked proposed entry as one `generaljournalentry/GeneralJournalEntries` in the memorial journal (lines by GL account guid, debit positive / credit negative, break id in Notes); each posting is recorded in `bookings` with Exact's EntryID/EntryNumber before the next one, shown on the break as "booked #n", never posted twice; a booked break's decision is frozen; dismissed and re-classified breaks are never booked; owner-only. Verified against recorded shapes (`tests/test_exact_writeback.py`); the first real posting into the trial administration is the acceptance test, same as the read side.
- [x] 6.1b Deletion from the UI (Linear LEA-55, 2026-10-11): a run (files, outputs, decisions, alerts; refused when it has booked entries) and the whole workspace (every row, users, sessions, connections, and the data key itself, so earlier backups are unreadable for that tenant; one final audit entry). Owner-only, typed confirmation.
- [x] 6.4 Rule learning from decisions, replayed on past months before going live (Linear LEA-71, 2026-10-11): `payrecon/rules.py` (pure): a break's signature is class + PSP + its explanation with numbers, amounts, dates and references blanked; a rule is proposed when every decision on that shape agrees (≥2, unanimous), shown with its examples and a replay over past runs (covered / agrees / disagrees); only an owner activates it; active rules pre-decide open breaks of existing and new runs with a "by rule" marker; a person's decision overrides and un-marks; rule-made decisions never feed new proposals. `/rules` page, `rules` table, tests in `tests/test_rules.py`.
- [ ] 6.5 LLM layer for unexplained items and the month-end summary, through an EU endpoint. The LLM never produces booked numbers.
- [ ] 6.6 Daily runs and alerts: missing payout, fee spike, reserve change
  - [x] schedule per tenant (Settings): monthly draft run from the Stripe report on day N, completed by uploading bank + ledger; daily Stripe check raising keyed alerts (fee-rate jump ≥20% and ≥0.2pp, new disputes, reserves/adjustments) shown on the workspace page; "Check Stripe now" button; scheduler thread in the web process, idempotent per tenant and day (`payrecon/hosted/schedule.py`)
  - [x] email delivery (LEA-67, 2026-10-11): new alerts and the draft-ready notice go to every member as one digest per scheduler pass, once the server has email
  - [ ] missing-payout alert needs bank data: comes with a bank connector or the completed run

## Phase 7: Scale (technical part)
- [ ] 7.1 Operations (Linear LEA-76)
  - [x] `/health` (database, scheduler last pass, mail/Exact configured, commit), Render health check on it; backup `dump` / `restore` / `verify` CLI in `payrecon/hosted/ops.py` (encrypted tenant data stays encrypted in the file); unexpected errors to the host log and the tenant audit log; scheduler status on the audit page (2026-10-11)
  - [ ] owner: confirm Render's daily Postgres backups on the plan, keep `PAYRECON_SECRET` in two places, run `python -m payrecon.hosted.ops verify` once from the Render shell, point an uptime monitor at `/health`
- [x] 7.1b Sign-in hardening (Linear LEA-75, 2026-10-11): TOTP second factor per user (RFC 6238, stdlib; setup key + otpauth link, one-time recovery codes, replay protection), owner can require it for the workspace, sign-in rate limit (5 failures per email and client address in 15 minutes, in memory per instance), session list with "sign out everywhere else"; `/account/2fa`, tables `totp` and `policies`, tests in `tests/test_twofa.py`
- [x] 7.1c Onboarding checklist (Linear LEA-82, 2026-10-11): six steps on the workspace page (chart of accounts, PSP connection, ledger via Exact or export, synthetic month, first real month, invite) with what is done and what is next, computed from the workspace's state; gone after the first real month with saved accounts, or when an owner hides it. The "outsider in 30 minutes on own files" measurement repeats with the first pilot (LEA-79).
- [ ] 7.2 Pricing page and self-serve sign-up with a trial on the customer's own files
- [ ] 7.5 More connectors, in the order customers ask: Twinfield, Business Central, NetSuite, AFAS, PayPal, Checkout.com
