"""Linear LEA-69: confirmed proposed entries posted to Exact Online as general journal entries (recorded shapes, no network)."""
import io
import json
import re
import time
import urllib.error
from decimal import Decimal

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.hosted import exact as ex  # noqa: E402
from payrecon.hosted.app import create_hosted_app  # noqa: E402
from payrecon.models import JournalLine, ProposedEntry  # noqa: E402
from datetime import date  # noqa: E402

SECRET = "unit-test-secret-0123456789"
from payrecon.config import Config  # noqa: E402

# every account the default chart can propose an entry to, with a guid each (what financial/GLAccounts returns)
_CODES = sorted({Config().bank_account, *Config().clearing_accounts.values(), *Config().accounts.values(), "1300"})
GL = [{"code": c, "description": c, "id": f"00000000-0000-0000-0000-00000000{c}", "type": "Balance"} for c in _CODES]


def test_journal_entry_body():
    e = ProposedEntry(date(2026, 8, 31), "ORD-1005", "Sale not booked", [
        JournalLine("1105", Decimal("60.00"), Decimal("0.00"), "Stripe clearing"),
        JournalLine("1150", Decimal("0.00"), Decimal("60.00"), "Suspense")])
    body = ex.journal_entry_body(e, "90", "7:sale_unbooked:stripe:ORD-1005", {a["code"]: a["id"] for a in GL}, date(2026, 8, 31))
    assert body["JournalCode"] == "90" and body["FinancialYear"] == 2026 and body["FinancialPeriod"] == 8
    l1, l2 = body["GeneralJournalEntryLines"]
    assert l1["GLAccount"].endswith("1105") and l1["AmountFC"] == 60.0 and l2["AmountFC"] == -60.0
    assert l1["Date"] == "2026-08-31T00:00:00" and l1["Notes"] == "payrecon 7:sale_unbooked:stripe:ORD-1005 ref:ORD-1005"
    assert "Status" not in body
    assert ex.journal_entry_body(e, "90", "7:x", {a["code"]: a["id"] for a in GL}, date(2026, 8, 31), processed=True)["Status"] == 50
    with pytest.raises(ex.ExactError, match="1150"):
        ex.journal_entry_body(e, "90", "x", {"1105": "g"}, date(2026, 8, 31))


def connected_app(tmp_path, monkeypatch, gl=GL):
    monkeypatch.setenv("EXACT_CLIENT_ID", "cid")
    monkeypatch.setenv("EXACT_CLIENT_SECRET", "cs")
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    tokens = {"access_token": "at", "refresh_token": "rt", "expires_at": int(time.time()) + 600}
    app.state.store.set_connector(1, 1, "exact", json.dumps(tokens), {"division": 777, "divisions": [{"code": 777, "name": "Acme"}],
                                                                       "user": "Fin", "connected": "2026-10-11", "gl_accounts": gl})
    return app, c


def test_book_confirmed_entries_once(tmp_path, monkeypatch):
    app, c = connected_app(tmp_path, monkeypatch)
    store = app.state.store
    posts = []

    def urlopen(req, timeout=0):
        assert req.get_method() == "POST" and "777/generaljournalentry/GeneralJournalEntries" in req.full_url
        assert req.get_header("Content-type") == "application/json" and req.get_header("Authorization") == "Bearer at"
        body = json.loads(req.data)
        posts.append(body)
        return io.BytesIO(json.dumps({"d": {"EntryID": f"e-{len(posts)}", "EntryNumber": 26000100 + len(posts)}}).encode())
    monkeypatch.setattr(ex.urllib.request, "urlopen", urlopen)

    run_id = c.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    page = c.get(f"/runs/{run_id}").text
    assert "Book in Exact Online" in page and "0 confirmed entries not yet booked" in page and "Book 0" not in page
    breaks = json.loads(store.get_blob(1, run_id, "breaks.json"))["breaks"]
    with_entry = [b for b in breaks if b["entry"]]
    without = next(b for b in breaks if not b["entry"])
    for b in with_entry[:2] + [without]:
        c.post(f"/runs/{run_id}/decide", data={"break_id": b["id"], "action": "confirm"})
    c.post(f"/runs/{run_id}/decide", data={"break_id": with_entry[2]["id"], "action": "dismiss"})
    page = c.get(f"/runs/{run_id}").text
    assert "2 confirmed entries not yet booked" in page and "Book 2 confirmed entries" in page
    r = c.post(f"/runs/{run_id}/book")
    assert "Booked 2 entries in Exact Online (journal 90, administration 777)" in r.text and "not reported" in r.text
    assert all("Status" not in body for body in posts)
    assert len(posts) == 2
    for body, b in zip(posts, with_entry[:2]):
        assert body["JournalCode"] == "90" and all(l["Notes"].startswith(f"payrecon {b['id']}") for l in body["GeneralJournalEntryLines"])
        assert abs(sum(l["AmountFC"] for l in body["GeneralJournalEntryLines"])) < 1e-9, "balanced"
        want = [(l["account"], float(Decimal(l["debit"]) - Decimal(l["credit"]))) for l in b["entry"]["lines"]]
        got = [(l["GLAccount"][-4:], l["AmountFC"]) for l in body["GeneralJournalEntryLines"]]
        assert got == want
    booked = store.bookings(1, run_id)
    assert set(booked) == {b["id"] for b in with_entry[:2]} and booked[with_entry[0]["id"]]["entry_number"] == 26000101
    page = c.get(f"/runs/{run_id}").text
    assert "booked #26000101" in page and "booked #26000102" in page and "0 confirmed entries not yet booked" in page and "2 booked" in page
    # never twice: a second click books nothing; a booked break's decision is frozen (comments still allowed)
    assert "Booked 0 entries" in c.post(f"/runs/{run_id}/book").text and len(posts) == 2
    assert "booked in the ledger" in c.post(f"/runs/{run_id}/decide", data={"break_id": with_entry[0]["id"], "action": "reopen"}).text
    assert store.decisions(run_id)[with_entry[0]["id"]]["status"] == "confirmed"
    c.post(f"/runs/{run_id}/decide", data={"break_id": with_entry[0]["id"], "action": "comment", "comment": "booked ok"})
    assert "booked ok" in c.get(f"/runs/{run_id}").text
    actions = [e for e in store.audit_entries(1) if e["action"] == "booked"]
    assert len(actions) == 2 and actions[0]["details"]["entry_number"] in (26000101, 26000102)
    # a member cannot book
    r = c.post("/settings/invite", data={"email": "m@acme.test"})          # no email on this server: link on screen
    link = re.search(r"/invite/[A-Za-z0-9_-]+", r.text).group(0)
    m = TestClient(app, base_url="http://testserver")
    m.post(link, data={"password": "correct horse battery"})
    assert m.post(f"/runs/{run_id}/book").status_code == 403


def test_booking_stops_at_the_first_refusal_and_records_what_was_booked(tmp_path, monkeypatch):
    app, c = connected_app(tmp_path, monkeypatch)
    store = app.state.store
    n = {"posts": 0}

    def urlopen(req, timeout=0):
        n["posts"] += 1
        if n["posts"] == 2:
            raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(
                json.dumps({"error": {"code": "", "message": {"lang": "", "value": "Period 8 is closed"}}}).encode()))
        return io.BytesIO(json.dumps({"d": {"EntryID": "e-1", "EntryNumber": 1}}).encode())
    monkeypatch.setattr(ex.urllib.request, "urlopen", urlopen)
    run_id = c.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    with_entry = [b for b in json.loads(store.get_blob(1, run_id, "breaks.json"))["breaks"] if b["entry"]][:3]
    for b in with_entry:
        c.post(f"/runs/{run_id}/decide", data={"break_id": b["id"], "action": "confirm"})
    r = c.post(f"/runs/{run_id}/book")
    assert "Period 8 is closed" in r.text and "1 entry was booked before it" in r.text
    assert list(store.bookings(1, run_id)) == [with_entry[0]["id"]]
    assert any(e["action"] == "booking_failed" and not e["ok"] for e in store.audit_entries(1))
    # a missing GL account is explained before anything is posted
    settings = store.connector(1, "exact")[1]
    settings["gl_accounts"] = [a for a in GL if a["code"] != with_entry[1]["entry"]["lines"][0]["account"]]
    store.set_connector(1, 1, "exact", store.connector(1, "exact")[0], settings)
    n["posts"] = 10
    r = c.post(f"/runs/{run_id}/book")
    assert "do not exist in this administration" in r.text and n["posts"] == 10


def test_without_exact_the_run_page_points_to_settings(tmp_path):
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    run_id = c.post("/runs/synthetic", data={"seed": "1"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    page = c.get(f"/runs/{run_id}").text
    assert "Connect Exact Online under" in page and "Book in Exact Online" not in page
    assert "not connected" in c.post(f"/runs/{run_id}/book").text


def test_bookings_are_posted_as_open_entries(tmp_path, monkeypatch):
    """Exact ignored Status 50 on POST in the trial (2026-10-15: five entries asked for as processed landed as "To
    process"), so the switch is gone: entries are posted without a status and the notice reports what Exact said."""
    app, c = connected_app(tmp_path, monkeypatch)
    posts = []

    def urlopen(req, timeout=0):
        if req.get_method() == "POST":
            posts.append(json.loads(req.data))
            return io.BytesIO(json.dumps({"d": {"EntryID": "e-1", "EntryNumber": 26000101, "Status": 20}}).encode())
        return io.BytesIO(b'{"d":{"results":[]}}')
    monkeypatch.setattr(ex.urllib.request, "urlopen", urlopen)
    assert "process_on_book" not in c.get("/settings").text and "land in Exact as open bookings" in c.get("/settings").text
    run_id = c.post("/runs/synthetic", data={"seed": "3"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    b = next(b for b in json.loads(app.state.store.get_blob(1, run_id, "breaks.json"))["breaks"] if b["entry"])
    c.post(f"/runs/{run_id}/decide", data={"break_id": b["id"], "action": "confirm"})
    r = c.post(f"/runs/{run_id}/book")
    assert posts and "Status" not in posts[0] and "Exact reports them as open" in r.text
    # a workspace that still carries the old flag from before books the same way
    tokens, settings = app.state.store.connector(1, "exact")
    app.state.store.set_connector(1, 1, "exact", tokens, {**settings, "process_on_book": True})
    posts.clear()
    b2 = [x for x in json.loads(app.state.store.get_blob(1, run_id, "breaks.json"))["breaks"] if x["entry"]][1]
    c.post(f"/runs/{run_id}/decide", data={"break_id": b2["id"], "action": "confirm"})
    c.post(f"/runs/{run_id}/book")
    assert posts and "Status" not in posts[0]