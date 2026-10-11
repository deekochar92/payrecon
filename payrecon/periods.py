"""A month in context (Linear LEA-56) and closing a period (LEA-70). Pure functions over the stored JSON of two
runs: nothing here recomputes a number; it compares what the engine already produced.

- opening check: last month's ledger closing per PSP against this month's opening balance.
- in transit: payouts last month flagged as in transit or missing, and whether this month's bank statement
  shows them arrived (the engine's L1 matches, `arrived_payouts` in breaks.json).
- carried breaks: a break this month with the same class, PSP and key as one last month that was not
  dismissed: shown as "also last month" instead of as a new finding.
- closing: a period can be closed when every break has a decision; the closure freezes decisions.
"""
from __future__ import annotations

from decimal import Decimal

CARRY_CLASSES = ("in_transit", "missing_payout")


def item_key(b: dict) -> tuple:
    return (b["class"], b["psp"], b["key"])


def context(prev: dict | None, cur: dict) -> dict | None:
    """prev/cur: {"breaks", "proofs", "decisions", "arrived_payouts"} (prev may be None)."""
    if not prev:
        return None
    prev_dec = prev.get("decisions") or {}
    opening = []
    prev_close = {p["psp"]: Decimal(str(p["ledger_closing"])) for p in prev.get("proofs", [])}
    for p in cur.get("proofs", []):
        if p["psp"] in prev_close:
            o = Decimal(str(p["opening"]))
            opening.append({"psp": p["psp"], "previous_closing": str(prev_close[p["psp"]]), "opening": str(o),
                            "ok": o == prev_close[p["psp"]], "difference": str(o - prev_close[p["psp"]])})
    arrived = set(cur.get("arrived_payouts") or [])
    cur_keys = {item_key(b) for b in cur.get("breaks", [])}
    transit = []
    for b in prev.get("breaks", []):
        if b["class"] in CARRY_CLASSES and prev_dec.get(b["id"], {}).get("status") != "dismissed":
            still = item_key(b) in cur_keys
            transit.append({"payout": b["key"], "psp": b["psp"], "amount": b["amount"], "was": b["class"],
                            "arrived": b["key"] in arrived, "still_open": still})
    prev_by_key = {item_key(b): b for b in prev.get("breaks", []) if prev_dec.get(b["id"], {}).get("status") != "dismissed"}
    carried = []
    for b in cur.get("breaks", []):
        pb = prev_by_key.get(item_key(b))
        if pb:
            carried.append({"id": b["id"], "previous_id": pb["id"], "class": b["class"], "psp": b["psp"], "key": b["key"],
                            "previous_status": prev_dec.get(pb["id"], {}).get("status", "open")})
    return {"opening": opening, "in_transit": transit, "carried": carried,
            "ok": all(o["ok"] for o in opening) and not any(t["still_open"] for t in transit)}


def can_close(breaks: list[dict], decisions: dict) -> tuple[bool, int]:
    """(closable, number of undecided breaks). Every break needs a decision; in-transit ones included."""
    undecided = sum(1 for b in breaks if decisions.get(b["id"], {}).get("status", "open") == "open")
    return undecided == 0, undecided


def previous_period(period: str) -> str:
    y, m = map(int, period.split("-"))
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"
