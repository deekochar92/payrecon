"""Roadmap 3.5: the hosted demo is stateless, refuses uploads, and serves synthetic months and downloads."""
import os
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from payrecon.web.demo import create_demo_app, synthetic_result  # noqa: E402


@pytest.fixture(scope="module")
def client():
    return TestClient(create_demo_app())


def test_landing_has_no_upload(client):
    r = client.get("/")
    assert r.status_code == 200
    assert 'type="file"' not in r.text and "Run a synthetic month" in r.text and "never come here" in r.text


def test_uploads_and_server_side_decisions_are_refused(client):
    assert client.post("/runs", data={"period": "2026-08"}, files=[("files", ("a.csv", b"x"))]).status_code == 403
    assert client.post("/demo/3/decide", data={"break_id": "x", "action": "confirm"}).status_code in (403, 404, 405)


def test_synthetic_month_and_downloads(client, tmp_path):
    r = client.post("/runs/synthetic", data={"seed": "7"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/demo/7"
    page = client.get("/demo/7").text
    assert "Clearing-account proof" in page and "seed 7" in page and "localStorage" in page
    assert "planted mistakes" in page and "Another month" in page
    assert client.get("/demo/7/journal_entries.csv").text.startswith("﻿1;90;")
    x = client.get("/demo/7/breaks.xlsx")
    assert x.status_code == 200 and x.content[:2] == b"PK"
    assert client.get("/demo/7/breaks.json").json()["stats"]["unexplained"] == 0
    assert "<!doctype" in client.get("/demo/7/report.html").text
    assert client.get("/demo/7/etc").status_code == 404
    assert client.get("/demo/abc").status_code == 404 and client.get("/demo/99999").status_code == 404


def test_nothing_is_written_outside_temp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    synthetic_result.cache_clear()
    c = TestClient(create_demo_app())
    c.get("/demo/5")
    c.get("/demo/5/breaks.xlsx")
    assert list(tmp_path.iterdir()) == []


def test_vercel_entry_point_imports():
    import importlib.util
    spec = importlib.util.spec_from_file_location("vercel_index", Path(__file__).parent.parent / "api" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.app.title == "payrecon demo" and os.environ.get("PAYRECON_DEMO") == "1"
