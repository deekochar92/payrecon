"""The LLM layer, pure part (roadmap 6.5, Linear LEA-72): what the model is shown, and the check on what it wrote.

Two uses only: a readable hypothesis per *unexplained* break (what to look for, where), and a month-end summary
in the controller's words. The model never produces a number that gets booked: it sees the engine's figures and
the break explanations, it writes prose, and `verify` rejects any text whose amounts are not among the engine's
own figures. Nothing from the uploaded files is sent, only what the run page already shows (classes, amounts,
explanations); the anonymised bundle is the privacy boundary for everything else.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation

AMOUNT = re.compile(r"(?<![\w.])-?\d{1,3}(?:[,.]\d{3})*(?:[.,]\d{2})(?![\w])|(?<![\w.])-?\d+[.,]\d{2}(?![\w])")
MAX_BREAKS = 40

SYSTEM = (
    "You help a finance controller close the month. payrecon has reconciled PSP settlement reports (Stripe, Mollie, "
    "Adyen) against the bank statement and the ledger's clearing accounts, and classified every difference. "
    "You receive the proof per PSP and the breaks the engine could not explain. Write in plain, concrete language.\n"
    "Rules: never invent, round or recompute an amount; copy amounts exactly as given, to the cent, or do not "
    "mention them. Never propose a journal entry or a number to book. For each unexplained item give a short "
    "hypothesis of the likely cause and what to check, naming the system (PSP dashboard, bank, ledger) and the "
    "record to look at. The summary is three to six sentences a controller would write in the closing file: "
    "what reconciled, what is open, what to do before closing."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "hypotheses": {"type": "array", "items": {
            "type": "object",
            "properties": {"break_id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["break_id", "text"], "additionalProperties": False}},
    },
    "required": ["summary", "hypotheses"], "additionalProperties": False,
}


def digest(run: dict, decisions: dict, labels: dict) -> dict:
    """What the model sees: the proof per PSP, counts per class and status, and the unexplained breaks."""
    breaks = run.get("breaks", [])
    counts: dict[str, dict] = {}
    for b in breaks:
        st = decisions.get(b["id"], {}).get("status", "open")
        c = counts.setdefault(labels.get(b["class"], b["class"]), {"count": 0, "open": 0, "amount": Decimal("0")})
        c["count"] += 1
        c["open"] += st == "open"
        c["amount"] += Decimal(b["amount"])
    unexplained = [{"break_id": b["id"], "psp": b["psp"], "amount": b["amount"], "explanation": b["explanation"],
                    "status": decisions.get(b["id"], {}).get("status", "open")}
                   for b in breaks if b["class"] == "unexplained"][:MAX_BREAKS]
    proofs = [{k: (str(v) if k != "psp" and k != "currency" else v) for k, v in p.items()} for p in run.get("proofs", [])]
    return {"period": run.get("period"), "as_of": run.get("as_of"), "proofs": proofs,
            "classes": {k: {"count": v["count"], "open": v["open"], "amount": str(v["amount"])} for k, v in counts.items()},
            "unexplained": unexplained}


def prompt(d: dict) -> str:
    return ("Period: " + " to ".join(d["period"]) + f" (data as of {d['as_of']}).\n\n"
            "Clearing-account proof per PSP (opening + sales + refunds + chargebacks + fees + payouts arrived = expected "
            "closing; difference to the ledger; explained by classified breaks; unexplained):\n"
            + json.dumps(d["proofs"], indent=1) + "\n\nBreaks per class (count, still open, total amount):\n"
            + json.dumps(d["classes"], indent=1) + "\n\nUnexplained items (write one hypothesis per break_id):\n"
            + json.dumps(d["unexplained"], indent=1)
            + "\n\nReturn JSON with `summary` and `hypotheses` (one entry per unexplained break_id, in the same order).")


def figures(d: dict) -> set[Decimal]:
    out: set[Decimal] = set()
    for p in d["proofs"]:
        for k, v in p.items():
            if k not in ("psp", "currency"):
                out.add(abs(Decimal(v)))
    for c in d["classes"].values():
        out.add(abs(Decimal(c["amount"])))
    for u in d["unexplained"]:
        out.add(abs(Decimal(u["amount"])))
        out.update(amounts_in(u["explanation"]))           # the engine's own sentence may be quoted
    return out


def amounts_in(text: str) -> list[Decimal]:
    found = []
    for m in AMOUNT.finditer(text or ""):
        s = m.group(0).replace(" ", "")
        if s.count(",") and s.count("."):
            s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
        elif "," in s:
            s = s.replace(",", "." if len(s.rsplit(",", 1)[1]) == 2 else "")
        try:
            found.append(abs(Decimal(s)))
        except InvalidOperation:
            continue
    return found


def verify(text: str, allowed: set[Decimal]) -> list[str]:
    """The amounts in `text` that are not engine figures. Empty means the text may be shown."""
    return [f"{a:.2f}" for a in amounts_in(text) if a not in allowed]


def check(output: dict, d: dict) -> dict:
    """Keeps only the texts whose amounts all come from the engine; records what was dropped and why."""
    allowed = figures(d)
    ids = {u["break_id"] for u in d["unexplained"]}
    kept, dropped = {}, []
    for h in output.get("hypotheses", []):
        if h.get("break_id") not in ids:
            dropped.append({"break_id": h.get("break_id"), "reason": "unknown break"})
            continue
        bad = verify(h.get("text", ""), allowed)
        if bad:
            dropped.append({"break_id": h["break_id"], "reason": f"amount(s) not from the engine: {', '.join(bad)}"})
        else:
            kept[h["break_id"]] = h["text"].strip()
    summary = (output.get("summary") or "").strip()
    bad = verify(summary, allowed)
    if bad:
        dropped.append({"break_id": None, "reason": f"summary mentions amount(s) not from the engine: {', '.join(bad)}"})
        summary = ""
    return {"summary": summary, "hypotheses": kept, "dropped": dropped}
