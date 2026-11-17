"""Linear LEA-58 / roadmap 6.3: the Exact Online connector against recorded API shapes (no network)."""
import io
import json
import re
import time
import urllib.parse
from datetime import date

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.config import Config  # noqa: E402
from payrecon.hosted import exact as ex  # noqa: E402
from payrecon.hosted.app import create_hosted_app  # noqa: E402
from payrecon.models import Category  # noqa: E402
from payrecon.parsers import parse_exact_transactionlines  # noqa: E402

SECRET = "unit-test-secret-0123456789"


class FakeHTTP:
    """Answers urlopen by URL substring; records requests. `pages` splits a result list across __next links."""

    def __init__(self):
        self.routes, self.calls = [], []

    def on(self, needle, payload=None, status=200, pages=1):
        self.routes.append((needle, payload, status, pages))
        return self

    def __call__(self, req, timeout=0):
        url = req.full_url
        self.calls.append((req.get_method(), url, dict(req.header_items()), req.data))
        for needle, payload, status, pages in self.routes:
            if needle in url:
                if status != 200:
                    raise __import__("urllib.error").error.HTTPError(url, status, "x", {}, io.BytesIO(b'{"error":"no"}'))
                if pages > 1 and isinstance(payload, list):
                    page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("$skiptoken", ["0"])[0])
                    size = -(-len(payload) // pages)
                    chunk = payload[page * size:(page + 1) * size]
                    d = {"results": chunk}
                    if (page + 1) * size < len(payload):
                        d["__next"] = f"{url.split('?')[0]}?$skiptoken={page + 1}"
                    body = {"d": d}
                else:
                    body = {"d": {"results": payload}} if isinstance(payload, list) else payload
                return io.BytesIO(json.dumps(body).encode())
        raise AssertionError(f"unexpected URL {url}")


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("EXACT_CLIENT_ID", "cid-123")
    monkeypatch.setenv("EXACT_CLIENT_SECRET", "csecret-456")
    monkeypatch.setenv("EXACT_COUNTRY", "nl")


def test_auth_url_and_token_exchange(env, monkeypatch):
    url = ex.auth_url("https://app.example/connect/exact/callback", "st4te")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert url.startswith("https://start.exactonline.nl/api/oauth2/auth?") and q["client_id"] == ["cid-123"]
    assert q["redirect_uri"] == ["https://app.example/connect/exact/callback"] and q["state"] == ["st4te"]
    http = FakeHTTP().on("/api/oauth2/token", {"access_token": "at1", "refresh_token": "rt1", "expires_in": 600})
    monkeypatch.setattr(ex.urllib.request, "urlopen", http)
    tok = ex.exchange_code("the-code", "https://app.example/cb")
    assert tok["access_token"] == "at1" and tok["refresh_token"] == "rt1" and tok["expires_at"] > time.time() + 500
    form = urllib.parse.parse_qs(http.calls[0][3].decode())
    assert form["grant_type"] == ["authorization_code"] and form["code"] == ["the-code"] and form["client_secret"] == ["csecret-456"]


def test_client_paginates_refreshes_and_persists_tokens(env, monkeypatch):
    http = (FakeHTTP()
            .on("/api/oauth2/token", {"access_token": "at2", "refresh_token": "rt2", "expires_in": 600})
            .on("financial/GLAccounts", [{"Code": f"{1100 + i}", "Description": f"acc {i}", "TypeDescription": "Balance"} for i in range(5)], pages=3))
    monkeypatch.setattr(ex.urllib.request, "urlopen", http)
    saved = []
    client = ex.Exact({"access_token": "old", "refresh_token": "rt1", "expires_at": int(time.time()) - 1}, saved.append)
    accounts = client.gl_accounts(123)
    assert [a["code"] for a in accounts] == ["1100", "1101", "1102", "1103", "1104"]
    assert saved and saved[0]["refresh_token"] == "rt2", "a refreshed token is persisted immediately (single use)"
    gets = [c for c in http.calls if c[0] == "GET"]
    assert len(gets) == 3 and all(c[2]["Authorization"] == "Bearer at2" and c[2]["Accept"] == "application/json" for c in gets)
    assert urllib.parse.parse_qs(http.calls[0][3].decode())["grant_type"] == ["refresh_token"]


def test_reference_comes_back_from_the_notes_payrecon_wrote(tmp_path):
    """A booking made by payrecon (Dr clearing / Cr suspense, no YourRef, no reference pattern configured) is
    recognised by the reference in its Notes when Exact returns it (seen live 2026-10-11: without this the two
    booked sales came back as 'matches no PSP charge')."""
    import json as _json
    ms = lambda d: f"/Date({int(__import__('calendar').timegm(d.timetuple())) * 1000})/"  # noqa: E731
    rows = [
        {"ID": "x", "EntryID": "e9", "EntryNumber": 26900004, "LineNumber": 1, "Date": ms(date(2026, 9, 24)), "Type": 90,
         "GLAccountCode": "1105", "AmountDC": 164.59, "Currency": "EUR", "Description": "Stripe receipt order ORD-2026092401 (match to invoice)",
         "YourRef": None, "Notes": "payrecon 3:sale_unbooked:stripe:ORD-2026092401 ref:ORD-2026092401"},
        {"ID": "y", "EntryID": "e9", "EntryNumber": 26900004, "LineNumber": 2, "Date": ms(date(2026, 9, 24)), "Type": 90,
         "GLAccountCode": "1060", "AmountDC": -164.59, "Currency": "EUR", "Description": "Stripe receipt order ORD-2026092401 (match to invoice)",
         "YourRef": None, "Notes": "payrecon 3:sale_unbooked:stripe:ORD-2026092401 ref:ORD-2026092401"},
    ]
    p = tmp_path / "exact_2026-09.json"
    p.write_text(_json.dumps({"d": {"results": rows}}))
    posts = parse_exact_transactionlines(p, Config())          # default config: no reference pattern
    assert len(posts) == 1 and posts[0].reference == "ORD-2026092401" and str(posts[0].amount) == "164.59"
    for r in rows:                                                      # bookings made before the ref: suffix existed
        r["Notes"] = "payrecon 3:sale_unbooked:stripe:ORD-2026092401"
    p.write_text(_json.dumps({"d": {"results": rows}}))
    assert parse_exact_transactionlines(p, Config())[0].reference == "ORD-2026092401"


def test_ledger_json_goes_through_the_real_parser(env, monkeypatch):
    ms = lambda d: f"/Date({int(__import__('calendar').timegm(d.timetuple())) * 1000})/"  # noqa: E731
    e1, e2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    clearing_hits = [
        {"ID": "a", "EntryID": e1, "EntryNumber": 26000010, "LineNumber": 1, "Date": ms(date(2026, 8, 3)), "Type": 70,
         "GLAccountCode": "1105", "AmountDC": 100.0, "Currency": "EUR", "Description": "Verkoop ORD-1001", "YourRef": "ORD-1001"},
        {"ID": "c", "EntryID": e2, "EntryNumber": 26000011, "LineNumber": 1, "Date": ms(date(2026, 8, 15)), "Type": 20,
         "GLAccountCode": "1105", "AmountDC": -95.0, "Currency": "EUR", "Description": "Uitbetaling Stripe", "YourRef": None},
    ]
    whole_entries = clearing_hits + [
        {"ID": "b", "EntryID": e1, "EntryNumber": 26000010, "LineNumber": 2, "Date": ms(date(2026, 8, 3)), "Type": 70,
         "GLAccountCode": "1300", "AmountDC": -100.0, "Currency": "EUR", "Description": "Verkoop ORD-1001", "YourRef": "ORD-1001"},
        {"ID": "d", "EntryID": e2, "EntryNumber": 26000011, "LineNumber": 2, "Date": ms(date(2026, 8, 15)), "Type": 20,
         "GLAccountCode": "1100", "AmountDC": 95.0, "Currency": "EUR", "Description": "Uitbetaling Stripe", "YourRef": None},
    ]

    def route(req, timeout=0):
        url = req.full_url
        http.calls.append(url)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        flt = q.get("$filter", [""])[0]
        if "bulk/Financial/TransactionLines" in url:
            assert "GLAccountCode" not in flt, "Exact refuses filters on GLAccountCode (2026-10-11)"
            if "EntryID eq guid" in flt:
                body = whole_entries
            elif "GLAccount eq guid" in flt:
                body = clearing_hits
            else:
                body = whole_entries + [{"ID": "z", "EntryID": "9", "EntryNumber": 1, "LineNumber": 1, "Date": ms(date(2026, 8, 9)), "Type": 20,
                                         "GLAccountCode": "4100", "AmountDC": 1.0, "Currency": "EUR", "Description": "rent", "YourRef": None}]
            assert "$top" in q and q["$top"] == ["1000"]
        elif "financial/ReportingBalance" in url:
            assert ("GLAccount eq guid'g-1105'" in flt or "GLAccountCode eq '1105'" in flt) and "ReportingYear lt 2026" in flt and "ReportingPeriod lt 8" in flt
            body = [{"Amount": 250.0, "ReportingYear": 2026, "ReportingPeriod": 3}, {"Amount": -50.0, "ReportingYear": 2025, "ReportingPeriod": 12}]
        else:
            raise AssertionError(url)
        return io.BytesIO(json.dumps({"d": {"results": body}}).encode())
    http = type("H", (), {"calls": []})()
    monkeypatch.setattr(ex.urllib.request, "urlopen", route)
    client = ex.Exact({"access_token": "at", "refresh_token": "rt", "expires_at": int(time.time()) + 600}, lambda t: None)
    blob = ex.ledger_json(client, 123, ["1105"], date(2026, 8, 1), date(2026, 8, 31), {"1105": "g-1105"})
    doc = json.loads(blob)
    assert len(doc["d"]["results"]) == 5 and doc["d"]["results"][-1]["Type"] == 10
    # the first query filters on the clearing account's guid and the period; the second fetches the whole entries
    first = urllib.parse.unquote_plus(urllib.parse.parse_qs(urllib.parse.urlsplit(http.calls[0]).query)["$filter"][0])
    assert "GLAccount eq guid'g-1105'" in first and "Date ge datetime'2026-08-01T00:00:00'" in first
    assert f"EntryID eq guid'{e1}'" in urllib.parse.unquote_plus(http.calls[1])
    # without the chart of accounts: the period's lines are fetched and filtered here, same result
    http.calls.clear()
    blob2 = ex.ledger_json(client, 123, ["1105"], date(2026, 8, 1), date(2026, 8, 31))
    assert json.loads(blob2)["d"]["results"][:-1] == doc["d"]["results"][:-1]
    assert "GLAccount" not in urllib.parse.unquote_plus(http.calls[0]).split("$filter=")[1].split("&")[0]
    # through the real parser: categories come from the offset lines, opening from ReportingBalance
    import tempfile, pathlib
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d) / "exact_2026-08.json"
        p.write_bytes(blob)
        from payrecon.detect import detect
        assert detect(p).kind == "exact_json"
        posts = parse_exact_transactionlines(p, Config())
    by = {x.posting_id: x for x in posts}
    assert by["26000010-1"].category == Category.SALE and by["26000010-1"].reference == "ORD-1001"
    assert by["26000011-1"].category == Category.PAYOUT
    opening = [x for x in posts if x.category == Category.OPENING]
    assert len(opening) == 1 and str(opening[0].amount) == "200.00" and opening[0].date == date(2026, 7, 31)


def _signup(app):
    c = TestClient(app)
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    return c


def test_connect_routes_and_run_with_exact_ledger(tmp_path, env, monkeypatch):
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    store = app.state.store
    c = _signup(app)
    assert "Connect Exact Online" in c.get("/settings").text
    r = c.get("/connect/exact", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://start.exactonline.nl/api/oauth2/auth?")
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
    assert c.cookies.get("exact_state", "").startswith(state)
    # wrong state is refused
    assert "state mismatch" in c.get(f"/connect/exact/callback?code=x&state=wrong").text
    # happy path with the token exchange and discovery mocked
    monkeypatch.setattr(ex, "exchange_code", lambda code, redirect: {"access_token": "at", "refresh_token": "rt", "expires_at": int(time.time()) + 600})
    monkeypatch.setattr(ex.Exact, "me", lambda self: {"CurrentDivision": 777, "FullName": "Fin Person"})
    monkeypatch.setattr(ex.Exact, "divisions", lambda self, cur: [{"code": 777, "name": "Acme BV", "currency": "EUR"}, {"code": 778, "name": "Acme Holding", "currency": "EUR"}])
    r = c.get(f"/connect/exact/callback?code=abc&state={state}", follow_redirects=False)
    assert r.status_code == 303
    conn = store.connector(1, "exact")
    assert json.loads(conn[0])["refresh_token"] == "rt" and conn[1]["division"] == 777 and conn[1]["user"] == "Fin Person"
    page = c.get("/settings").text
    assert "Connected as <b>Fin Person</b>" in page and "Acme Holding" in page
    # switch administration and load the chart of accounts
    monkeypatch.setattr(ex.Exact, "gl_accounts", lambda self, div: [{"code": "1105", "description": "Tussenrekening Stripe", "type": "Balance"}])
    page = c.post("/settings/exact", data={"division": "778"}).text
    assert "Saved." in page and 'list="gl"' in page and "Tussenrekening Stripe" in page
    assert store.connector(1, "exact")[1]["division"] == 778
    assert "Unknown administration" in c.post("/settings/exact", data={"division": "999"}).text
    # a run that reads the ledger from Exact: ledger_json is replaced by the synthetic month's Exact JSON
    from payrecon.synth import generate
    generate(3, tmp_path / "m")
    monkeypatch.setattr(ex, "ledger_json", lambda client, div, accounts, start, end, gl_ids=None: (tmp_path / "m" / "exact_transactionlines.json").read_bytes())
    files = [("files", (n, (tmp_path / "m" / n).read_bytes())) for n in
             ("stripe_payout_reconciliation.csv", "mollie_settlements.json", "adyen_settlement_details.csv", "bank_camt053.xml")]
    assert "Read the ledger from Exact Online" in c.get("/").text
    r = c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07", "exact_fetch": "1"}, files=files, follow_redirects=False)
    assert r.status_code == 303
    meta = store.run_meta(1, r.headers["location"].rsplit("/", 1)[1])
    assert sorted(f["kind"] for f in meta["files"]) == ["adyen", "camt053", "exact_json", "mollie", "stripe"]
    assert meta["stats"]["unexplained"] == 0 and any(f["name"] == "exact_2026-08.json" for f in meta["files"])
    assert any(e["action"] == "exact_ledger_fetched" for e in store.audit_entries(1))
    # disconnect
    c.post("/settings/exact", data={"remove": "1"})
    assert store.connector(1, "exact") is None


def test_connect_without_server_config_explains(tmp_path, monkeypatch):
    for k in ("EXACT_CLIENT_ID", "EXACT_CLIENT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET)
    c = _signup(app)
    assert "registration pending" in c.get("/settings").text
    assert "not configured on this server" in c.get("/connect/exact").text


def _expired_urlopen(req, timeout=0):
    body = (b'{"error":"invalid_request","error_description":"The refresh token expired at 11\\/14\\/2026 9:04:35 PM '
            b'and it is now 11\\/17\\/2026 8:15:45 PM."}')
    raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))


def test_expired_refresh_token_says_reconnect_and_keepalive_prevents_it(tmp_path, env, monkeypatch):
    """2026-11-17: the trial connection lapsed after 30 days without a run (Exact's own words are in the fake). The
    run now says to reconnect, Settings shows it, a reconnect keeps the administration and the chart, and the
    scheduler renews a token pair older than a week so an idle connection no longer lapses."""
    from datetime import datetime, timezone
    from payrecon.hosted import schedule as sch
    from payrecon.hosted.mail import Mailer
    sent = []
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", SECRET, mailer=Mailer(transport=sent.append))
    store = app.state.store
    c = _signup(app)
    old = {"access_token": "at", "refresh_token": "rt-old", "expires_at": int(time.time()) - 40 * 86400}
    settings = {"division": 778, "divisions": [{"code": 777, "name": "Acme BV"}, {"code": 778, "name": "Acme Holding"}],
                "user": "Fin Person", "connected": "2026-10-11", "gl_accounts": [{"code": "1105", "description": "Stripe", "id": "g"}]}
    store.set_connector(1, 1, "exact", json.dumps(old), settings)
    # a run that reads the ledger: Exact refuses the refresh, the user is told what to do
    monkeypatch.setattr(ex.urllib.request, "urlopen", _expired_urlopen)
    page = c.post("/runs", data={"period": "2026-10", "as_of": "2026-11-17", "exact_fetch": "1"}).text
    assert "Exact Online connection has expired" in page and "Reconnect under Settings" in page and "invalid_request" not in page
    assert store.connector(1, "exact")[1]["expired"] and any(e["action"] == "exact_connection_expired" for e in store.audit_entries(1))
    assert [a["kind"] for a in store.alerts(1)] == ["connection_expired"]
    page = c.get("/settings").text
    assert "The connection to Exact Online expired on" in page and 'href="/connect/exact">Reconnect</a>' in page
    # the scheduler does not hammer an expired connection, and does not raise the alert twice
    done = sch.tick(store, datetime(2026, 11, 18, 9, tzinfo=timezone.utc))
    assert done["renewed"] == [] and done["errors"] == [] and len(store.alerts(1)) == 1
    # reconnect: same administration and chart, the expired mark is gone
    r = c.get("/connect/exact", follow_redirects=False)
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["location"]).query)["state"][0]
    monkeypatch.setattr(ex, "exchange_code", lambda code, redirect: {"access_token": "at2", "refresh_token": "rt2",
                                                                     "expires_at": int(time.time()) + 600, "issued_at": int(time.time())})
    monkeypatch.setattr(ex.Exact, "me", lambda self: {"CurrentDivision": 777, "FullName": "Fin Person"})
    monkeypatch.setattr(ex.Exact, "divisions", lambda self, cur: settings["divisions"])
    assert c.get(f"/connect/exact/callback?code=abc&state={state}", follow_redirects=False).status_code == 303
    tokens, now_settings = store.connector(1, "exact")
    assert json.loads(tokens)["refresh_token"] == "rt2" and now_settings["division"] == 778
    assert now_settings["gl_accounts"] == settings["gl_accounts"] and "expired" not in now_settings
    # keep-alive: fresh tokens are left alone, a pair older than a week is renewed and saved
    calls = []

    def renew(req, timeout=0):
        calls.append(urllib.parse.parse_qs(req.data.decode()))
        return io.BytesIO(json.dumps({"access_token": "at3", "refresh_token": "rt3", "expires_in": 600}).encode())
    monkeypatch.setattr(ex.urllib.request, "urlopen", renew)
    assert sch.tick(store, datetime.now(timezone.utc))["renewed"] == [] and calls == []
    week_later = datetime.fromtimestamp(time.time() + 8 * 86400, timezone.utc)
    assert sch.tick(store, week_later)["renewed"] == [1]
    assert calls[0]["grant_type"] == ["refresh_token"] and calls[0]["refresh_token"] == ["rt2"]
    assert json.loads(store.connector(1, "exact")[0])["refresh_token"] == "rt3"
    assert any(e["action"] == "exact_connection_renewed" for e in store.audit_entries(1))
    # a connection that lapses while nobody is looking: one alert, one email, from the scheduler
    monkeypatch.setattr(ex.urllib.request, "urlopen", _expired_urlopen)
    sent.clear()
    for a in store.alerts(1):
        c.post(f"/alerts/{a['id']}/seen", follow_redirects=False)
    much_later = datetime.fromtimestamp(time.time() + 40 * 86400, timezone.utc)
    done = sch.tick(store, much_later)
    assert done["emails"] == 1 and "has expired" in sent[0].get_content() and store.connector(1, "exact")[1]["expired"]
    assert sch.tick(store, much_later)["emails"] == 0


def test_other_token_errors_are_not_called_expired(env, monkeypatch):
    def down(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 503, "x", {}, io.BytesIO(b"maintenance"))
    monkeypatch.setattr(ex.urllib.request, "urlopen", down)
    with pytest.raises(ex.ExactError) as e:
        ex.refresh({"refresh_token": "rt"})
    assert not isinstance(e.value, ex.ExactExpired) and "HTTP 503" in str(e.value)
    assert ex.issued_at({"expires_at": 1000}) == 430 and ex.issued_at({"expires_at": 1000, "issued_at": 5}) == 5
