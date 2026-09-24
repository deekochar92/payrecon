"""Score the engine against planted ground truth."""
from __future__ import annotations

import json
import tempfile
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from .config import Config
from .engine import reconcile
from .load import load_folder
from .models import BreakClass
from .synth import generate


def score(result, truth: dict) -> dict:
    """Per-class true positives, false positives, false negatives; amounts must match to the cent."""
    want = {(b["class"], b["key"]): Decimal(b["amount"]) for b in truth["breaks"]}
    got = {}
    for b in result.breaks:
        got[(b.cls.value, b.key)] = b.amount
    per = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0, "amount_errors": 0})
    for k, amt in want.items():
        if k in got:
            per[k[0]]["tp"] += 1
            if abs(got[k] - amt) > Decimal("0.01"):
                per[k[0]]["amount_errors"] += 1
        else:
            per[k[0]]["fn"] += 1
    for k in got:
        if k not in want:
            per[k[0]]["fp"] += 1
    return dict(per)


def run_eval(seeds: int = 20, start_seed: int = 1) -> dict:
    total = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0, "amount_errors": 0})
    residue = Decimal("0")
    lines = 0
    failures = []
    for s in range(start_seed, start_seed + seeds):
        with tempfile.TemporaryDirectory() as tmp:
            truth = generate(s, tmp)
            cfg = Config()
            ds = load_folder(tmp, cfg)
            res = reconcile(ds, date.fromisoformat(truth["period_start"]), date.fromisoformat(truth["period_end"]),
                            date.fromisoformat(truth["as_of"]), cfg)
            lines += res.stats["settlement_lines_in_period"]
            for p in res.proofs:
                residue += abs(p.unexplained)
            sc = score(res, truth)
            for c, v in sc.items():
                for k in v:
                    total[c][k] += v[k]
                if v["fp"] or v["fn"] or v["amount_errors"]:
                    failures.append({"seed": s, "class": c, **v})
    report = {}
    for c, v in sorted(total.items()):
        tp, fp, fn = v["tp"], v["fp"], v["fn"]
        report[c] = {**v, "precision": round(tp / (tp + fp), 4) if tp + fp else None,
                     "recall": round(tp / (tp + fn), 4) if tp + fn else None}
    tp = sum(v["tp"] for v in total.values())
    fp = sum(v["fp"] for v in total.values())
    fn = sum(v["fn"] for v in total.values())
    return {"seeds": seeds, "settlement_lines": lines, "by_class": report,
            "overall": {"tp": tp, "fp": fp, "fn": fn,
                        "precision": round(tp / (tp + fp), 4) if tp + fp else None,
                        "recall": round(tp / (tp + fn), 4) if tp + fn else None},
            "proof_residue_total": str(residue), "failures": failures}
