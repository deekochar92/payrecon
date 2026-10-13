"""Mollie Settlements API connector (LEA-59), offline against the documentation fixture."""
import json
from datetime import date
from pathlib import Path

import pytest

from payrecon.hosted import mollie as mo
from payrecon.parsers import parse_mollie
from tests.test_hosted import app, client_for  # noqa: F401 - the app fixture

DOC = json.loads(Path("tests/fixtures/mollie_docs_settlement.json").read_text())
SETTLED = DOC["settlements"][0]                      # stl_jDk30akdN, settled 2024-04-06


def make_api(settlements, page=250):
    """A fake Mollie: paginated settlement list (newest first) and per-settlement sub-lists."""
    calls = []

    def call(key, path, params=None):
        calls.append((key, path, params))
        if path.startswith("http"):
            path = path[len(mo.API):]
        limit = int((params or {}).get("limit") or page)
        base, _, q = path.partition("?")
        offset = int(dict(x.split("=") for x in q.split("&") if x).get("from", 0)) if q else 0
        if base == "/settlements":
            items = settlements
            kind = "settlements"
        else:
            _, _, sid, kind = base.split("/")
            s = next(x for x in settlements if x["id"] == sid)
            items = s.get("_embedded", {}).get(kind, [])
        chunk = items[offset:offset + limit]
        nxt = {"href": f"{mo.API}{base}?from={offset + limit}&limit={limit}"} if offset + limit < len(items) else None
        return {"count": len(items), "_embedded": {kind: chunk}, "_links": {"next": nxt}}
    call.calls = calls
    return call


def api_settlement(s, settled_at, sid=None, ref=None):
    """A settlement as the API lists it: links instead of embedded lists; sub-lists served separately."""
    d = {k: v for k, v in s.items() if k != "_embedded"}
    d["_links"] = {"self": {"href": "x"}, "payments": {"href": "y"}}
    d["settledAt"], d["id"], d["reference"] = settled_at, sid or s["id"], ref or s["reference"]
    d["_embedded"] = s["_embedded"]
    return d


def test_fetch_period_rebuilds_the_parsers_layout_and_matches_the_fixture(monkeypatch, tmp_path):
    older = api_settlement(SETTLED, "2024-03-30T10:00:00+00:00", "stl_older", "1234567.2403.13")
    pending = {"id": "stl_open", "status": "open", "settledAt": None, "amount": {"currency": "EUR", "value": "1.00"}, "_embedded": {}}
    api = make_api([pending, api_settlement(SETTLED, SETTLED["settledAt"]), older], page=2)
    monkeypatch.setattr(mo, "_call", api)
    data = mo.fetch_period("live_abc", date(2024, 4, 1), date(2024, 4, 30), "2024-04")
    doc = json.loads(data)
    assert [s["id"] for s in doc["settlements"]] == ["stl_jDk30akdN"]
    assert "_links" not in doc["settlements"][0] and all("_links" not in p for p in doc["settlements"][0]["_embedded"]["payments"])
    # pagination of the sub-lists (page size 2) rebuilt the full embedded lists
    assert doc["settlements"][0]["_embedded"]["payments"] == SETTLED["_embedded"]["payments"]
    p = tmp_path / "m.json"
    p.write_bytes(data)
    lines, payouts = parse_mollie(p)
    ref_lines, ref_payouts = parse_mollie("tests/fixtures/mollie_docs_settlement.json")
    assert lines == ref_lines and payouts == ref_payouts
    assert all(c[0] == "live_abc" for c in api.calls)
    # the older settlement stopped the walk: its sub-lists were never fetched
    assert not any("stl_older" in c[1] for c in api.calls)


def test_fetch_period_says_when_nothing_was_paid_out(monkeypatch):
    monkeypatch.setattr(mo, "_call", make_api([api_settlement(SETTLED, "2024-03-06T09:41:44+00:00")]))
    with pytest.raises(mo.MollieError, match="no Mollie settlement was paid out in 2024-04 .*2024-03-06"):
        mo.fetch_period("live_abc", date(2024, 4, 1), date(2024, 4, 30), "2024-04")
    monkeypatch.setattr(mo, "_call", make_api([]))
    with pytest.raises(mo.MollieError, match="no settlements yet"):
        mo.fetch_period("live_abc", date(2024, 4, 1), date(2024, 4, 30), "2024-04")


def test_check_key_refuses_test_keys_and_reports_the_newest_settlement(monkeypatch):
    with pytest.raises(mo.MollieError, match="live mode only"):
        mo.check_key("test_abc")
    monkeypatch.setattr(mo, "_call", make_api([api_settlement(SETTLED, SETTLED["settledAt"])]))
    info = mo.check_key("live_abc")
    assert info == {"mode": "live", "settlements": 1,
                    "latest_settlement": {"reference": "1234567.2404.03", "settled_at": "2024-04-06T09:41:44+00:00"}}
    monkeypatch.setattr(mo, "_call", make_api([]))
    assert mo.check_key("live_abc")["latest_settlement"] is None


def test_settings_and_run_with_the_connector(app, monkeypatch):  # noqa: F811
    a = client_for(app, "Acme BV", "a@acme.test")
    assert "not a Mollie API key" in a.post("/settings/mollie", data={"mollie_key": "hello"}).text
    assert "live mode only" in a.post("/settings/mollie", data={"mollie_key": "test_abc123"}).text
    monkeypatch.setattr(mo, "_call", make_api([api_settlement(SETTLED, SETTLED["settledAt"])]))
    r = a.post("/settings/mollie", data={"mollie_key": "live_abc123"})
    assert "Connected: live mode, newest settlement 1234567.2404.03 paid out 2024-04-06" in r.text and "live_abc123" not in r.text
    assert app.state.store.connector(1, "mollie")[0] == "live_abc123"
    assert "Read the Mollie settlements" in a.get("/").text
    r = a.post("/runs", data={"period": "2024-04", "as_of": "2024-05-07", "mollie_fetch": "1"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    run_id = r.headers["location"].rsplit("/", 1)[1]
    meta = app.state.store.run_meta(1, run_id)
    # the docs settlement was paid out in April 2024 but its payments date from March: only the costs line is in period
    assert [f["kind"] for f in meta["files"]] == ["mollie"] and meta["stats"]["settlement_lines_in_period"] == 1
    r = a.post("/runs", data={"period": "2024-06", "as_of": "2024-07-07", "mollie_fetch": "1"}, follow_redirects=False)
    assert "Mollie settlements failed: no Mollie settlement was paid out in 2024-06" in r.text
    a.post("/settings/mollie", data={"remove": "1"})
    assert app.state.store.connector(1, "mollie") is None
