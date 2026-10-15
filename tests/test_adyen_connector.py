"""Linear LEA-60: Adyen settlement report download per batch (against the published sample; no network)."""
import io
import json
import urllib.error
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.hosted import adyen as ad  # noqa: E402
from payrecon.hosted.app import create_hosted_app  # noqa: E402

SAMPLE = Path("tests/fixtures/adyen_official_sample.csv").read_bytes()   # batch 134, July 2023


def shifted(batch: int, year: int, month: int) -> bytes:
    """The sample with its batch number and month replaced: a sequence of batches to walk."""
    text = SAMPLE.decode("utf-8-sig").replace(",134,", f",{batch},").replace("2023-07-", f"{year}-{month:02d}-").replace("2023-08-", f"{year}-{month + 1:02d}-")
    return text.encode()


def test_url_merge_and_period_walk():
    assert ad.report_url("test", "Acme ECOM", 134) == "https://ca-test.adyen.com/reports/download/MerchantAccount/Acme%20ECOM/settlement_detail_report_batch_134.csv"
    assert ad.batch_dates(SAMPLE) == (date(2023, 7, 31), date(2023, 8, 3))
    # months with 31 days only: the sample's rows sit on the 31st and the first days of the next month
    batches = {10: shifted(10, 2026, 5), 11: shifted(11, 2026, 7), 12: shifted(12, 2026, 7), 13: shifted(13, 2026, 8), 14: shifted(14, 2026, 10)}
    calls = []

    def fetch(env, ma, n, user, pw):
        calls.append(n)
        assert (env, ma, user, pw) == ("test", "AcmeECOM", "report@Company.Acme", "s3cret")
        return batches.get(n)
    creds, settings = {"username": "report@Company.Acme", "password": "s3cret"}, {"environment": "test", "merchant_account": "AcmeECOM", "first_batch": 10}
    data, new = ad.fetch_period(creds, settings, date(2026, 7, 1), date(2026, 7, 31), fetch=fetch)
    assert calls == [10, 11, 12, 13], "stops at the first batch after the period"
    assert new["next_batch"] == 11 and new["last_seen_batch"] == 13
    rows = data.decode().splitlines()
    assert rows[0].startswith("Company Account,") and len(rows) == 1 + 2 * (len(SAMPLE.decode("utf-8-sig").splitlines()) - 1)
    assert rows.count(rows[0]) == 1 and ",11," in data.decode() and ",12," in data.decode() and ",13," not in data.decode()
    # the merged file is a valid Adyen report for the parser
    import tempfile
    from payrecon.parsers import parse_adyen
    from payrecon.detect import detect
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "adyen_2026-07.csv"
        p.write_bytes(data)
        assert detect(p).kind == "adyen"
        lines, payouts = parse_adyen(p)
    assert {l.payout_id for l in lines} == {"adyen-batch-11", "adyen-batch-12"}
    # next time the walk starts at 11; nothing in a later period yet
    with pytest.raises(ad.AdyenError, match="no Adyen batch has rows"):
        ad.fetch_period(creds, new, date(2026, 12, 1), date(2026, 12, 31), fetch=fetch)   # batch 14 ends in November
    with pytest.raises(ad.AdyenError, match="no settlement report at batch 99"):
        ad.fetch_period(creds, {**settings, "first_batch": 99}, date(2026, 7, 1), date(2026, 7, 31), fetch=fetch)
    info = ad.check(creds, settings, fetch=fetch)
    assert info["next_batch"] == 10 and info["first_batch_dates"] == ["2026-05-31", "2026-06-03"]


def test_download_errors(monkeypatch):
    def refuse(code):
        def urlopen(req, timeout=0):
            assert req.get_header("Authorization").startswith("Basic ")
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b""))
        return urlopen
    monkeypatch.setattr(ad.urllib.request, "urlopen", refuse(404))
    assert ad.download("test", "M", 1, "u", "p") is None
    monkeypatch.setattr(ad.urllib.request, "urlopen", refuse(401))
    with pytest.raises(ad.AdyenError, match="did not accept the user name and password"):
        ad.download("test", "M", 1, "u", "p")
    monkeypatch.setattr(ad.urllib.request, "urlopen", refuse(403))
    with pytest.raises(ad.AdyenError, match="Merchant Report Download role and access to merchant account M"):
        ad.download("test", "M", 1, "u", "p")

    def refuse_with_text(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "x", {}, io.BytesIO(b"Not allowed for this merchant account"))
    monkeypatch.setattr(ad.urllib.request, "urlopen", refuse_with_text)
    with pytest.raises(ad.AdyenError, match="Adyen said: Not allowed for this merchant account"):
        ad.download("test", "M", 1, "u", "p")
    monkeypatch.setattr(ad.urllib.request, "urlopen", lambda req, timeout=0: io.BytesIO(SAMPLE))
    assert ad.download("live", "M", 134, "u", "p") == SAMPLE


def test_settings_and_run_with_adyen(tmp_path, monkeypatch):
    app = create_hosted_app(f"sqlite:///{tmp_path}/t.db", "unit-test-secret-0123456789")
    store = app.state.store
    c = TestClient(app, base_url="http://testserver")
    c.post("/signup", data={"company": "Acme BV", "email": "a@acme.test", "password": "correct horse battery"}, follow_redirects=False)
    batches = {7: shifted(7, 2026, 8)}
    monkeypatch.setattr(ad, "download", lambda env, ma, n, u, p: batches.get(n))
    assert "Adyen connection" in c.get("/settings").text
    assert "needs the environment" in c.post("/settings/adyen", data={"merchant_account": "AcmeECOM", "username": "", "password": ""}).text
    assert "batch 9 does not exist" in c.post("/settings/adyen", data={"environment": "test", "merchant_account": "AcmeECOM", "username": "report@Company.Acme", "password": "pw", "first_batch": "9"}).text
    r = c.post("/settings/adyen", data={"environment": "test", "merchant_account": "AcmeECOM", "username": "report@Company.Acme", "password": "pw", "first_batch": "7"})
    assert "Saved" in r.text and "merchant account AcmeECOM" in r.text
    conn = store.connector(1, "adyen")
    assert json.loads(conn[0]) == {"username": "report@Company.Acme", "password": "pw"} and conn[1]["next_batch"] == 7
    assert "pw" not in json.dumps(conn[1])
    assert "Download the Adyen settlement reports" in c.get("/").text
    from payrecon.synth import generate
    generate(3, tmp_path / "m")
    files = [("files", (n, (tmp_path / "m" / n).read_bytes())) for n in ("bank_camt053.xml", "exact_transactionlines.json")]
    r = c.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07", "adyen_fetch": "1"}, files=files, follow_redirects=False)
    assert r.status_code == 303
    meta = store.run_meta(1, r.headers["location"].rsplit("/", 1)[1])
    assert sorted(f["kind"] for f in meta["files"]) == ["adyen", "camt053", "exact_json"] and any(f["name"] == "adyen_2026-08.csv" for f in meta["files"])
    assert store.connector(1, "adyen")[1]["last_seen_batch"] == 7
    assert "no Adyen batch has rows" in c.post("/runs", data={"period": "2026-10", "as_of": "2026-11-07", "adyen_fetch": "1"}, files=files).text
    # the scheduler includes Adyen in the monthly run
    from payrecon.hosted import schedule as sch
    from datetime import datetime, timezone
    import payrecon.hosted.stripe as st
    monkeypatch.setattr(st, "check_key", lambda key: {"mode": "test", "report_type": st.REPORT_TYPE})
    c.post("/settings/stripe", data={"stripe_key": "rk_test_abc123"})
    c.post("/settings/schedule", data={"monthly_enabled": "1", "monthly_day": "3"})
    stripe_csv = (tmp_path / "m" / "stripe_payout_reconciliation.csv").read_bytes()
    # a PSP that cannot be pulled does not stop the month: draft without it, plus a keyed alert (no batch for November)
    done = sch.tick(store, datetime(2026, 12, 3, 9, tzinfo=timezone.utc), lambda k, s, e: stripe_csv)
    draft = store.run_meta(1, done["drafts"][0])
    assert draft["draft"] and draft["period"] == "2026-11" and [f["kind"] for f in draft["files"]] == ["stripe"]
    assert any(a["kind"] == "fetch_failed" and "Adyen report for 2026-11" in a["message"] for a in store.alerts(1))
    # October has a batch (August already has a run, so the scheduler would skip it)
    batches[8] = shifted(8, 2026, 10)
    done = sch.tick(store, datetime(2026, 11, 3, 9, tzinfo=timezone.utc), lambda k, s, e: stripe_csv)
    draft = store.run_meta(1, done["drafts"][0])
    assert draft["period"] == "2026-10" and sorted(f["kind"] for f in draft["files"]) == ["adyen", "stripe"]
    c.post("/settings/adyen", data={"remove": "1"})
    assert store.connector(1, "adyen") is None
