#!/usr/bin/env python3
"""Seed a Stripe TEST account with the payments, refunds and a dispute that roadmap step 1.4 needs, so the
owner can download a real itemized payout reconciliation report and we can fix parse_stripe against it.

    export STRIPE_SECRET_KEY=sk_test_...        # test key only; the script refuses live keys
    python scripts/stripe_seed.py                # run once a day for three days (each run = one daily payout)
    python scripts/stripe_seed.py --dry-run      # show the plan, create nothing
    python scripts/stripe_seed.py --report       # afterwards: try the Reporting API, else Dashboard steps

Each daily run creates ~10 card payments (about 1 in 5 in GBP, settled in EUR), refunds one or two payments
from earlier runs (one partial) and, on the first run, one charge that Stripe immediately disputes. Every
object carries metadata order_id=ORD-... and payrecon_seed=1. Requests use idempotency keys derived from
the run label (today's date in Europe/Amsterdam by default), so re-running the same day creates nothing twice;
refund keys also name the payment they refund, so a re-run that finds new refund targets is safe.

The hosted app's Settings page offers the same seeding for a test-mode Stripe connection (payrecon/hosted/seed.py,
same plan and idempotency keys), for an owner who cannot run this script on a machine of their own.

Stdlib only. Stripe's test payment-method tokens are used, never card numbers:
  pm_card_bypassPending   funds go straight to the available balance, so the next automatic payout takes them
  pm_card_createDispute   the charge succeeds and is disputed as fraudulent right away
"""
from __future__ import annotations

import argparse
import base64
import calendar
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.stripe.com/v1"
REPORT_COLUMNS = ["automatic_payout_id", "automatic_payout_effective_at", "available_on", "balance_transaction_id",
                  "charge_id", "created", "currency", "customer_facing_amount", "customer_facing_currency",
                  "description", "fee", "gross", "net", "payment_metadata[order_id]", "reporting_category",
                  "source_id", "trace_id", "trace_id_status"]


# ---------------------------------------------------------------- plan (pure, testable)
def run_label(now: datetime | None = None) -> str:
    """The owner's calendar day (Europe/Amsterdam), not the runner's UTC day: a run at 00:20 local is a new day."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(ZoneInfo("Europe/Amsterdam")).date().isoformat()


def report_interval(now_epoch: int, data_available_start: int, data_available_end: int,
                    days_back: int = 45) -> tuple[int, int]:
    """[start, end] for the report run: the last `days_back` days, clamped to what Stripe has data for."""
    end = min(now_epoch, data_available_end)
    start = max(end - days_back * 86400, data_available_start)
    return start, end


def refund_key(label: str, payment_intent: str, full: bool) -> str:
    return f"payrecon-{label}-re-{payment_intent}-{'full' if full else 'part'}"


def plan(label: str, n_payments: int = 10, gbp_every: int = 5, dispute: bool = False) -> list[dict]:
    """Deterministic list of payments for one run. Amounts in cents; order ids carry the run label."""
    rng = random.Random(label)
    digits = "".join(ch for ch in label if ch.isdigit()) or "0"
    out = []
    for i in range(1, n_payments + 1):
        gbp = i % gbp_every == 0
        out.append({"order_id": f"ORD-{digits}{i:02d}", "currency": "gbp" if gbp else "eur",
                    "amount": rng.randint(800, 25000), "payment_method": "pm_card_bypassPending",
                    "description": f"Order ORD-{digits}{i:02d}"})
    if dispute:
        out.append({"order_id": f"ORD-{digits}99", "currency": "eur", "amount": rng.randint(3000, 9000),
                    "payment_method": "pm_card_createDispute", "description": f"Order ORD-{digits}99 (disputed)"})
    return out


def flatten(params: dict, prefix: str = "") -> list[tuple[str, str]]:
    """{'metadata': {'a': 1}, 'x': [1, 2]} -> [('metadata[a]', '1'), ('x[0]', '1'), ('x[1]', '2')]"""
    out: list[tuple[str, str]] = []
    for k, v in params.items():
        key = f"{prefix}[{k}]" if prefix else str(k)
        if isinstance(v, dict):
            out += flatten(v, key)
        elif isinstance(v, (list, tuple)):
            for i, item in enumerate(v):
                out += flatten({i: item}, key) if isinstance(item, dict) else [(f"{key}[{i}]", str(item))]
        elif isinstance(v, bool):
            out.append((key, "true" if v else "false"))
        elif v is not None:
            out.append((key, str(v)))
    return out


def money(cents: int, cur: str) -> str:
    return f"{Decimal(cents) / 100:.2f} {cur.upper()}"


# ---------------------------------------------------------------- Stripe client
class Stripe:
    def __init__(self, key: str, dry_run: bool = False):
        if not (key.startswith("sk_test_") or key.startswith("rk_test_")):
            sys.exit("STRIPE_SECRET_KEY must be a TEST key (sk_test_...). Refusing to run against live mode.")
        self._auth = "Basic " + base64.b64encode(f"{key}:".encode()).decode()
        self.dry_run = dry_run

    def call(self, method: str, path: str, params: dict | None = None, idem: str | None = None) -> dict:
        data = urllib.parse.urlencode(flatten(params or {})).encode() if method == "POST" else None
        url = f"{API}{path}" + (f"?{urllib.parse.urlencode(flatten(params or {}))}" if method == "GET" and params else "")
        if self.dry_run:
            print(f"  DRY {method} {path} {dict(flatten(params or {}))}")
            return {"id": f"dry_{abs(hash((path, idem))) % 10**8}", "object": "dry", "data": [],
                    "default_currency": "eur", "settings": {"payouts": {"schedule": {"interval": "daily"}}}}
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", self._auth)
        if idem:
            req.add_header("Idempotency-Key", idem)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:          # before URLError: HTTPError is a subclass of it
            body = e.read().decode(errors="replace")
            try:
                msg = json.loads(body)["error"].get("message", body)
            except (ValueError, KeyError):
                msg = body
            raise StripeError(f"{method} {path} -> HTTP {e.code}: {msg}") from None
        except urllib.error.URLError as e:
            raise StripeError(f"cannot reach api.stripe.com: {e.reason}") from None

    def download(self, url: str) -> bytes:
        """Fetch a finished report file (files.stripe.com); the same key authenticates."""
        if self.dry_run:
            return b""
        req = urllib.request.Request(url)
        req.add_header("Authorization", self._auth)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            raise StripeError(f"GET {url} -> HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise StripeError(f"cannot download {url}: {e.reason}") from None


class StripeError(RuntimeError):
    pass


# ---------------------------------------------------------------- steps
def preflight(s: Stripe, fix_schedule: bool) -> dict:
    acct = s.call("GET", "/account")
    cur = (acct.get("default_currency") or "").upper()
    sched = (acct.get("settings") or {}).get("payouts", {}).get("schedule", {})
    ext = [(x.get("currency") or "").upper() for x in (acct.get("external_accounts") or {}).get("data", [])]
    print(f"Account {acct.get('id')} ({acct.get('country')}), default currency {cur}, "
          f"payout schedule {sched.get('interval')} (delay {sched.get('delay_days')} days), "
          f"bank accounts: {ext or 'not visible with this key'}")
    if cur != "EUR":
        print("  WARNING: default currency is not EUR; GBP charges will not convert the way the engine expects.")
    if any(c and c != "EUR" for c in ext):
        print("  WARNING: a non-EUR bank account exists; charges in that currency settle separately, not in EUR.")
    if sched.get("interval") != "daily":
        fixed = False
        if fix_schedule:
            try:   # works for Connect accounts; a standard account's own key gets a 400 here
                s.call("POST", "/account", {"settings": {"payouts": {"schedule": {"interval": "daily"}}}})
                fixed = True
                print("  Payout schedule set to daily automatic.")
            except StripeError as e:
                print(f"  Could not change the payout schedule via the API ({e}).")
        if not fixed:
            print("  WARNING: payout schedule is not daily automatic, and payout reconciliation reports only\n"
                  "  cover automatic payouts. Change it in the Dashboard with the test-mode toggle ON:\n"
                  "  Settings > Business > Bank accounts and currencies (or Payouts) > Payout schedule >\n"
                  "  Automatic, every day. The payments created now stay in the available balance and go\n"
                  "  out with the first automatic payout after the change.")
    return acct


def earlier_payments(s: Stripe) -> list[dict]:
    """Seeded, refundable payments from previous runs (newest first)."""
    res = s.call("GET", "/payment_intents", {"limit": 100})
    out = []
    for pi in res.get("data", []):
        md = pi.get("metadata") or {}
        if md.get("payrecon_seed") == "1" and pi.get("status") == "succeeded" and md.get("refunded") != "1" \
                and md.get("disputed") != "1":
            out.append(pi)
    return out


def run(s: Stripe, label: str, n: int, out_dir: Path, first_run: bool | None) -> None:
    earlier = earlier_payments(s) if not s.dry_run else []
    if first_run is None:
        first_run = not earlier
    payments = plan(label, n, dispute=first_run)
    print(f"\nRun {label}: {len(payments)} payments ({sum(p['currency'] == 'gbp' for p in payments)} in GBP"
          f"{', 1 disputed' if first_run else ''}), refunds against {min(2, len(earlier)) or 'this run'} earlier payment(s)")
    created = {"label": label, "payments": [], "refunds": [], "dispute": None}
    for i, p in enumerate(payments, start=1):
        pi = s.call("POST", "/payment_intents", {
            "amount": p["amount"], "currency": p["currency"], "confirm": True, "payment_method": p["payment_method"],
            "payment_method_types": ["card"], "description": p["description"],
            "metadata": {"order_id": p["order_id"], "payrecon_seed": "1", "run": label,
                         "disputed": "1" if p["payment_method"] == "pm_card_createDispute" else None},
        }, idem=f"payrecon-{label}-pi-{i}")
        print(f"  {p['order_id']:<14} {money(p['amount'], p['currency']):>14}  {pi['id']}")
        rec = {"order_id": p["order_id"], "amount": p["amount"], "currency": p["currency"], "payment_intent": pi["id"]}
        if p["payment_method"] == "pm_card_createDispute":
            created["dispute"] = rec
        else:
            created["payments"].append(rec)

    # refunds: previous runs first (so the refund lands in a later payout than its sale), else this run's own
    targets = earlier[:2] if earlier else []
    if not targets and not s.dry_run:
        own = [c for c in created["payments"] if c["currency"] == "eur"][:1]
        targets = [s.call("GET", f"/payment_intents/{c['payment_intent']}") for c in own]
    for j, pi in enumerate(targets, start=1):
        full = j == 1
        amount = pi["amount"] if full else max(100, pi["amount"] // 3)
        rf = s.call("POST", "/refunds", {"payment_intent": pi["id"], "amount": amount,
                                         "metadata": {"order_id": pi["metadata"]["order_id"], "payrecon_seed": "1",
                                                      "partial": None if full else "1"}},
                    idem=refund_key(label, pi["id"], full))
        s.call("POST", f"/payment_intents/{pi['id']}", {"metadata": {"refunded": "1"}},
               idem=f"payrecon-{label}-flag-{pi['id']}")
        print(f"  refund {'full   ' if full else 'partial'} {pi['metadata']['order_id']:<14} "
              f"{money(amount, pi['currency']):>14}  {rf['id']}")
        created["refunds"].append({"order_id": pi["metadata"]["order_id"], "amount": amount,
                                   "currency": pi["currency"], "refund": rf["id"], "partial": not full})

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"stripe_seed_{label}.json"
    path.write_text(json.dumps(created, indent=2))
    print(f"\nWrote {path} (ids and order numbers; keep it, it is the ground truth for the fixture test).")


REPORT_TYPE = "payout_reconciliation.itemized.7"


def report(s: Stripe, out_dir: Path, label: str, run_id: str | None = None, wait_seconds: int = 300) -> Path | None:
    """Create a report run (or reuse `run_id`), wait for it, download the CSV into out_dir.

    Returns the file path, or None when the Reporting API is refused (then the Dashboard steps are printed)."""
    try:
        if run_id is None:
            rt = s.call("GET", f"/reporting/report_types/{REPORT_TYPE}")
            now = int(time.time())
            start, end = report_interval(now, rt.get("data_available_start", 0), rt.get("data_available_end", now))
            rr = s.call("POST", "/reporting/report_runs", {
                "report_type": REPORT_TYPE,
                "parameters": {"interval_start": start, "interval_end": end, "columns": REPORT_COLUMNS}})
            print(f"Report run {rr['id']} created for {date.fromtimestamp(start)} .. {date.fromtimestamp(end)} "
                  f"(data available up to {date.fromtimestamp(rt.get('data_available_end', now))}).")
        else:
            rr = s.call("GET", f"/reporting/report_runs/{run_id}")
        waited = 0
        while rr.get("status") == "pending" and waited < wait_seconds and not s.dry_run:
            time.sleep(5)
            waited += 5
            rr = s.call("GET", f"/reporting/report_runs/{rr['id']}")
        if rr.get("status") != "succeeded":
            print(f"Report run {rr['id']} status {rr.get('status')}"
                  f"{': ' + rr['error'] if rr.get('error') else ''}; run `--fetch {rr['id']}` later.")
            return None
        body = s.download(rr["result"]["url"])
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"stripe_{REPORT_TYPE.replace('.', '_')}_{label}.csv"
        path.write_bytes(body)
        rows = body.decode("utf-8-sig").splitlines()
        print(f"Wrote {path}: {max(len(rows) - 1, 0)} data rows; columns: {rows[0] if rows else '(empty)'}")
        if len(rows) <= 1:
            print("No rows yet: this report lists balance transactions by the payout that paid them out, and the "
                  "sandbox's first payouts leave three business days after the first charges. Run `report` again "
                  "a few days after the third seed day.")
        return path
    except StripeError as e:
        print(f"Reporting API refused in test mode: {e}\n")
        dashboard()
        return None


def dashboard() -> None:
    print("Download the report from the Dashboard instead (test mode toggle ON):\n"
          "  Reports > Payout reconciliation > 'Itemized payout reconciliation' > pick the date range that\n"
          "  covers the seeded payouts > Columns: add\n    " + ", ".join(REPORT_COLUMNS) +
          "\n  > Download CSV, then save it as tests/fixtures/stripe_test_mode_itemized.csv together with the\n"
          "  stripe_seed_*.json files, and hand it to the next Claude Code session (roadmap 1.5, Stripe).")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--label", default=run_label(), help="run label / idempotency scope (default: today in Europe/Amsterdam)")
    ap.add_argument("--payments", type=int, default=10, help="payments per run (default 10)")
    ap.add_argument("--first-run", action="store_true", help="force the disputed charge (default: when no earlier seed exists)")
    ap.add_argument("--fix-schedule", action="store_true", default=True, help="set the test payout schedule to daily if needed (default)")
    ap.add_argument("--no-fix-schedule", dest="fix_schedule", action="store_false")
    ap.add_argument("--out", default="stripe_seed_out", help="folder for the ground-truth json files")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and the calls; create nothing")
    ap.add_argument("--report", action="store_true", help="run the itemized payout report via the Reporting API, wait, download it to --out (or print Dashboard steps)")
    ap.add_argument("--fetch", metavar="RUN_ID", help="download an existing report run (frr_...) instead of creating one")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    a = ap.parse_args(argv)

    key = os.environ.get("STRIPE_SECRET_KEY", "")
    if not key:
        sys.exit("Set STRIPE_SECRET_KEY to your Stripe TEST secret key (sk_test_...).")
    s = Stripe(key, dry_run=a.dry_run)
    if a.report or a.fetch:
        return 0 if report(s, Path(a.out), a.label, run_id=a.fetch) or a.dry_run else 2
    try:
        preflight(s, a.fix_schedule)
    except StripeError as e:
        sys.exit(f"Stripe error: {e}")
    if not a.yes and not a.dry_run:
        if input("Create the test data above on this account? [y/N] ").strip().lower() != "y":
            return 1
    try:
        run(s, a.label, a.payments, Path(a.out), True if a.first_run else None)
    except StripeError as e:
        sys.exit(f"Stripe error: {e}")
    print("\nNext: run this again tomorrow and the day after (three daily payouts), then `--report`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
