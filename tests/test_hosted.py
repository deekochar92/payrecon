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
    def pull(key, start, end):
        data = open("tests/fixtures/stripe_test_mode_itemized.csv", "rb").read()
        return data, {"interval_start": "2026-09-01", "interval_end": "2026-10-01", "available_to": "2026-10-08",
                      "capped": False, "rows": 37}
    monkeypatch.setattr(st, "fetch_report_info", pull)
    r = a.post("/runs", data={"period": "2026-09", "as_of": "2026-10-09", "stripe_fetch": "1"}, follow_redirects=False)
    assert r.status_code == 303
    run_id = r.headers["location"].rsplit("/", 1)[1]
    meta = app.state.store.run_meta(1, run_id)
    assert [f["kind"] for f in meta["files"]] == ["stripe"] and meta["stats"]["settlement_lines_in_period"] == 37
    assert meta["source_notes"] == ["Stripe's report for 2026-09 covered 1 Sep to 1 Oct 2026 and had 37 row(s)."]
    assert "had 37 row(s)" in a.get(f"/runs/{run_id}").text
    fetched = [e for e in app.state.store.audit_entries(1) if e["action"] == "stripe_report_fetched"]
    assert fetched and fetched[0]["details"]["rows"] == 37
    # a month asked for before Stripe's data has caught up: the run says what was covered, instead of a silent zero
    header = open("tests/fixtures/stripe_test_mode_itemized.csv", "rb").read().split(b"\n", 1)[0] + b"\n"
    monkeypatch.setattr(st, "fetch_report_info", lambda key, start, end: (header, {
        "interval_start": "2026-10-01", "interval_end": "2026-10-12", "available_to": "2026-10-12", "capped": True, "rows": 0}))
    r = a.post("/runs", data={"period": "2026-10", "as_of": "2026-10-15", "stripe_fetch": "1"}, follow_redirects=False)
    assert r.status_code == 303
    page = a.get(r.headers["location"]).text
    assert "covered 1 Oct to 12 Oct 2026 and had 0 row(s)" in page and "run the month again once Stripe" in page
    # the pure note builder
    assert st.coverage_note({"interval_start": "2026-10-01", "interval_end": "2026-10-12", "available_to": "2026-10-12",
                             "capped": True, "rows": 0}, "2026-10").startswith("Stripe's report for 2026-10 covered 1 Oct to 12 Oct 2026")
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


def test_render_hostname_redirects_to_the_custom_domain(app, monkeypatch):
    a = client_for(app, "Acme BV", "a@acme.test")
    assert a.get("/settings", headers={"host": "payrecon-ot7p.onrender.com"}).status_code == 200   # no domain yet
    monkeypatch.setenv("PAYRECON_PUBLIC_URL", "https://app.example.com/")
    assert a.get("/settings", headers={"host": "payrecon-ot7p.onrender.com"}).status_code == 200   # redirect is opt-in
    monkeypatch.setenv("PAYRECON_CANONICAL_REDIRECT", "1")
    r = a.get("/settings?x=1", headers={"host": "payrecon-ot7p.onrender.com"}, follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "https://app.example.com/settings?x=1"
    r = a.get("/runs", headers={"host": "10.0.0.5:10000", "x-forwarded-host": "payrecon-ot7p.onrender.com"}, follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "https://app.example.com/runs"
    assert a.get("/health", headers={"host": "payrecon-ot7p.onrender.com"}).status_code == 200
    assert a.get("/settings", headers={"host": "app.example.com"}).status_code == 200
    assert a.post("/runs/synthetic", data={"seed": "3"}, headers={"host": "payrecon-ot7p.onrender.com", "origin": "https://payrecon-ot7p.onrender.com"},
                  follow_redirects=False).status_code == 303
    monkeypatch.setenv("PAYRECON_DEMO_URL", "https://example.com")
    assert 'href="https://example.com">example.com</a>' in TestClient(app).get("/", headers={"host": "app.example.com"}).text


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


# ---- roadmap 6.6: schedule, drafts, alerts
from datetime import date, datetime, timezone  # noqa: E402
from decimal import Decimal  # noqa: E402

from payrecon.hosted import schedule as sch  # noqa: E402
from payrecon.models import LineType, SettlementLine  # noqa: E402

STRIPE_CSV = open("tests/fixtures/stripe_test_mode_itemized.csv", "rb").read()


def _line(i, kind, gross, fee, day=5, cur="EUR"):
    g, f = Decimal(gross), Decimal(fee)
    return SettlementLine(psp="stripe", line_id=f"txn_{i}", type=kind, gross=g, fee=f, net=g - f, currency=cur,
                          event_date=date(2026, 10, day), payout_id="po_1", merchant_reference=f"ORD-{i}")


def test_alert_rules_are_pure_and_keyed():
    prev = [_line(i, LineType.CHARGE, "100.00", "2.00") for i in range(5)]           # 2.0%
    cur = [_line(10 + i, LineType.CHARGE, "100.00", "2.60") for i in range(5)]       # 2.6%: +30%, +0.6pp
    cur += [_line(99, LineType.CHARGEBACK, "-50.00", "15.00"), _line(98, LineType.ADJUSTMENT, "-120.00", "0.00")]
    found = sch.alerts_from_lines(prev, cur, "2026-10")
    assert [a["kind"] for a in found] == ["fee_spike", "dispute", "balance_movement"]
    assert found[0]["key"] == "fee:2026-10" and "2.60%" in found[0]["message"] and "2.00%" in found[0]["message"]
    assert found[1]["key"] == "dispute:txn_99" and "ORD-99" in found[1]["message"]
    # a small drift is not a spike; no previous month means no fee comparison
    small = [_line(20 + i, LineType.CHARGE, "100.00", "2.10") for i in range(5)]
    assert sch.alerts_from_lines(prev, small, "2026-10") == []
    assert sch.alerts_from_lines([], cur, "2026-10")[0]["kind"] == "dispute"
    assert sch.previous_month(date(2026, 1, 15)) == (date(2025, 12, 1), date(2025, 12, 31))


def test_schedule_tick_creates_draft_and_alerts_once(app, monkeypatch):
    a = client_for(app, "Acme BV", "a@acme.test")
    store = app.state.store
    import payrecon.hosted.stripe as st
    monkeypatch.setattr(st, "check_key", lambda key: {"mode": "test", "report_type": st.REPORT_TYPE})
    assert "Connect Stripe first" in a.post("/settings/schedule", data={"monthly_enabled": "1", "monthly_day": "3"}).text
    a.post("/settings/stripe", data={"stripe_key": "rk_test_abc123"})
    r = a.post("/settings/schedule", data={"monthly_enabled": "1", "monthly_day": "3", "daily_enabled": "1"})
    assert "Saved." in r.text and store.schedule(1)["monthly_enabled"] and store.schedule(1)["daily_enabled"]

    calls = []

    def fetch(key, start, end):
        calls.append((start, end))
        return STRIPE_CSV
    # day 2: monthly not due yet, daily due
    done = sch.tick(store, datetime(2026, 10, 2, 9, tzinfo=timezone.utc), fetch)
    assert done["drafts"] == [] and done["checks"] == [(1, 1)] and done["errors"] == []   # the fixture has one dispute
    # day 3: monthly due; daily already ran on day 2 but day 3 is a new day
    done = sch.tick(store, datetime(2026, 10, 3, 9, tzinfo=timezone.utc), fetch)
    assert len(done["drafts"]) == 1 and done["checks"] == [(1, 0)]
    draft_id = done["drafts"][0]
    # same day again: nothing is repeated
    assert sch.tick(store, datetime(2026, 10, 3, 18, tzinfo=timezone.utc), fetch) == {"drafts": [], "checks": [], "errors": [], "emails": 0, "renewed": []}
    meta = store.run_meta(1, draft_id)
    assert meta["draft"] and meta["period"] == "2026-09" and meta["created"]
    page = a.get("/").text
    assert "Draft for 2026-09" in page and "New dispute" in page and "Stripe report for 2026-09 is in" in page
    assert draft_id not in page.split("<h2>Runs</h2>")[-1] if "<h2>Runs</h2>" in page else True
    # complete the draft with bank + ledger from a synthetic month (periods differ, so the result is just a run)
    from payrecon.synth import generate
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        generate(3, d)
        files = [("files", (n, (Path(d) / n).read_bytes())) for n in ("bank_camt053.xml", "exact_transactionlines.json")]
        r = a.post(f"/runs/{draft_id}/complete", data={"as_of": "2026-10-03"}, files=files, follow_redirects=False)
    assert r.status_code == 303
    new_id = r.headers["location"].rsplit("/", 1)[1]
    new = store.run_meta(1, new_id)
    assert new["completed_from"] == draft_id and sorted(f["kind"] for f in new["files"]) == ["camt053", "exact_json", "stripe"]
    assert store.run_meta(1, draft_id)["completed_by"] == new_id
    page = a.get("/").text
    assert "Draft for 2026-09" not in page and "Stripe report for 2026-09 is in" not in page   # draft gone, its alert seen
    # alerts can be marked seen; failing fetch is logged, not fatal
    aid = store.alerts(1)[0]["id"]
    a.post(f"/alerts/{aid}/seen", follow_redirects=False)
    assert store.alerts(1) == []
    def boom(key, start, end):
        raise RuntimeError("stripe down")
    done = sch.tick(store, datetime(2026, 10, 4, 9, tzinfo=timezone.utc), boom)
    assert done["errors"] == [(1, "stripe down")] and any(e["action"] == "schedule_failed" for e in store.audit_entries(1))
    # on-demand check button
    monkeypatch.setattr(st, "fetch_report", fetch)
    assert "Checked Stripe: 0 new" in a.post("/checks/run").text


def test_ledger_only_run_has_a_proof_and_inputs_download(app, tmp_path):
    """A month with only the ledger (what the first Exact read gives) still shows the proof per clearing account."""
    from payrecon.synth import generate
    a = client_for(app, "Acme BV", "a@acme.test")
    generate(3, tmp_path / "m")
    files = [("files", ("exact_transactionlines.json", (tmp_path / "m" / "exact_transactionlines.json").read_bytes()))]
    r = a.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}, files=files, follow_redirects=False)
    run_id = r.headers["location"].rsplit("/", 1)[1]
    meta = app.state.store.run_meta(1, run_id)
    assert meta["stats"]["ledger_postings_in_period"] > 0 and meta["stats"]["settlement_lines_in_period"] == 0
    doc = a.get(f"/runs/{run_id}/breaks.json").json()
    assert {p["psp"] for p in doc["proofs"]} == {"stripe", "mollie", "adyen"}
    page = a.get(f"/runs/{run_id}").text
    assert "ledger postings" in page and f"/runs/{run_id}/inputs/exact_transactionlines.json" in page
    assert "Ledger only." in page and "These are not errors in the ledger" in page
    d = a.get(f"/runs/{run_id}/inputs/exact_transactionlines.json")
    assert d.status_code == 200 and d.content[:1] == b"{"
    assert a.get(f"/runs/{run_id}/inputs/nope.json").status_code == 404
