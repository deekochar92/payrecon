"""Review decisions on breaks (roadmap 3.3): confirm, change the classification, dismiss, comment.

Decisions are stored per run in decisions.json, keyed by the stable break id from breaks.json, so a later
step (6.4, rule learning) can replay them. A decision never changes an amount: "change" only re-labels the
break; the proof and the proposed entries stay as the engine computed them.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .models import BREAK_LABELS, BreakClass

STATUSES = ("open", "confirmed", "changed", "dismissed")
ACTIONS = {"confirm": "confirmed", "change": "changed", "dismiss": "dismissed", "reopen": "open", "comment": None}
CLASS_CHOICES = [(c.value, BREAK_LABELS[c]) for c in BreakClass]


def load_decisions(run_dir: Path) -> dict:
    p = run_dir / "decisions.json"
    return json.loads(p.read_text()) if p.exists() else {}


def apply_decision(decisions: dict, break_id: str, action: str, new_class: str = "", comment: str = "",
                   valid_ids: set[str] | None = None) -> dict:
    """Pure form of `decide`: validates and updates `decisions` in place, returns the break's decision."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    if valid_ids is not None and break_id not in valid_ids:
        raise ValueError("unknown break")
    if action == "change":
        if new_class not in {c.value for c in BreakClass}:
            raise ValueError("choose a class to change to")
        if new_class == break_id.split(":")[1]:
            raise ValueError("that is already the break's class; confirm it instead")
    d = decisions.get(break_id, {"status": "open", "new_class": None, "comments": []})
    status = ACTIONS[action]
    if status:
        d["status"] = status
        d["new_class"] = new_class if action == "change" else None
        d.pop("rule", None)          # a person's decision replaces a rule-made one (and can teach a new rule)
    if comment.strip():
        d["comments"].append({"text": comment.strip()[:2000], "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    d["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    decisions[break_id] = d
    return d


def decide(run_dir: Path, break_id: str, action: str, new_class: str = "", comment: str = "",
           valid_ids: set[str] | None = None) -> dict:
    decisions = load_decisions(run_dir)
    d = apply_decision(decisions, break_id, action, new_class, comment, valid_ids)
    (run_dir / "decisions.json").write_text(json.dumps(decisions, indent=2))
    return d


def summary(breaks: list[dict], decisions: dict) -> dict:
    counts = {s: 0 for s in STATUSES}
    for b in breaks:
        counts[decisions.get(b["id"], {}).get("status", "open")] += 1
    return counts
