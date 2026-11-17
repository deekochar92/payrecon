"""Scheduled runs and alerts (roadmap 6.6).

Two jobs per tenant, both driven by the Stripe connector (other PSPs and the bank follow with their connectors):

- monthly draft: on the tenant's chosen day, pull last month's Stripe report and store it as a *draft* run.
  A draft is a run without bank statement and ledger; the user completes it by uploading those two files,
  which creates the real run from the stored report plus the uploads. The draft itself books nothing.
- daily check: pull the month-to-date report and compare it with the previous month. Alerts are raised for
  a fee-rate jump, new disputes, and balance movements that are neither sales, refunds, disputes nor fees
  (reserves, adjustments). Each alert is raised once (keyed), listed on the workspace page, and marked seen.

The scheduler is one thread in the web process ticking every few minutes. It is idempotent per tenant and
day, so two instances or a restart cannot double-run. New alerts (and a new draft) are emailed once per tenant
and tick to every member, as one digest, when the server has email (mail.py); otherwise in-app only.
"""
from __future__ import annotations

import calendar
import json
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from ..models import LineType
from ..parsers import parse_stripe

FEE_JUMP_RELATIVE = Decimal("0.20")      # +20% on the effective fee rate ...
FEE_JUMP_ABSOLUTE = Decimal("0.002")     # ... and at least 0.2 percentage points
Z = Decimal("0.00")


def month_bounds(d: date) -> tuple[date, date]:
    return d.replace(day=1), d.replace(day=calendar.monthrange(d.year, d.month)[1])


def previous_month(d: date) -> tuple[date, date]:
    first = d.replace(day=1)
    last_prev = first - timedelta(days=1)
    return month_bounds(last_prev)


def fee_rate(lines) -> Decimal | None:
    charges = [l for l in lines if l.type == LineType.CHARGE and l.gross > 0]
    gross = sum((l.gross for l in charges), Z)
    if gross == 0:
        return None
    return (sum((l.fee for l in charges), Z) / gross).quantize(Decimal("0.0001"))


def alerts_from_lines(prev_lines, cur_lines, period: str) -> list[dict]:
    """Pure: the alerts a month-to-date report warrants against the previous month. Each has a stable key."""
    out = []
    prev_rate, cur_rate = fee_rate(prev_lines), fee_rate(cur_lines)
    if prev_rate and cur_rate and cur_rate - prev_rate >= FEE_JUMP_ABSOLUTE \
            and (cur_rate - prev_rate) / prev_rate >= FEE_JUMP_RELATIVE:
        out.append({"kind": "fee_spike", "key": f"fee:{period}",
                    "message": f"Stripe's effective fee rate is {cur_rate * 100:.2f}% this month against "
                               f"{prev_rate * 100:.2f}% last month.",
                    "data": {"previous": str(prev_rate), "current": str(cur_rate)}})
    for l in cur_lines:
        if l.type in (LineType.CHARGEBACK, LineType.CHARGEBACK_FEE):
            out.append({"kind": "dispute", "key": f"dispute:{l.line_id}",
                        "message": f"New dispute: {l.merchant_reference or l.psp_reference} for {abs(l.gross):.2f} "
                                   f"{l.currency} on {l.event_date:%-d %b}.",
                        "data": {"line": l.line_id, "order": l.merchant_reference, "amount": str(l.gross)}})
        elif l.type in (LineType.ADJUSTMENT, LineType.RESERVE, LineType.BALANCE_TRANSFER) and l.net != 0:
            out.append({"kind": "balance_movement", "key": f"move:{l.line_id}",
                        "message": f"Balance movement that is not a sale, refund, dispute or fee: {l.net:.2f} "
                                   f"{l.currency} on {l.event_date:%-d %b} ({l.type.value}). Check for a reserve.",
                        "data": {"line": l.line_id, "amount": str(l.net), "type": l.type.value}})
    return out


def parse_stripe_bytes(data: bytes):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "stripe.csv"
        p.write_bytes(data)
        return parse_stripe(p)


def daily_check(store, tenant_id: int, today: date, fetch) -> list[dict]:
    """Pull month-to-date and last month, raise new alerts. `fetch(key, start, end) -> bytes`."""
    conn = store.connector(tenant_id, "stripe")
    if not conn:
        return []
    key = conn[0]
    ps, pe = previous_month(today)
    cs, _ = month_bounds(today)
    prev_lines, _ = parse_stripe_bytes(fetch(key, ps, pe))
    cur_lines, _ = parse_stripe_bytes(fetch(key, cs, today))
    found = alerts_from_lines(prev_lines, cur_lines, f"{today:%Y-%m}")
    return [a for a in found if store.add_alert(tenant_id, a)]


def monthly_draft(store, tenant_id: int, today: date, fetch) -> dict | None:
    """Last month's run, once per period. With Exact connected (ledger and bank readable) it is a complete
    reconciliation with no upload at all (LEA-66); otherwise a draft that waits for the two files."""
    conn = store.connector(tenant_id, "stripe")
    if not conn:
        return None
    ps, pe = previous_month(today)
    period = f"{ps:%Y-%m}"
    if any(r["period"] == period for r in store.list_runs(tenant_id, limit=500)):
        return None
    files = [(f"stripe_{period}.csv", fetch(conn[0], ps, today))]
    for psp, fetcher in (getattr(store, "psp_fetchers", None) or {}).items():     # Adyen (LEA-60), later Mollie
        if store.connector(tenant_id, psp):
            try:
                files.append(fetcher(tenant_id, period))
            except Exception as e:  # noqa: BLE001 - the month goes on without that PSP, visibly
                store.log(tenant_id, None, f"{psp}_auto_failed", {"period": period, "error": str(e)}, ok=False)
                store.add_alert(tenant_id, {"kind": "fetch_failed", "key": f"fetch:{psp}:{period}",
                                            "message": f"{psp.title()} report for {period} could not be pulled: {e}", "data": {}})
    sources = getattr(store, "exact_sources", None)
    if sources and store.connector(tenant_id, "exact"):
        try:
            files += sources(tenant_id, period)
        except Exception as e:  # noqa: BLE001 - fall back to a draft, say why
            store.log(tenant_id, None, "exact_auto_failed", {"period": period, "error": str(e)}, ok=False)
        else:
            meta = store.create_run(tenant_id, store.owner_id(tenant_id), period, today.isoformat(), files,
                                    {"source": "schedule", "automatic": True})
            st = meta["stats"]
            no_bank = not any(name.startswith("bank_") for name, _ in files)
            msg = (f"{period} is reconciled from Stripe and Exact Online: {st['breaks']} break(s) to review, "
                   f"{st['unexplained']} unexplained.")
            if no_bank:
                msg += (" No bank statement in Exact Online for that month, so the payouts are unchecked: import it "
                        "there or upload the camt.053 and run the month again.")
            store.add_alert(tenant_id, {"kind": "month_ready", "key": f"month:{period}", "run_id": meta["id"],
                                        "message": msg, "data": {"period": period}})
            if not no_bank:                       # without bank data every payout would be "missing": not an alert
                missing_payout_alerts(store, tenant_id, meta["id"])
            return meta
    meta = store.create_run(tenant_id, store.owner_id(tenant_id), period, today.isoformat(), files,
                            {"draft": True, "source": "schedule"})
    store.add_alert(tenant_id, {"kind": "draft_ready", "key": f"draft:{period}", "run_id": meta["id"],
                                "message": f"The Stripe report for {period} is in. Upload the bank statement and the "
                                           f"ledger export to complete the reconciliation.", "data": {"period": period}})
    return meta


def missing_payout_alerts(store, tenant_id: int, run_id: str) -> int:
    """One alert per payout the bank has not received (needs bank data, so only on complete runs)."""
    doc = json.loads(store.get_blob(tenant_id, run_id, "breaks.json") or b'{"breaks":[]}')
    n = 0
    for b in doc["breaks"]:
        if b["class"] == "missing_payout":
            n += store.add_alert(tenant_id, {"kind": "missing_payout", "key": f"missing:{b['psp']}:{b['key']}", "run_id": run_id,
                                             "message": b["explanation"], "data": {"payout": b["key"], "amount": b["amount"]}})
    return n


def notify(store, tenant_id: int, messages: list[str]) -> int:
    """One digest email to every member of the tenant; returns how many were sent. No tenant data, only the
    alert sentences (amounts and references of PSP lines, never ledger or bank content) and a link."""
    mailer = getattr(store, "mailer", None)
    if not mailer or not mailer.configured or not messages:
        return 0
    from .mail import alerts_text, public_url
    company = store.tenant(tenant_id).name
    n = 0
    for email in store.emails(tenant_id):
        n += bool(mailer.send(email, f"payrecon: {len(messages)} new alert(s) for {company}",
                              alerts_text(company, messages, public_url())))
    store.log(tenant_id, None, "alerts_emailed", {"alerts": len(messages), "recipients": n})
    return n


def tick(store, now: datetime | None = None, fetch=None) -> dict:
    """One scheduler pass over all tenants. Returns what it did, for logs and tests."""
    from .stripe import fetch_report
    fetch = fetch or fetch_report
    now = now or datetime.now(timezone.utc)
    today = now.date()
    done = {"drafts": [], "checks": [], "errors": [], "emails": 0, "renewed": []}
    keepalive = getattr(store, "exact_keepalive", None)
    for tid in (store.connector_tenants("exact") if keepalive else []):
        try:
            was_expired = bool((store.connector(tid, "exact") or (None, {}))[1].get("expired"))
            outcome = keepalive(tid, int(now.timestamp()))
            if outcome == "renewed":
                done["renewed"].append(tid)
            elif outcome == "expired" and not was_expired:      # tell the workspace once, by email too
                from .exact import EXPIRED_TEXT
                done["emails"] += notify(store, tid, [EXPIRED_TEXT])
        except Exception as e:  # noqa: BLE001 - one tenant's failure must not stop the others
            done["errors"].append((tid, str(e)))
            store.log(tid, None, "schedule_failed", {"error": str(e)}, ok=False)
    for sch in store.schedules_due(today):
        tid = sch["tenant_id"]
        messages = []
        try:
            if sch["monthly_due"]:
                meta = monthly_draft(store, tid, today, fetch)
                store.mark_schedule(tid, monthly_period=f"{previous_month(today)[0]:%Y-%m}")
                if meta:
                    done["drafts"].append(meta["id"])
                    messages.append(f"{meta['period']} is reconciled: {meta['stats']['breaks']} break(s) to review."
                                    if meta.get("automatic") else
                                    f"The Stripe report for {meta['period']} is in: complete the draft with the bank statement and ledger.")
            if sch["daily_due"]:
                new = daily_check(store, tid, today, fetch)
                store.mark_schedule(tid, daily_date=today.isoformat())
                done["checks"].append((tid, len(new)))
                messages += [a["message"] for a in new]
            done["emails"] += notify(store, tid, messages)
        except Exception as e:  # noqa: BLE001 - one tenant's failure must not stop the others
            done["errors"].append((tid, str(e)))
            store.log(tid, None, "schedule_failed", {"error": str(e)}, ok=False)
    return done


def start_scheduler(store, interval_seconds: int = 600) -> threading.Thread:
    def loop():
        while True:
            at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            try:
                done = tick(store)
                store.scheduler_status = {"last_tick": at, "drafts": len(done["drafts"]), "checks": len(done["checks"]),
                                          "errors": len(done["errors"]), "emails": done["emails"]}
                if done["errors"]:
                    print(f"scheduler: {done['errors']}", flush=True)
            except Exception as e:  # noqa: BLE001
                store.scheduler_status = {"last_tick": at, "error": str(e)[:200]}
                print(f"scheduler: {e}", flush=True)
            time.sleep(interval_seconds)
    t = threading.Thread(target=loop, name="payrecon-scheduler", daemon=True)
    t.start()
    return t
