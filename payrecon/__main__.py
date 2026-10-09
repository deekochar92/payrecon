"""CLI.

  python -m payrecon demo --seed 7 --out demo_out
  python -m payrecon run --period 2026-08 --as-of 2026-09-07 --folder exports/ --out out/
  python -m payrecon run --period 2026-08 --stripe s.csv --mollie m.json --adyen a.csv \
                         --bank camt.xml --ledger ledger.csv --out out/
  python -m payrecon eval --seeds 20
  python -m payrecon anonymise --folder exports/ --out anon/      # then: run --folder anon/
  python -m payrecon serve --port 8765                            # local upload page (pip install .[web])
"""
from __future__ import annotations

import argparse
import calendar
import json
import sys
from datetime import date
from pathlib import Path

from .config import Config
from .engine import reconcile
from .evaluate import run_eval, score
from .load import load, load_folder
from .report import write_all
from .synth import generate


def _period(s: str) -> tuple[date, date]:
    y, m = map(int, s.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="payrecon")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="generate a synthetic month, reconcile it, score it")
    d.add_argument("--seed", type=int, default=3)
    d.add_argument("--out", default="demo_out")
    r = sub.add_parser("run", help="reconcile real exports")
    r.add_argument("--period", required=True, help="YYYY-MM")
    r.add_argument("--as-of", help="date the data was pulled (default: today)")
    r.add_argument("--folder")
    for k in ("stripe", "mollie", "adyen", "bank", "ledger", "config"):
        r.add_argument(f"--{k}")
    r.add_argument("--out", default="out")
    e = sub.add_parser("eval", help="precision/recall on planted breaks across seeds")
    e.add_argument("--seeds", type=int, default=20)
    an = sub.add_parser("anonymise", help="parse exports locally and write an anonymised dataset.json bundle")
    an.add_argument("--folder")
    for k in ("stripe", "mollie", "adyen", "bank", "ledger", "config"):
        an.add_argument(f"--{k}")
    an.add_argument("--out", default="anon", help="folder for dataset.json (share this)")
    an.add_argument("--salt-file", default="payrecon_salt.txt",
                    help="salt kept by the customer; reused across months, never shared (default: payrecon_salt.txt)")
    sv = sub.add_parser("serve", help="local web app: upload exports, auto-detect formats, read the report")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--data-dir", default="payrecon_runs")
    sv.add_argument("--demo", action="store_true", help="stateless demo: synthetic months only, no uploads, nothing stored")
    sv.add_argument("--hosted", action="store_true",
                    help="multi-tenant app with accounts (DATABASE_URL, PAYRECON_SECRET; pip install .[hosted])")
    a = ap.parse_args(argv)

    if a.cmd == "serve":
        from .web.app import serve
        serve(a.host, a.port, a.data_dir, demo=a.demo, hosted=a.hosted)
        return 0

    if a.cmd == "demo":
        inp = Path(a.out) / "input"
        truth = generate(a.seed, inp)
        cfg = Config()
        res = reconcile(load_folder(inp, cfg), date.fromisoformat(truth["period_start"]),
                        date.fromisoformat(truth["period_end"]), date.fromisoformat(truth["as_of"]), cfg)
        paths = write_all(res, a.out)
        sc = score(res, truth)
        tp = sum(v["tp"] for v in sc.values())
        fp = sum(v["fp"] for v in sc.values())
        fn = sum(v["fn"] for v in sc.values())
        print(json.dumps({"stats": res.stats, "planted_found": tp, "false_positives": fp, "missed": fn,
                          "outputs": paths}, indent=2))
        return 0
    if a.cmd == "run":
        cfg = Config.load(a.config)
        start, end = _period(a.period)
        as_of = date.fromisoformat(a.as_of) if a.as_of else date.today()
        ds = load_folder(a.folder, cfg) if a.folder else load(a.stripe, a.mollie, a.adyen, a.bank, a.ledger, cfg)
        res = reconcile(ds, start, end, as_of, cfg)
        print(json.dumps({"stats": res.stats, "outputs": write_all(res, a.out, cfg)}, indent=2))
        return 0
    if a.cmd == "eval":
        rep = run_eval(a.seeds)
        print(json.dumps(rep, indent=2))
        return 0 if not rep["failures"] else 1
    if a.cmd == "anonymise":
        from .anonymise import anonymise, dump_dataset, load_or_create_salt
        cfg = Config.load(a.config)
        ds = load_folder(a.folder, cfg) if a.folder else load(a.stripe, a.mollie, a.adyen, a.bank, a.ledger, cfg)
        salt = load_or_create_salt(a.salt_file)
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        anon = anonymise(ds, cfg, salt)
        meta = {"records": {"lines": len(anon.lines), "payouts": len(anon.payouts), "bank": len(anon.bank),
                            "ledger": len(anon.ledger)},
                "hash": "HMAC-SHA256, 16 hex chars, salted; salt not included",
                "anonymised_on": date.today().isoformat()}
        dump_dataset(anon, out / "dataset.json", meta)
        print(json.dumps({"bundle": str(out / "dataset.json"), "salt_file": a.salt_file, **meta}, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
