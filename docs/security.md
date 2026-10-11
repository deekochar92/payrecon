# payrecon: security and data handling

*Draft for the owner (roadmap 4.5). Describes the product as it is today (M1). Items marked "later" name the roadmap step that changes them. Fill the bracketed company details before sending to a prospect.*

## In one paragraph

payrecon reconciles PSP payouts (Stripe, Mollie, Adyen) against the bank statement and the ledger. Today it runs on the customer's own computer, on files the customer already has. No file is uploaded anywhere. The hosted page at [demo URL] is a demonstration on generated data with no upload and no storage. When a month has to leave the customer's machine, it leaves as an anonymised bundle in which every name is gone and every reference is a keyed hash. The anonymised bundle reconciles to the same cent as the original.

## Where the data is

| Mode | What runs | Where the files are | What is stored |
| --- | --- | --- | --- |
| Local run (`payrecon serve` or the command line) | The engine, on the customer's machine | The customer's disk only | A run folder (`payrecon_runs/<id>/`) with the inputs, the report, the proposed entries and the review decisions, next to where the command was run |
| Anonymised bundle (`payrecon anonymise`) | The anonymiser, on the customer's machine | The bundle goes wherever the customer sends it | The salt file stays with the customer; the bundle holds no names, addresses, emails or raw references |
| Hosted demo | A stateless web function | Vercel, region Frankfurt (fra1) | Nothing. There is no upload and no database; review decisions stay in the visitor's browser |
| Hosted workspace (`app.[domain]`) | The same engine inside a multi-tenant web app | Render, Frankfurt: one container and one Postgres database | Uploaded exports, outputs, review decisions, the audit log and connector credentials, all encrypted per tenant (below) |

The engine, the parsers and the command line import only the Python standard library and no network module. A test in the repository fails if a network import is ever added.

## What the anonymiser removes

Every order id, PSP transaction id, payout id, bank reference and ledger reference is replaced by an HMAC-SHA256 token under a salt the customer generates and keeps. The same reference always gets the same token, so the bundle still reconciles. Bank remittance text and ledger descriptions are reduced to the tokens they contain. Non-PSP counterparties are hashed; PSP counterparties become `STRIPE`, `MOLLIE`, `ADYEN`. Names, addresses and emails never enter the data model, so they are not in the bundle. Amounts, currencies, dates and account codes are unchanged, because they are what reconciliation is made of.

Without the salt, a token cannot be turned back into a reference. The salt must never travel with the bundle.

## Encryption

- In transit: the hosted demo is served over HTTPS (TLS terminated by Vercel). Nothing else travels over a network.
- At rest: in the local run, files sit on the customer's disk under the customer's own disk encryption and access controls. The hosted demo writes nothing at rest.
- Hosted workspace: every file, output and credential is stored as an authenticated ciphertext (AES-128-CBC with HMAC-SHA256, per-record IV) under a data key that exists only for that tenant. Tenant keys are wrapped by a master secret that lives in the hosting environment, not in the database; a database copy on its own is unreadable. The engine decrypts a run's inputs into a temporary folder for one call and deletes it. Every query is scoped by tenant id; a test proves one tenant cannot read, decide on or download another's run.

## Access

- Product: the hosted workspace has accounts (email + password, scrypt-hashed, server-side sessions, 30-day expiry, same-site cookies with an origin check on every change). One workspace per company with owner and member roles: owners change settings, connections, members and rules and can book and close; members run, review and download. Invitations and password resets go by single-use, expiring email links. Two-factor authentication (TOTP with recovery codes) is available to every user and can be required for the whole workspace by an owner; five failed sign-ins per email and client address block sign-in for 15 minutes; users see their sessions and can end all others. Every sign-in, decision, booking, download, settings change, invitation and deletion is in the workspace's audit log, by user.
- Source code and build: the GitHub repository is owned by [company]; write access is limited to [names]. Tests and a 20-month synthetic evaluation run on every push.
- Test credentials: the Stripe test-mode key used to generate sample data is stored as a GitHub Actions secret, is never printed, and the script refuses live keys. It touches a Stripe sandbox only.
- Hosted demo: the Vercel project is owned by [company]. It serves synthetic data only; it has no admin surface and no data to protect.
- Response headers on the demo: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`.

## Deletion

- Local run: delete the run folder. There is no other copy.
- Anonymised bundle shared with [company] for a pilot review: deleted at the end of the review or within [30] days, whichever is first, on request sooner. Confirmed in writing.
- Hosted demo: nothing to delete; each request is discarded when the response is sent.
- Hosted workspace: self-service. An owner deletes a run (its files, outputs, decisions and alerts) from the run page, or the whole workspace from Settings after typing the company name and password: every record is removed and the tenant's data key is destroyed, which also makes every earlier backup of that tenant's data unreadable. One final audit entry records the deletion. Runs with entries booked into the ledger are kept as the record of those postings until the workspace is deleted.
- Later (6.1): per-tenant deletion of all stored months and audit entries, confirmed by the system.

## Sub-processors

| Party | Purpose | Data involved | Region |
| --- | --- | --- | --- |
| Vercel Inc. | Hosts the demonstration page | Synthetic data only; visitor IP in standard access logs | EU (Frankfurt) function region; Vercel's own logging per its DPA |
| Render Services Inc. | Hosts the workspace (container and Postgres) | Encrypted tenant data, access logs | Frankfurt region; Render's DPA |
| [email provider, EU: e.g. Postmark or Scaleway TEM] | Sends sign-in, invitation and alert emails | Email addresses of workspace users, alert sentences (no file content) | [region]; [provider's DPA] |
| GitHub (Microsoft) | Source code, tests, the Stripe seeding workflow | Code, synthetic fixtures, Stripe sandbox ids | Per GitHub's DPA |
| Stripe | Sandbox for generating test data | No customer data | n/a |

Optional, when enabled by [company]: the month-end summary and the hypotheses for unexplained items are written by a language model (Anthropic, Claude; [EU data residency setting]; [DPA]). It receives the figures and break explanations of one run, not the uploaded files or the ledger; it never produces a number that gets booked, and every amount in its text is checked against the engine's output before display. Listed here before first use; switched off until the key is set.

## What the product never does

- Book anything. Proposed entries are a file the finance user imports, or later (6.3) a write-back the user approves entry by entry.
- Invent a number. Every amount is arithmetic on the input files; the automated evaluation requires 100% of planted differences found with zero false positives.
- Commit or store real customer data in the repository. Fixtures are official samples or anonymised.

## Contacts

Security questions and deletion requests: [security@company]. Incident notification to affected customers within [72] hours of confirmation.
