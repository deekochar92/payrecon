"""Roadmap 3.3: decisions on breaks are stored per run, never touch amounts, and show on the review screen."""
import json
from pathlib import Path

import pytest

from payrecon.review import decide, load_decisions, summary


def test_decide_persists_and_validates(tmp_path):
    ids = {"0:fee_unbooked:stripe:stripe", "1:sale_unbooked:adyen:ORD-1"}
    d = decide(tmp_path, "1:sale_unbooked:adyen:ORD-1", "confirm", comment="checked with Adyen", valid_ids=ids)
    assert d["status"] == "confirmed" and d["comments"][0]["text"] == "checked with Adyen"
    d = decide(tmp_path, "1:sale_unbooked:adyen:ORD-1", "change", "duplicate_posting", valid_ids=ids)
    assert d["status"] == "changed" and d["new_class"] == "duplicate_posting" and len(d["comments"]) == 1
    decide(tmp_path, "0:fee_unbooked:stripe:stripe", "dismiss", valid_ids=ids)
    decide(tmp_path, "0:fee_unbooked:stripe:stripe", "reopen", valid_ids=ids)
    saved = load_decisions(tmp_path)
    assert saved["0:fee_unbooked:stripe:stripe"]["status"] == "open"
    assert saved["1:sale_unbooked:adyen:ORD-1"]["new_class"] == "duplicate_posting"
    with pytest.raises(ValueError, match="unknown break"):
        decide(tmp_path, "9:x:y:z", "confirm", valid_ids=ids)
    with pytest.raises(ValueError, match="choose a class"):
        decide(tmp_path, "0:fee_unbooked:stripe:stripe", "change", "", valid_ids=ids)
    with pytest.raises(ValueError, match="already"):
        decide(tmp_path, "0:fee_unbooked:stripe:stripe", "change", "fee_unbooked", valid_ids=ids)
    with pytest.raises(ValueError, match="unknown action"):
        decide(tmp_path, "0:fee_unbooked:stripe:stripe", "approve", valid_ids=ids)
    breaks = [{"id": i} for i in ids]
    assert summary(breaks, saved) == {"open": 1, "confirmed": 0, "changed": 1, "dismissed": 0}


@pytest.fixture
def run(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from payrecon.web.app import create_app
    client = TestClient(create_app(tmp_path / "runs", Path(__file__).parent.parent / "config"))
    r = client.post("/runs/synthetic", data={"seed": "5"}, follow_redirects=False)
    return client, r.headers["location"], tmp_path / "runs"


def test_review_screen_round_trip(run):
    client, url, runs = run
    run_dir = next(runs.iterdir())
    breaks = json.loads((run_dir / "breaks.json").read_text())["breaks"]
    before = (run_dir / "breaks.json").read_bytes()
    page = client.get(url).text
    assert "Review" in page and f'data-count="open">{len(breaks)}<' in page and "Confirm" in page
    fee = next(b for b in breaks if b["class"] == "fee_unbooked")
    r = client.post(f"{url}/decide", data={"break_id": fee["id"], "action": "confirm", "comment": "seen it"},
                    follow_redirects=False)
    assert r.status_code == 303
    sale = next(b for b in breaks if b["class"] == "sale_unbooked")
    client.post(f"{url}/decide", data={"break_id": sale["id"], "action": "change", "new_class": "duplicate_posting"})
    other = next(b for b in breaks if b["class"] == "missing_payout")
    client.post(f"{url}/decide", data={"break_id": other["id"], "action": "dismiss"})
    page = client.get(url).text
    assert all(f'data-count="{k}">1<' in page for k in ("confirmed", "changed", "dismissed"))
    assert "seen it" in page and "→ Duplicate posting" in page and "Reopen" in page
    saved = json.loads((run_dir / "decisions.json").read_text())
    assert saved[fee["id"]]["status"] == "confirmed" and saved[sale["id"]]["new_class"] == "duplicate_posting"
    # decisions never touch the engine's numbers
    assert (run_dir / "breaks.json").read_bytes() == before
    # bad input is explained, not swallowed
    r = client.post(f"{url}/decide", data={"break_id": sale["id"], "action": "change", "new_class": ""})
    assert r.status_code == 200 and "choose a class" in r.text
    r = client.post(f"{url}/decide", data={"break_id": "nope", "action": "confirm"})
    assert r.status_code == 200 and "unknown break" in r.text
