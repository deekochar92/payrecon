"""Roadmap 3.4: Excel export and the Exact import file, with review decisions applied."""
import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payrecon.config import Config
from payrecon.engine import reconcile
from payrecon.export import break_ids, effective_breaks, entries_to_book, write_xlsx
from payrecon.load import load_folder
from payrecon.report import write_entries
from payrecon.synth import generate

START, END, AS_OF = date(2026, 8, 1), date(2026, 8, 31), date(2026, 9, 7)


@pytest.fixture(scope="module")
def res(tmp_path_factory):
    d = tmp_path_factory.mktemp("m")
    generate(11, d)
    return reconcile(load_folder(d), START, END, AS_OF)


def _decisions(res):
    ids = break_ids(res)
    with_entry = [i for i, b in zip(ids, res.breaks) if b.entry]
    return {with_entry[0]: {"status": "confirmed", "new_class": None, "comments": [{"text": "ok", "at": "x"}]},
            with_entry[1]: {"status": "dismissed", "new_class": None, "comments": []},
            with_entry[2]: {"status": "changed", "new_class": "duplicate_posting", "comments": []}}, with_entry


def test_decisions_filter_breaks_and_entries(res):
    dec, ids = _decisions(res)
    eff = {bid for bid, _, _ in effective_breaks(res, dec)}
    assert ids[0] in eff and ids[2] in eff and ids[1] not in eff
    book = {bid for bid, _ in entries_to_book(res, dec)}
    assert ids[0] in book and ids[1] not in book and ids[2] not in book        # changed: entry not booked
    assert {bid for bid, _ in entries_to_book(res, dec, confirmed_only=True)} == {ids[0]}
    assert len(entries_to_book(res, None)) == sum(1 for b in res.breaks if b.entry)


def test_import_file_respects_decisions(res, tmp_path):
    dec, ids = _decisions(res)
    n_all = write_entries(res, tmp_path / "all.csv", Config())
    n_rev = write_entries(res, tmp_path / "rev.csv", Config(), dec)
    n_conf = write_entries(res, tmp_path / "conf.csv", Config(csv_header_row=True), dec, confirmed_only=True)
    assert n_all == sum(1 for b in res.breaks if b.entry) and n_rev == n_all - 2 and n_conf == 1
    with open(tmp_path / "conf.csv", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    assert {r["EntryNumber"] for r in rows} == {"1"}
    assert sum(Decimal(r["Amount FC"].replace(",", ".")) for r in rows) == 0


def test_xlsx_workbook(res, tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    dec, ids = _decisions(res)
    write_xlsx(res, tmp_path / "b.xlsx", dec)
    wb = openpyxl.load_workbook(tmp_path / "b.xlsx")
    assert wb.sheetnames == ["Proof", "Breaks", "Entries", "Review"]
    proof = wb["Proof"]
    assert [c.value for c in proof[3]][:3] == ["PSP", "Currency", "Opening"]
    psps = [proof.cell(row=r, column=1).value for r in range(4, 7)]
    assert sorted(psps) == ["Adyen", "Mollie", "Stripe"]
    for r in range(4, 7):
        assert proof.cell(row=r, column=14).value == 0.0            # unexplained
    breaks = wb["Breaks"]
    hdr = [c.value for c in breaks[1]]
    rows = [dict(zip(hdr, [c.value for c in row])) for row in breaks.iter_rows(min_row=2)]
    assert len(rows) == len(res.breaks) - 1                        # the dismissed one is gone
    changed = next(r for r in rows if r["Status"] == "changed")
    assert changed["Changed to"] == "Duplicate posting"
    assert next(r for r in rows if r["Status"] == "confirmed")["Comments"] == "ok"
    assert all(isinstance(r["Amount"], (int, float)) for r in rows)
    review = {review_row[0].value: review_row[1].value for review_row in wb["Review"].iter_rows(min_row=2, max_row=5)}
    assert review == {"open": len(res.breaks) - 3, "confirmed": 1, "changed": 1, "dismissed": 1}
    entries = wb["Entries"]
    ehdr = [c.value for c in entries[1]]
    erows = [dict(zip(ehdr, [c.value for c in row])) for row in entries.iter_rows(min_row=2)]
    assert {r["Entry"] for r in erows} and all(r["Status"] != "changed" for r in erows)
    by_entry = {}
    for r in erows:
        by_entry[r["Entry"]] = round(by_entry.get(r["Entry"], 0) + r["Amount (Dr +)"], 2)
    assert all(v == 0 for v in by_entry.values())


def test_web_downloads_apply_current_decisions(tmp_path):
    pytest.importorskip("fastapi")
    openpyxl = pytest.importorskip("openpyxl")
    from fastapi.testclient import TestClient
    from payrecon.web.app import create_app
    import json
    client = TestClient(create_app(tmp_path / "runs", Path(__file__).parent.parent / "config"))
    url = client.post("/runs/synthetic", data={"seed": "5"}, follow_redirects=False).headers["location"]
    run_dir = next((tmp_path / "runs").iterdir())
    breaks = json.loads((run_dir / "breaks.json").read_text())["breaks"]
    with_entry = [b for b in breaks if b["entry"]]
    client.post(f"{url}/decide", data={"break_id": with_entry[0]["id"], "action": "confirm"})
    client.post(f"{url}/decide", data={"break_id": with_entry[1]["id"], "action": "dismiss"})
    conf = client.get(f"{url}/journal_entries_confirmed.csv")
    assert conf.status_code == 200 and conf.text.count("\n") == len(with_entry[0]["entry"]["lines"])   # no header
    rev = client.get(f"{url}/journal_entries_reviewed.csv").text
    assert rev.count("\n") == client.get(f"{url}/journal_entries.csv").text.count("\n") - len(with_entry[1]["entry"]["lines"])
    x = client.get(f"{url}/reviewed.xlsx")
    assert x.status_code == 200
    (tmp_path / "r.xlsx").write_bytes(x.content)
    wb = openpyxl.load_workbook(tmp_path / "r.xlsx")
    assert wb["Review"]["B3"].value == 1 and wb["Review"]["B5"].value == 1     # confirmed 1, dismissed 1
    assert client.get(f"{url}/breaks.xlsx").status_code == 200
