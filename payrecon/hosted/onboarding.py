"""Getting-started checklist (Linear LEA-82): the first run in ten minutes without help.

Pure: `steps(state)` turns a few facts about the workspace into an ordered checklist with what is done and
what to do next. The workspace page shows it until the first real month is reconciled and the chart of
accounts has been saved, or until an owner dismisses it.
"""
from __future__ import annotations


def steps(state: dict) -> list[dict]:
    """state: config_saved, stripe, adyen, exact, exact_available, synthetic_runs, real_runs, members, pending_invites."""
    psp = state.get("stripe") or state.get("adyen") or state.get("mollie")
    out = [
        {"key": "accounts", "done": bool(state.get("config_saved")), "href": "/settings",
         "title": "Check the chart of accounts",
         "text": "The clearing account per PSP, the bank account and the eight result accounts. The defaults are a "
                 "Dutch chart; change the codes to yours and save, even when nothing changes, so the engine books to "
                 "accounts that exist."},
        {"key": "psp", "done": bool(psp), "href": "/settings",
         "title": "Connect Stripe (or Adyen)",
         "text": "A restricted Stripe key with Reports: Write, or an Adyen report download user. From then on the "
                 "settlement report is pulled for the period; no export to download."},
        {"key": "ledger", "done": bool(state.get("exact")), "href": "/settings" if state.get("exact_available") else None,
         "title": "Connect Exact Online" if state.get("exact_available") else "Export the ledger from Exact Online",
         "text": "Log in at Exact and pick the administration; the ledger and the bank journal are read at run time."
                 if state.get("exact_available") else
                 "Financial > Transactions > Export for the month (the default column set is fine), or the "
                 "TransactionLines JSON. Upload it with the bank statement."},
        {"key": "trial", "done": bool(state.get("synthetic_runs") or state.get("real_runs")), "href": "/#synthetic",
         "title": "See a month end to end",
         "text": "Run a synthetic month first: it shows the proof, the breaks, the review and the Exact import file "
                 "on data with known mistakes, in under a minute."},
        {"key": "real", "done": bool(state.get("real_runs")), "href": "/#reconcile",
         "title": "Reconcile your first real month",
         "text": "Pick last month, drop the bank statement (camt.053) and the ledger export, tick the connected "
                 "sources, and reconcile. Then review the breaks and download the import file or book them."},
        {"key": "team", "done": (state.get("members") or 0) > 1 or bool(state.get("pending_invites")), "href": "/settings",
         "title": "Invite a colleague",
         "text": "Owners change settings and connections; members review and download. Everyone's actions are in "
                 "the audit log."},
    ]
    return out


def next_step(items: list[dict]) -> dict | None:
    return next((s for s in items if not s["done"]), None)


def finished(items: list[dict]) -> bool:
    by = {s["key"]: s["done"] for s in items}
    return by["accounts"] and by["real"]
