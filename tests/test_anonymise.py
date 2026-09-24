"""Roadmap 3.1: the anonymised bundle reconciles exactly like the original, and leaks nothing."""
import json
import re
from datetime import date
from pathlib import Path

from payrecon.anonymise import Hasher, anonymise, dump_dataset, load_dataset, load_or_create_salt
from payrecon.config import Config
from payrecon.engine import reconcile
from payrecon.evaluate import score
from payrecon.load import load_folder
from payrecon.synth import generate

START, END, AS_OF = date(2026, 8, 1), date(2026, 8, 31), date(2026, 9, 7)


def _shape(res):
    return sorted((b.cls, b.psp, b.layer, b.amount, b.proof_effect) for b in res.breaks)


def test_anonymised_bundle_reconciles_to_the_cent(tmp_path):
    truth = generate(17, tmp_path / "in")
    cfg = Config()
    ds = load_folder(tmp_path / "in", cfg)
    original = reconcile(ds, START, END, AS_OF, cfg)
    salt = load_or_create_salt(tmp_path / "salt.txt")
    (tmp_path / "anon").mkdir()
    dump_dataset(anonymise(ds, cfg, salt), tmp_path / "anon" / "dataset.json")
    anon_ds = load_folder(tmp_path / "anon", cfg)              # picks up dataset.json
    anon = reconcile(anon_ds, START, END, AS_OF, cfg)
    assert anon.proofs == original.proofs
    assert _shape(anon) == _shape(original)
    assert anon.stats == original.stats
    # the planted breaks are still found, under their hashed keys
    h = Hasher(salt)
    hashed_truth = dict(truth)
    hashed_truth["breaks"] = [dict(b, key=h(b["key"]) if b["class"] not in ("fee_unbooked", "fx_variance")
                                   else b["key"]) for b in truth["breaks"]]
    hashed_truth["many_to_one"] = [h(x) for x in truth["many_to_one"]]
    sc = score(anon, hashed_truth)
    assert all(v["fn"] == 0 and v["fp"] == 0 for v in sc.values()), sc


def test_bundle_contains_no_source_identifiers(tmp_path):
    generate(17, tmp_path / "in")
    cfg = Config()
    ds = load_folder(tmp_path / "in", cfg)
    salt = load_or_create_salt(tmp_path / "salt.txt")
    dump_dataset(anonymise(ds, cfg, salt), tmp_path / "dataset.json")
    text = (tmp_path / "dataset.json").read_text()
    assert "ORD-" not in text and "po_" not in text and "tr_" not in text and "txn_" not in text
    assert "PAYMENTS EUROPE" not in text and "KPN" not in text and "CUSTOMER A" not in text
    assert "Verkoop" not in text and "Factuur" not in text
    assert not re.search(r"[\w.]+@[\w.]+", text)
    assert salt not in text
    doc = json.loads(text)
    assert doc["format"] == "payrecon-dataset/1"
    # PSP counterparties keep their PSP label so bank matching still works
    assert {b["counterparty"] for b in doc["bank"]} >= {"STRIPE", "MOLLIE", "ADYEN"}


def test_hash_is_salted_and_stable(tmp_path):
    a, b = Hasher("one"), Hasher("two")
    assert a("ORD-1") == a("ord-1") == a(" ORD-1 ") and a("ORD-1") != b("ORD-1") and a("") == ""
    salt1 = load_or_create_salt(tmp_path / "s.txt")
    assert load_or_create_salt(tmp_path / "s.txt") == salt1 and len(salt1) == 64


def test_roundtrip_of_bundle_is_lossless(tmp_path):
    generate(3, tmp_path / "in")
    ds = load_folder(tmp_path / "in")
    dump_dataset(ds, tmp_path / "d.json")
    back = load_dataset(tmp_path / "d.json")
    assert back == ds


def test_engine_makes_no_network_calls():
    """Private by design: nothing in the package imports a network module."""
    src = "".join(p.read_text() for p in Path("payrecon").glob("*.py"))
    assert not re.search(r"^\s*(import|from)\s+(urllib|http|socket|requests|ssl)\b", src, re.M)
