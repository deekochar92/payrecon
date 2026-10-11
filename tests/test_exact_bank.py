"""Linear LEA-61 (bank lines from Exact's bank journal) and LEA-66 (fully automatic month)."""
import io
import json
import re
import tempfile
import time
import urllib.parse
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.detect import detect  # noqa: E402
from payrecon.hosted import exact as ex  # noqa: E402
from payrecon.hosted import schedule as sch  # noqa: E402
from payrecon.hosted.app import create_hosted_app  # noqa: E402
from payrecon.parsers import parse_camt053  # noqa: E402

SECRET = "unit-test-secret-0123456789"
ms = lambda d: f"/Date({int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()) * 1000})/"  # noqa: E731
ROWS = [  # three bank entries: a Stripe payout split over two offset lines, a customer payment, a debit (rent)
    {"ID": "l1", "EntryID": "e1", "EntryNumber": 26000201, "Date": ms(date(2026, 8, 5)), "AmountDC": -1200.50, "Description": "STRIPE PAYMENTS EUROPE LTD po_1", "AccountName": "Stripe Payments Europe Ltd", "OurRef": "", "GLAccountCode": "1105"},
    {"ID": "l2", "EntryID": "e1", "EntryNumber": 26000201, "Date": ms(date(2026, 8, 5)), "AmountDC": -0.50, "Description": "STRIPE PAYMENTS EUROPE LTD po_1", "AccountName": "Stripe Payments Europe Ltd", "OurRef": "", "GLAccountCode": "4705"},
    {"ID": "l3", "EntryID": "e2", "EntryNumber": 26000202, "Date": ms(date(2026, 8, 7)), "AmountDC": -80.00, "Description": "Factuur 2026-118", "AccountName": "Jansen & Co", "OurRef": "F118", "GLAccountCode": "1300"},
    {"ID": "l4", "EntryID": "e3", "EntryNumber": 26000203, "Date": ms(date(2026, 8, 1)), "AmountDC": 2500.00, "Description": "Huur augustus", "AccountName": "", "OurRef": "", "GLAccountCode": "4100"},
]


def test_bank_camt_goes_through_the_real_parser():
    blob = ex.bank_camt(ROWS, date(2026, 8, 1), date(2026, 8, 31), 777)
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "bank_exact_2026-08.xml"
        p.write_bytes(blob)
        assert detect(p).kind == "camt053"
        lines = parse_camt053(p)
    by = {l.line_id: l for l in lines}
    assert [l.booking_date for l in lines] == [date(2026, 8, 1), date(2026, 8, 5), date(2026, 8, 7)]
    assert str(by["26000201"].amount) == "1201.00" and by["26000201"].counterparty == "Stripe Payments Europe Ltd"
    assert "po_1" in by["26000201"].remittance
    assert str(by["26000202"].amount) == "80.00" and by["26000202"].bank_reference == "F118"
    assert str(by["26000203"].amount) == "-2500.00" and by["26000203"].counterparty == "Huur augustus"
    from payrecon.config import Config
    assert Config().psp_for_counterparty(by["26000201"].counterparty) == "stripe"


def test_bank_camt_keeps_the_transactions_of_one_statement_apart():
    """Shape seen on the trial administration (2026-10-11): one Exact bank entry is a whole statement, its lines are
    different transactions. A Stripe credit inside it must come out as its own bank line, not vanish into the total."""
    stmt = [
        {"ID": "a", "EntryID": "s1", "EntryNumber": 26300008, "LineNumber": 1, "Date": ms(date(2026, 7, 31)), "AmountDC": 1500.00,
         "Description": "Marketing kosten juli", "AccountName": "Chain Connection Marketing", "OurRef": "26600019"},
        {"ID": "b", "EntryID": "s1", "EntryNumber": 26300008, "LineNumber": 2, "Date": ms(date(2026, 7, 31)), "AmountDC": 4200.00,
         "Description": "Btw-aangifte: 2026-Q-02", "AccountName": "", "OurRef": ""},
        {"ID": "c", "EntryID": "s1", "EntryNumber": 26300008, "LineNumber": 3, "Date": ms(date(2026, 7, 30)), "AmountDC": -1869.48,
         "Description": "STRIPE PAYMENTS EUROPE po_1UJN0A", "AccountName": "Stripe Payments Europe Ltd", "OurRef": "", "GLAccountCode": "1105"},
        {"ID": "d", "EntryID": "s1", "EntryNumber": 26300008, "LineNumber": 4, "Date": ms(date(2026, 7, 31)), "AmountDC": 300.00,
         "Description": "Factuur Juli", "AccountName": "Chain Connection Marketing", "OurRef": "26600020"},
    ]
    blob = ex.bank_camt(stmt, date(2026, 7, 1), date(2026, 7, 31), 777)
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "bank_exact_2026-07.xml"
        p.write_bytes(blob)
        lines = parse_camt053(p)
    by = {l.counterparty: l for l in lines}
    assert len(lines) == 3 and len({l.line_id for l in lines}) == 3      # three transactions, distinct ids
    assert str(by["Stripe Payments Europe Ltd"].amount) == "1869.48" and by["Stripe Payments Europe Ltd"].booking_date == date(2026, 7, 30)
    assert str(by["Chain Connection Marketing"].amount) == "-1800.00"     # same payee, same day: one transfer, two invoices
    assert str(by["Btw-aangifte: 2026-Q-02"].amount) == "-4200.00"
    assert all(l.line_id.startswith("26300008-") for l in lines)


def connected(tmp_path, monkeypatch, mailer=None):
    monkeypatch.setenv("EXACT_CLIENT_ID", "cid")
    monkeypatch.setenv("EXACT_CLIENT_SECRET", "cs")
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET, mailer=mailer)
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    app.state.store.set_connector(1, 1, "exact", json.dumps({"access_token": "at", "refresh_token": "rt", "expires_at": int(time.time()) + 600}),
                                  {"division": 777, "divisions": [], "user": "Fin", "connected": "2026-10-11", "gl_accounts": []})
    return app, c


def test_run_with_bank_from_exact(tmp_path, monkeypatch):
    app, c = connected(tmp_path, monkeypatch)
    store = app.state.store
    from payrecon.synth import generate
    generate(3, tmp_path / "m")
    real_bank = parse_camt053(tmp_path / "m" / "bank_camt053.xml")
    # Exact's bank journal answers with the synthetic month's bank lines in BankEntryLines shape
    rows = [{"ID": f"l{i}", "EntryID": f"e{i}", "EntryNumber": 26000000 + i, "Date": ms(b.booking_date), "AmountDC": float(-b.amount),
             "Description": b.remittance, "AccountName": b.counterparty, "OurRef": b.bank_reference, "GLAccountCode": "1105"} for i, b in enumerate(real_bank)]
    calls = []

    def urlopen(req, timeout=0):
        calls.append(req.full_url)
        assert "financialtransaction/BankEntryLines" in req.full_url
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        assert "Date ge datetime'2026-08-01T00:00:00'" in q["$filter"][0] and q["$top"] == ["1000"]
        return io.BytesIO(json.dumps({"d": {"results": rows}}).encode())
    monkeypatch.setattr(ex.urllib.request, "urlopen", urlopen)
    files = [("files", (n, (tmp_path / "m" / n).read_bytes())) for n in
             ("stripe_payout_reconciliation.csv", "mollie_settlements.json", "adyen_settlement_details.csv", "exact_transactionlines.json")]
    assert "bank journal" in c.get("/").text
    r = c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07", "exact_bank_fetch": "1"}, files=files, follow_redirects=False)
    assert r.status_code == 303 and calls
    meta = store.run_meta(1, r.headers["location"].rsplit("/", 1)[1])
    assert sorted(f["kind"] for f in meta["files"]) == ["adyen", "camt053", "exact_json", "mollie", "stripe"]
    assert any(f["name"] == "bank_exact_2026-08.xml" for f in meta["files"])
    # the same month with the uploaded camt.053 gives the same stats: the bank data survives the round trip
    files2 = files + [("files", ("bank_camt053.xml", (tmp_path / "m" / "bank_camt053.xml").read_bytes()))]
    r2 = c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}, files=files2, follow_redirects=False)
    assert store.run_meta(1, r2.headers["location"].rsplit("/", 1)[1])["stats"] == meta["stats"]
    # no entries: explained
    monkeypatch.setattr(ex.urllib.request, "urlopen", lambda req, timeout=0: io.BytesIO(b'{"d":{"results":[]}}'))
    text = c.post("/runs", data={"period": "2026-07", "as_of": "2026-08-07", "exact_bank_fetch": "1"}, files=files).text
    assert "no bank entries in Exact Online for 2026-07" in text and "no bank entries at all" in text
    # ... and says where the administration's bank data ends
    def urlopen_latest(req, timeout=0):
        if "top=1" in req.full_url and "orderby" in req.full_url:
            return io.BytesIO(b'{"d":{"results":[{"Date":"/Date(1748736000000)/"}]}}')   # 2025-06-01
        return io.BytesIO(b'{"d":{"results":[]}}')
    monkeypatch.setattr(ex.urllib.request, "urlopen", urlopen_latest)
    assert "newest bank entry in this administration is dated 1 Jun 2025" in c.post(
        "/runs", data={"period": "2026-07", "as_of": "2026-08-07", "exact_bank_fetch": "1"}, files=files).text


def test_exact_sources_keeps_the_ledger_when_the_bank_journal_is_empty(tmp_path, monkeypatch):
    """The app's own source function: a bank journal without entries for the month does not cost the ledger."""
    app, c = connected(tmp_path, monkeypatch)
    store = app.state.store
    monkeypatch.setattr(ex, "ledger_json", lambda client, div, accounts, start, end, gl_ids=None: b'{"d":{"results":[]}}')
    monkeypatch.setattr(ex, "bank_entry_lines", lambda client, div, start, end: [])
    monkeypatch.setattr(ex, "latest_bank_entry_date", lambda client, div: None)
    files = store.exact_sources(1, "2026-08")
    assert [n for n, _ in files] == ["exact_2026-08.json"]
    assert any(e["action"] == "exact_bank_skipped" and "no bank entries" in json.dumps(e["details"]) for e in store.audit_entries(1))


def test_automatic_month_from_schedule(tmp_path, monkeypatch):
    from payrecon.hosted.mail import Mailer
    sent = []
    app, c = connected(tmp_path, monkeypatch, mailer=Mailer(transport=sent.append))
    store = app.state.store
    import payrecon.hosted.stripe as st
    monkeypatch.setattr(st, "check_key", lambda key: {"mode": "test", "report_type": st.REPORT_TYPE})
    c.post("/settings/stripe", data={"stripe_key": "rk_test_abc123"})
    c.post("/settings/schedule", data={"monthly_enabled": "1", "monthly_day": "3"})
    from payrecon.synth import generate
    generate(3, tmp_path / "m")
    m = tmp_path / "m"
    store.exact_sources = lambda tid, period: [(f"exact_{period}.json", (m / "exact_transactionlines.json").read_bytes()),
                                              (f"bank_exact_{period}.xml", (m / "bank_camt053.xml").read_bytes())]
    stripe_csv = (m / "stripe_payout_reconciliation.csv").read_bytes()
    done = sch.tick(store, datetime(2026, 9, 3, 9, tzinfo=timezone.utc), lambda k, s, e: stripe_csv)
    assert len(done["drafts"]) == 1 and done["emails"] == 1
    meta = store.run_meta(1, done["drafts"][0])
    assert meta.get("automatic") and not meta.get("draft") and meta["period"] == "2026-08"
    assert sorted(f["kind"] for f in meta["files"]) == ["camt053", "exact_json", "stripe"]
    alerts = store.alerts(1)
    kinds = {a["kind"] for a in alerts}
    assert "month_ready" in kinds and "draft_ready" not in kinds
    assert "2026-08 is reconciled:" in sent[0].get_content()
    page = c.get("/").text
    assert "Draft for" not in page and "is reconciled" in page
    # a run with a missing payout raises a keyed alert, once
    breaks = json.loads(store.get_blob(1, meta["id"], "breaks.json"))["breaks"]
    missing = [b for b in breaks if b["class"] == "missing_payout"]
    assert len([a for a in alerts if a["kind"] == "missing_payout"]) == len(missing)
    assert sch.missing_payout_alerts(store, 1, meta["id"]) == 0
    # ledger readable but no bank entries in Exact for the month: still a complete month, said so, no payout alerts
    store.exact_sources = lambda tid, period: [(f"exact_{period}.json", (m / "exact_transactionlines.json").read_bytes())]
    c.post("/settings/schedule", data={"monthly_enabled": "1", "monthly_day": "3"})
    n_missing = len([a for a in store.alerts(1) if a["kind"] == "missing_payout"])
    done = sch.tick(store, datetime(2026, 11, 3, 9, tzinfo=timezone.utc), lambda k, s, e: stripe_csv)
    meta_nb = store.run_meta(1, done["drafts"][0])
    assert meta_nb.get("automatic") and not meta_nb.get("draft") and meta_nb["period"] == "2026-10"
    ready = [a for a in store.alerts(1) if a["kind"] == "month_ready" and a["key"] == "month:2026-10"]
    assert ready and "payouts are unchecked" in ready[0]["message"]
    assert len([a for a in store.alerts(1) if a["kind"] == "missing_payout"]) == n_missing
    # when Exact fails, the month falls back to a draft and the failure is logged
    store2 = store
    store2.exact_sources = lambda tid, period: (_ for _ in ()).throw(ex.ExactError("token expired"))
    done = sch.tick(store2, datetime(2026, 10, 3, 9, tzinfo=timezone.utc), lambda k, s, e: stripe_csv)
    meta2 = store.run_meta(1, done["drafts"][0])
    assert meta2.get("draft") and meta2["period"] == "2026-09"
    assert any(e["action"] == "exact_auto_failed" and not e["ok"] for e in store.audit_entries(1))
