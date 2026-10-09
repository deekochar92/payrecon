"""Hosted multi-tenant payrecon (roadmap 6.1): accounts, tenant isolation, encrypted storage, audit log.

Layout
- crypto.py   master key from PAYRECON_SECRET, one data key per tenant (wrapped), Fernet for every blob
- db.py       SQLAlchemy Core schema; Postgres in production, SQLite for development and tests
- auth.py     password hashing (scrypt), sessions
- app.py      the FastAPI app: sign-up, login, runs, review, downloads, settings, audit
- stripe.py   Stripe Reporting API connector (roadmap 6.2)

The engine, parsers and CLI stay standard-library only; this package is the only one that talks to a
database or to a PSP API.
"""
