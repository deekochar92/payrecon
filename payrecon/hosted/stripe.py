"""Stripe connector (roadmap 6.2): the itemized payout reconciliation report through the Reporting API.

The tenant stores a *restricted* key with "Reporting > Financial Reports: write" (permission
`report_runs_and_report_types_write`; the Dashboard's "Data > Reports" row is Sigma and is not it) plus
"Files: read" (`file_read`): the finished report is fetched from files.stripe.com (found on the first live pull, 2026-10-11).
The report lists every balance transaction under the payout that carried it, which is exactly what the
engine reconciles against the bank statement. Interval: the period's first day to the data-pulled date,
clamped to what Stripe has made available.
"""
from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

API = "https://api.stripe.com/v1"
REPORT_TYPE = "payout_reconciliation.itemized.7"
COLUMNS = ["automatic_payout_id", "automatic_payout_effective_at", "available_on", "balance_transaction_id",
           "charge_id", "created", "currency", "customer_facing_amount", "customer_facing_currency",
           "description", "fee", "gross", "net", "payment_metadata[order_id]", "reporting_category",
           "source_id", "trace_id", "trace_id_status"]


class StripeError(RuntimeError):
    pass


def _flatten(params: dict, prefix: str = "") -> list[tuple[str, str]]:
    out = []
    for k, v in params.items():
        key = f"{prefix}[{k}]" if prefix else k
        if isinstance(v, dict):
            out += _flatten(v, key)
        elif isinstance(v, list):
            for i, x in enumerate(v):
                out.append((f"{key}[{i}]", str(x)))
        elif v is not None:
            out.append((key, str(v)))
    return out


def _call(key: str, method: str, path: str, params: dict | None = None, raw: bool = False, idem: str | None = None):
    data = urllib.parse.urlencode(_flatten(params or {})).encode() if method == "POST" else None
    url = path if path.startswith("http") else f"{API}{path}"
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{key}:".encode()).decode())
    if idem:
        req.add_header("Idempotency-Key", idem)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read()
            return body if raw else json.loads(body)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            msg = json.loads(body)["error"].get("message", body)
        except (ValueError, KeyError):
            msg = body
        raise StripeError(f"HTTP {e.code}: {msg}") from None
    except urllib.error.URLError as e:
        raise StripeError(f"cannot reach Stripe: {e.reason}") from None


def check_key(key: str) -> dict:
    """Confirms the key can use the report type; returns what we store next to it (never the key itself)."""
    rt = _call(key, "GET", f"/reporting/report_types/{REPORT_TYPE}")
    return {"mode": "live" if "_live_" in key else "test", "report_type": rt["id"],
            "data_available_end": rt.get("data_available_end")}


def _epoch(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def fetch_report(key: str, start: date, end: date, wait_seconds: int = 240) -> bytes:
    return fetch_report_info(key, start, end, wait_seconds)[0]


def fetch_report_info(key: str, start: date, end: date, wait_seconds: int = 240) -> tuple[bytes, dict]:
    """The report CSV plus what it covered: the interval Stripe actually ran (its data availability caps the end),
    the date Stripe had data up to, and the number of rows. A month asked for before Stripe's data has caught up
    comes back short or empty, and the caller shows that instead of a silent zero."""
    rt = _call(key, "GET", f"/reporting/report_types/{REPORT_TYPE}")
    avail_start, avail_end = rt.get("data_available_start", 0), rt.get("data_available_end", _epoch(end))
    s, e = max(_epoch(start), avail_start), min(_epoch(end), avail_end)
    if e <= s:
        raise StripeError(f"Stripe has no report data for this interval yet (available up to "
                          f"{datetime.fromtimestamp(avail_end, timezone.utc):%Y-%m-%d})")
    rr = _call(key, "POST", "/reporting/report_runs",
               {"report_type": REPORT_TYPE, "parameters": {"interval_start": s, "interval_end": e, "columns": COLUMNS}})
    waited = 0
    while rr.get("status") == "pending" and waited < wait_seconds:
        time.sleep(3)
        waited += 3
        rr = _call(key, "GET", f"/reporting/report_runs/{rr['id']}")
    if rr.get("status") != "succeeded":
        raise StripeError(f"report run {rr.get('id')} is {rr.get('status')}: {rr.get('error') or 'try again in a minute'}")
    data = _call(key, "GET", rr["result"]["url"], raw=True)
    rows = max(0, len(data.decode("utf-8", "replace").splitlines()) - 1)
    info = {"interval_start": datetime.fromtimestamp(s, timezone.utc).date().isoformat(),
            "interval_end": datetime.fromtimestamp(e, timezone.utc).date().isoformat(),
            "available_to": datetime.fromtimestamp(avail_end, timezone.utc).date().isoformat(),
            "capped": e < _epoch(end), "rows": rows}
    return data, info


def coverage_note(info: dict, period: str) -> str:
    """One sentence for the run page about what the Stripe report covered."""
    s, e = date.fromisoformat(info["interval_start"]), date.fromisoformat(info["interval_end"])
    note = f"Stripe's report for {period} covered {s:%-d %b} to {e:%-d %b %Y} and had {info['rows']} row(s)."
    if info.get("capped"):
        note += (f" Stripe had report data up to {date.fromisoformat(info['available_to']):%-d %b %Y} at the time: payouts after "
                 f"that date are not in this run; run the month again once Stripe's data has caught up.")
    return note
