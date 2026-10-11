"""Rule learning from review decisions (roadmap 6.4, Linear LEA-71). Pure and deterministic, stdlib only.

A rule says: "a break that looks like *this* was always decided *that* way". It re-labels and pre-decides;
it never touches an amount, a match or the proof.

- `signature(break)` is the shape of a break: class, PSP and its explanation with every number, amount,
  date and reference blanked. Two sale-unbooked breaks share a signature; two unknown bank credits share
  one only when they come from the same counterparty with the same kind of text, because the explanation
  names the counterparty.
- `propose(history)` looks at every decided break across past runs and proposes one rule per signature
  whose decisions all agree (confirm, dismiss, or change to the same class) and were taken at least
  `min_support` times. A single conflicting decision blocks the proposal: the rule must be unanimous.
- `replay(rule, history)` shows what the rule would have done on those runs: how many breaks it covers,
  on how many it agrees with the person, and where it disagrees (which the UI shows before activation).
- `apply(rules, breaks, decisions)` pre-decides the open breaks of a new run; each produced decision
  carries the rule id, so the run page shows "by rule" and the audit log counts them.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict

_AMOUNT = re.compile(r"[€$£]\s?-?[\d.,]+|-?\d[\d.,:/-]*")
_SPACE = re.compile(r"\s+")
OUTCOMES = ("confirmed", "dismissed", "changed")


def normalise(text: str) -> str:
    return _SPACE.sub(" ", _AMOUNT.sub("#", (text or "").lower())).strip()


def signature(b: dict) -> str:
    return f"{b['class']}|{b['psp']}|{normalise(b.get('explanation', ''))}"


def rule_id(sig: str) -> str:
    return hashlib.sha1(sig.encode()).hexdigest()[:12]


def outcome_of(d: dict | None) -> tuple[str, str | None] | None:
    """(status, new_class) when a person decided; None for open or rule-made decisions (no learning from itself)."""
    if not d or d.get("rule") or d.get("status", "open") not in OUTCOMES:
        return None
    return d["status"], d.get("new_class") if d["status"] == "changed" else None


def propose(history: list[tuple[list[dict], dict]], min_support: int = 2, existing: set[str] = frozenset()) -> list[dict]:
    """history: [(breaks of a run, decisions of that run)], oldest or newest first, order does not matter."""
    votes: dict[str, Counter] = defaultdict(Counter)
    examples: dict[str, list[dict]] = defaultdict(list)
    for breaks, decisions in history:
        for b in breaks:
            o = outcome_of(decisions.get(b["id"]))
            if not o:
                continue
            sig = signature(b)
            votes[sig][o] += 1
            if len(examples[sig]) < 5:
                examples[sig].append({"id": b["id"], "amount": b["amount"], "explanation": b["explanation"], "decision": o[0]})
    out = []
    for sig, c in votes.items():
        if rule_id(sig) in existing or len(c) != 1:
            continue
        (status, new_class), n = next(iter(c.items()))
        if n < min_support:
            continue
        cls, psp, shape = sig.split("|", 2)
        out.append({"id": rule_id(sig), "signature": sig, "class": cls, "psp": psp, "shape": shape,
                    "status_to": status, "new_class": new_class, "support": n, "examples": examples[sig]})
    return sorted(out, key=lambda r: (-r["support"], r["id"]))


def replay(rule: dict, history: list[tuple[list[dict], dict]]) -> dict:
    covered = agree = 0
    disagreements = []
    for breaks, decisions in history:
        for b in breaks:
            if signature(b) != rule["signature"]:
                continue
            covered += 1
            o = outcome_of(decisions.get(b["id"]))
            if o is None:
                continue
            if o == (rule["status_to"], rule["new_class"]):
                agree += 1
            elif len(disagreements) < 5:
                disagreements.append({"id": b["id"], "amount": b["amount"], "decided": o[0], "new_class": o[1]})
    return {"covered": covered, "agree": agree, "disagree": len(disagreements), "disagreements": disagreements}


def apply(rules: list[dict], breaks: list[dict], decisions: dict, at: str) -> dict:
    """Decisions a new run gets from the active rules, for breaks nobody has decided yet. Returns {break_id: decision}."""
    by_sig = {r["signature"]: r for r in rules}
    made = {}
    for b in breaks:
        if decisions.get(b["id"], {}).get("status", "open") != "open":
            continue
        r = by_sig.get(signature(b))
        if not r:
            continue
        made[b["id"]] = {"status": r["status_to"], "new_class": r["new_class"], "comments": [], "rule": r["id"],
                         "updated": at}
    return made


def describe(rule: dict, labels: dict) -> str:
    what = {"confirmed": "confirm it", "dismissed": "dismiss it",
            "changed": f"re-classify it as {labels.get(rule['new_class'], rule['new_class'])}"}[rule["status_to"]]
    return f"When a {labels.get(rule['class'], rule['class'])} break on {rule['psp'].title()} looks like \"{rule['shape']}\", {what}."
