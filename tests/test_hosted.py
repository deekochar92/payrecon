"""Roadmap 6.1: accounts, tenant isolation, encrypted storage, audit log, settings; 6.2: Stripe connector wiring."""
import json
import re

import pytest
from sqlalchemy import select

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.hosted.app import create_hosted_app  # noqa: E402
from payrecon.hosted.db import blobs, connectors  # noqa: E402

SECRET = "unit-test-secret-0123456789"


@pytest.fixture()
def app(tmp_path):
    return create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)


def client_for(app, company, email, password="correct horse battery"):
    c = TestClient(app, base_url="http://testserver")
    r = c.post("/signup", data={"company": company, "email": email, "password": password}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return c


def test_signup_login_logout(app):
    c = client_for(app, "Acme BV", "a@acme.test")
    assert "Acme BV" in c.get("/").text
    c.post("/logout", follow_redirects=False)
    assert "Create an account" in c.get("/").text
    assert "wrong" in c.post("/login", data={"email": "a@acme.test", "password": "nope nope nope"}).text
    r = c.post("/login", data={"email": "A@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Acme BV" in c.get("/").text
    assert "already exists" in c.post("/signup", data={"company": "x", "email": "a@acme.test", "password": "correct horse battery"}).text
    assert "10 characters" in c.post("/signup", data={"company": "x", "email": "b@acme.test", "password": "short"}).text


def test_synthetic_run_review_downloads_and_isolation(app):
    a = client_for(app, "Acme BV", "a@acme.test")
    b = client_for(app, "Beta BV", "b@beta.test")
    r = a.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False)
    run_id = r.headers["location"].rsplit("/", 1)[1]
    page = a.get(f"/runs/{run_id}").text
    assert "Clearing-account proof" in page and 'data-count="confirmed">0<' in page
    bid = re.search(r'name="break_id" value="([^"]+)"', page).group(1)
    r = a.post(f"/runs/{run_id}/decide", data={"break_id": bid, "action": "confirm", "comment": "checked"}, follow_redirects=False)
    assert r.status_code == 303
    page = a.get(f"/runs/{run_id}").text
    assert 'data-count="confirmed">1<' in page and "checked" in page
    assert "already the break" in a.post(f"/runs/{run_id}/decide", data={"break_id": bid, "action": "change", "new_class": bid.split(":")[1]}).text
    for name, head in (("breaks.xlsx", b"PK"), ("reviewed.xlsx", b"PK"), ("journal_entries.csv", "﻿1;90;".encode("utf-8")),
                       ("journal_entries_confirmed.csv", b""), ("report.html", b"<!doctype")):
        d = a.get(f"/runs/{run_id}/{name}")
        assert d.status_code == 200 and d.content.startswith(head), name
    assert a.get(f"/runs/{run_id}/breaks.json").json()["stats"]["unexplained"] == 0
    assert a.get(f"/runs/{run_id}/etc").status_code == 404
    # tenant isolation: Beta cannot see, decide on, or download Acme's run
    assert b.get(f"/runs/{run_id}").status_code == 404
    assert b.get(f"/runs/{run_id}/breaks.json").status_code == 404
    assert b.post(f"/runs/{run_id}/decide", data={"break_id": bid, "action": "dismiss"}).status_code == 404
    assert run_id not in b.get("/").text
    # logged out: redirected
    anon = TestClient(app)
    assert anon.get(f"/runs/{run_id}", follow_redirects=False).status_code == 303


def test_blobs_are_encrypted_at_rest(app):
    a = client_for(app, "Acme BV", "a@acme.test")
    run_id = a.post("/runs/synthetic", data={"seed": "5"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    with app.state.store.engine.begin() as c:
        rows = c.execute(select(blobs.c.name, blobs.c.ciphertext).where(blobs.c.run_id == run_id)).all()
    names = {r.name for r in rows}
    assert {"stripe_payout_reconciliation.csv", "bank_camt053.xml", "breaks.json", "proof.html"} <= names
    for r in rows:
        assert b"balance_transaction_id" not in r.ciphertext and b"<Document" not in r.ciphertext and b"breaks" not in r.ciphertext
        assert r.ciphertext.startswith(b"gAAAA")   # Fernet token
    assert b"balance_transaction_id" in app.state.store.get_blob(1, run_id, "stripe_payout_reconciliation.csv")


def test_upload_run_and_bad_file(app, tmp_path):
    a = client_for(app, "Acme BV", "a@acme.test")
    from payrecon.synth import generate
    generate(7, tmp_path)
    files = [("files", (n, (tmp_path / n).read_bytes())) for n in
             ("stripe_payout_reconciliation.csv", "mollie_settlements.json", "adyen_settlement_details.csv",
              "bank_camt053.xml", "exact_transactionlines.json")]
    r = a.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}, files=files, follow_redirects=False)
    assert r.status_code == 303
    run_id = r.headers["location"].rsplit("/", 1)[1]
    assert a.get(f"/runs/{run_id}/breaks.json").json()["stats"]["unexplained"] == 0
    bad = a.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}, files=[("files", ("x.txt", b"hello"))])
    assert bad.status_code == 200 and "Detected as" in bad.text and "unknown" in bad.text.lower()
    assert "at least one file" in a.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}).text
    assert "No Stripe connection" in a.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07", "stripe_fetch": "1"}).text


def test_settings_round_trip_and_used_by_runs(app):
    a = client_for(app, "Acme BV", "a@acme.test")
    form = {"clearing_stripe": "1501", "clearing_mollie": "1502", "clearing_adyen": "1503", "bank_account": "1000",
            "account_receivables": "1300", "account_psp_fees": "4406", "account_suspense": "1060",
            "alias_stripe": "stripe, STRIPE PAYMENTS", "alias_mollie": "mollie", "alias_adyen": "adyen",
            "reference_pattern": r"\b(ORD-\d+)\b", "memorial_journal": "95", "csv_decimal_separator": ",",
            "payout_arrival_window_days": "6", "missing_after_business_days": "4", "tolerance": "0.02"}
    r = a.post("/settings", data=form)
    assert "Saved." in r.text and 'value="1501"' in r.text and 'value="95"' in r.text
    cfg = app.state.store.config(1)
    assert cfg.clearing_accounts == {"stripe": "1501", "mollie": "1502", "adyen": "1503"}
    assert cfg.offset_categories == {"1300": "sale_or_refund", "4406": "fee", "4420": "chargeback", "1000": "payout", "8900": "fx"}
    assert cfg.accounts["psp_reserve"] == "1150"   # blank field keeps the default
    assert cfg.counterparty_aliases["stripe"] == ["STRIPE", "STRIPE PAYMENTS"] and str(cfg.tolerance) == "0.02"
    assert "needs its own" in a.post("/settings", data={**form, "clearing_mollie": "1501"}).text
    assert "not saved" in a.post("/settings", data={**form, "reference_pattern": "("}).text
    # a run snapshots the config: the synthetic month books on 1105, so with clearing 1501 nothing reconciles there
    run_id = a.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    meta = app.state.store.run_meta(1, run_id)
    assert meta["config_snapshot"]["clearing_accounts"]["stripe"] == "1501"
    csv = a.get(f"/runs/{run_id}/journal_entries.csv").text
    assert csv.startswith("﻿1;95;")


def test_stripe_connector_storage_and_validation(app, monkeypatch):
    a = client_for(app, "Acme BV", "a@acme.test")
    assert "not a Stripe" in a.post("/settings/stripe", data={"stripe_key": "hello"}).text
    import payrecon.hosted.stripe as st
    monkeypatch.setattr(st, "check_key", lambda key: {"mode": "test", "report_type": st.REPORT_TYPE, "data_available_end": 1})
    r = a.post("/settings/stripe", data={"stripe_key": "rk_test_abc123"})
    assert "Connected" in r.text and "rk_test_abc123" not in r.text
    with app.state.store.engine.begin() as c:
        row = c.execute(select(connectors)).first()
    assert b"rk_test_abc123" not in row.secret and app.state.store.connector(1, "stripe")[0] == "rk_test_abc123"
    assert "Pull the Stripe payout report" in a.get("/").text
    monkeypatch.setattr(st, "fetch_report", lambda key, start, end: open("tests/fixtures/stripe_test_mode_itemized.csv", "rb").read())
    r = a.post("/runs", data={"period": "2026-09", "as_of": "2026-10-09", "stripe_fetch": "1"}, follow_redirects=False)
    assert r.status_code == 303
    run_id = r.headers["location"].rsplit("/", 1)[1]
    meta = app.state.store.run_meta(1, run_id)
    assert [f["kind"] for f in meta["files"]] == ["stripe"] and meta["stats"]["settlement_lines_in_period"] == 37
    a.post("/settings/stripe", data={"remove": "1"})
    assert app.state.store.connector(1, "stripe") is None


def test_audit_log_and_csrf(app):
    a = client_for(app, "Acme BV", "a@acme.test")
    a.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False)
    page = a.get("/audit").text
    assert "signup" in page and "run_created" in page
    entries = app.state.store.audit_entries(1)
    assert [e["action"] for e in entries][:2] == ["run_created", "signup"] and entries[0]["who"] == "a@acme.test"
    r = a.post("/runs/synthetic", data={"seed": "3"}, headers={"origin": "https://evil.example"}, follow_redirects=False)
    assert r.status_code == 403
    # behind a proxy the Host header carries an internal port (Render: host:10000); the origin has none
    r = a.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False,
               headers={"origin": "https://app.example.com", "host": "app.example.com:10000"})
    assert r.status_code == 303
    r = a.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False,
               headers={"origin": "https://app.example.com", "host": "10.0.0.5:10000", "x-forwarded-host": "app.example.com"})
    assert r.status_code == 303


def test_wrong_secret_cannot_read_tenant_data(tmp_path):
    app1 = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    a = client_for(app1, "Acme BV", "a@acme.test")
    run_id = a.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    app2 = create_hosted_app(f"sqlite:///{tmp_path}/t.db", "a-different-secret-0123456789")
    with pytest.raises(RuntimeError, match="PAYRECON_SECRET"):
        app2.state.store.get_blob(1, run_id, "breaks.json")
    with pytest.raises(RuntimeError):
        create_hosted_app(f"sqlite:///{tmp_path}/t2.db", "")


def test_security_headers(app):
    a = client_for(app, "Acme BV", "a@acme.test")
    h = a.get("/").headers
    assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff" and h["cache-control"] == "no-store"
    assert "strict-transport-security" not in h
    h = a.get("/", headers={"x-forwarded-proto": "https"}).headers
    assert h["strict-transport-security"].startswith("max-age=")
