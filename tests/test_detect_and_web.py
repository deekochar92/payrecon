"""Roadmap 3.2: format auto-detection on every fixture and synthetic file, and the upload page."""
from pathlib import Path

import pytest

from payrecon.detect import detect
from payrecon.synth import generate

F = Path(__file__).parent / "fixtures"


def test_detects_every_fixture():
    expected = {
        "adyen_docs_example.csv": "adyen", "adyen_official_sample.csv": "adyen",
        "mollie_docs_settlement.json": "mollie", "abnamro_camt053_sample.xml": "camt053",
        "exact_transactions_export.csv": "exact_csv",
    }
    for name, kind in expected.items():
        assert detect(F / name).kind == kind, name
    assert detect(F / "exact_glaccounts_export.csv").kind == "unknown"     # a chart of accounts, not a ledger


def test_detects_every_synthetic_file(tmp_path):
    generate(5, tmp_path)
    got = {p.name: detect(p).kind for p in tmp_path.iterdir()}
    assert got == {
        "stripe_payout_reconciliation.csv": "stripe", "mollie_settlements.json": "mollie",
        "adyen_settlement_details.csv": "adyen", "bank_camt053.xml": "camt053",
        "ledger_export.csv": "ledger_csv", "exact_transactionlines.json": "exact_json",
        "exact_transactions.csv": "exact_csv", "ground_truth.json": "unknown",
    }


def test_detection_ignores_file_names_and_handles_junk(tmp_path):
    (tmp_path / "stripe.csv").write_text("Psp Reference,Merchant Account,Batch Number\n1,2,3\n")
    assert detect(tmp_path / "stripe.csv").kind == "adyen"
    (tmp_path / "empty.csv").write_text("")
    assert detect(tmp_path / "empty.csv").kind == "unknown"
    (tmp_path / "x.json").write_text("{not json")
    assert detect(tmp_path / "x.json").kind == "unknown"
    (tmp_path / "x.xml").write_text("<?xml version='1.0'?><Document><Other/></Document>")
    assert detect(tmp_path / "x.xml").kind == "unknown"
    (tmp_path / "b.bin").write_bytes(b"\x00\x01\x02")
    assert detect(tmp_path / "b.bin").kind == "unknown"


def test_load_files_rejects_duplicates_and_unknown(tmp_path):
    from payrecon.load import load_files
    generate(5, tmp_path)
    ds, dets = load_files([tmp_path / n for n in ("stripe_payout_reconciliation.csv", "bank_camt053.xml",
                                                  "ledger_export.csv")])
    assert ds.lines and ds.bank and ds.ledger and not [p for p in ds.payouts if p.psp != "stripe"]
    with pytest.raises(ValueError, match="second ledger"):
        load_files([tmp_path / "ledger_export.csv", tmp_path / "exact_transactions.csv"])
    with pytest.raises(ValueError, match="ground_truth"):
        load_files([tmp_path / "ground_truth.json"])


@pytest.fixture
def client(tmp_path):
    fastapi = pytest.importorskip("fastapi")  # noqa: F841
    from fastapi.testclient import TestClient
    from payrecon.web.app import create_app
    return TestClient(create_app(tmp_path / "runs", Path(__file__).parent.parent / "config"))


def test_upload_page_reconciles_a_synthetic_month(client, tmp_path):
    src = tmp_path / "src"
    generate(11, src)
    names = ["stripe_payout_reconciliation.csv", "mollie_settlements.json", "adyen_settlement_details.csv",
             "bank_camt053.xml", "exact_transactions.csv"]
    files = [("files", (n, (src / n).read_bytes())) for n in names]
    r = client.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07", "config": ""}, files=files,
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    run = r.headers["location"]
    page = client.get(run)
    assert page.status_code == 200
    assert "Clearing-account proof" in page.text and "Exact Online Transactions export (CSV)" in page.text
    assert "Stripe payout reconciliation report" in page.text
    je = client.get(f"{run}/journal_entries.csv")
    assert je.status_code == 200 and je.text.startswith("﻿1;90;2026;8;")   # headerless by default
    assert client.get(f"{run}/breaks.json").status_code == 200
    assert client.get(f"{run}/../etc/passwd").status_code in (404, 400)
    assert run.split("/")[-1] in client.get("/").text            # listed under recent runs


def test_upload_page_explains_unknown_and_duplicate_files(client, tmp_path):
    src = tmp_path / "src"
    generate(11, src)
    files = [("files", ("a.csv", (src / "ledger_export.csv").read_bytes())),
             ("files", ("b.csv", (src / "exact_transactions.csv").read_bytes())),
             ("files", ("notes.txt", b"hello"))]
    r = client.post("/runs", data={"period": "2026-08", "as_of": "2026-09-07"}, files=files)
    assert r.status_code == 200 and "notes.txt: CSV header not recognised" in r.text
    assert "second ledger" in r.text and "Unknown format" in r.text
    assert not list((tmp_path / "runs").iterdir())                # nothing kept for a failed run


def test_synthetic_button_and_tenant_config(client):
    r = client.post("/runs/synthetic", data={"seed": "7"}, follow_redirects=False)
    assert r.status_code == 303
    page = client.get(r.headers["location"])
    assert "synthetic month, seed 7" in page.text and "Unexplained" in page.text
    assert "exact_sample_tenant.json" in client.get("/").text
