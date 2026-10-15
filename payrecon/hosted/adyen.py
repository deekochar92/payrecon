"""Adyen connector (Linear LEA-60): the settlement details report per batch, downloaded with a report user.

Adyen writes one `settlement_detail_report_batch_<n>.csv` per payout batch to the Customer Area; a *report
download user* (ws user with the "Merchant Report Download" role, user name `report@Company.<CompanyAccount>`)
fetches it over HTTPS with basic auth:

    https://ca-{test|live}.adyen.com/reports/download/MerchantAccount/<MerchantAccount>/settlement_detail_report_batch_<n>.csv

There is no listing endpoint: batch numbers are sequential, so the connector walks from the last batch it saw
(or the first one the user gives) upward until Adyen answers 404, keeps every batch with a row in the period,
and hands the engine one CSV (header once). The parser is the one the uploaded report goes through.
Built against Adyen's published sample and documentation; the first download from a test account is the
acceptance test (and verifies the Refunded and MerchantPayout rows the parser only knows from the docs).
"""
from __future__ import annotations

import base64
import csv
import io
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

HOSTS = {"test": "https://ca-test.adyen.com", "live": "https://ca-live.adyen.com"}
MAX_BATCHES = 120


class AdyenError(RuntimeError):
    pass


def report_url(env: str, merchant_account: str, batch: int) -> str:
    return (f"{HOSTS[env]}/reports/download/MerchantAccount/{urllib.parse.quote(merchant_account)}/"
            f"settlement_detail_report_batch_{batch}.csv")


def download(env: str, merchant_account: str, batch: int, username: str, password: str) -> bytes | None:
    """The batch's CSV, or None when Adyen has no such batch (404). Other failures raise."""
    req = urllib.request.Request(report_url(env, merchant_account, batch))
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 401:
            raise AdyenError("Adyen did not accept the user name and password (HTTP 401). The user name is the full "
                             "report_…@Company.… name; the password is the Basic auth password generated on that credential's "
                             "page in the Customer Area (Developers > API credentials > the report user > Basic auth), not your "
                             "Customer Area login" + _said(e)) from None
        if e.code == 403:
            raise AdyenError(f"Adyen accepted the login but will not hand out this report (HTTP 403): the user needs the "
                             f"Merchant Report Download role and access to merchant account {merchant_account} (the credential's "
                             f"accounts), and the settlement details report has to be generated for that account "
                             f"(Customer Area > Reports)" + _said(e)) from None
        raise AdyenError(f"Adyen report download failed: HTTP {e.code}{_said(e)}") from None
    except urllib.error.URLError as e:
        raise AdyenError(f"cannot reach Adyen: {e.reason}") from None


def _said(e: urllib.error.HTTPError) -> str:
    """Adyen's own words, when the error body is short plain text (an HTML page says nothing useful)."""
    try:
        body = e.read(600).decode("utf-8", "replace").strip()
    except Exception:
        return ""
    if not body or body.lstrip().startswith("<"):
        return ""
    return f"; Adyen said: {body[:300]}"


def batch_dates(data: bytes) -> tuple[date, date] | None:
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    ds = sorted(date.fromisoformat(r["Creation Date"][:10]) for r in rows if (r.get("Creation Date") or "")[:10])
    return (ds[0], ds[-1]) if ds else None


def merge(parts: list[bytes]) -> bytes:
    """One CSV with the header once (the batches share the column layout)."""
    out, header = [], None
    for p in parts:
        text = p.decode("utf-8-sig")
        lines = text.splitlines()
        if not lines:
            continue
        if header is None:
            header = lines[0]
            out.append(header)
        out += [l for l in lines[1:] if l.strip()]
    return ("\n".join(out) + "\n").encode("utf-8")


def fetch_period(creds: dict, settings: dict, start: date, end: date, fetch=None) -> tuple[bytes, dict]:
    """Every batch with a row in [start, end], from `settings['next_batch']` upward until a 404.
    Returns (csv, new settings) with next_batch advanced past the batches that end before `start`."""
    fetch = fetch or download
    env, ma = settings["environment"], settings["merchant_account"]
    batch = int(settings.get("next_batch") or settings.get("first_batch") or 1)
    parts, new_next, seen, last_seen = [], batch, 0, None
    for _ in range(MAX_BATCHES):
        data = fetch(env, ma, batch, creds["username"], creds["password"])
        if data is None:
            break
        seen, last_seen = seen + 1, batch
        span = batch_dates(data)
        if span and span[1] < start:
            new_next = batch + 1                   # entirely before the period: never needed again
        elif span and span[0] > end:
            break                                  # batches are chronological: the rest is later
        elif span:
            parts.append(data)
        batch += 1
    if not seen:
        raise AdyenError(f"no settlement report at batch {settings.get('next_batch') or settings.get('first_batch') or 1}: "
                         f"check the merchant account and the first batch number")
    if not parts:
        raise AdyenError(f"no Adyen batch has rows between {start} and {end}")
    return merge(parts), {**settings, "next_batch": new_next, "last_seen_batch": last_seen}


def check(creds: dict, settings: dict, fetch=None) -> dict:
    """The first batch must download; returns what is stored next to the credentials (never the password)."""
    fetch = fetch or download
    first = int(settings.get("first_batch") or 1)
    data = fetch(settings["environment"], settings["merchant_account"], first, creds["username"], creds["password"])
    if data is None:
        raise AdyenError(f"batch {first} does not exist for merchant account {settings['merchant_account']}")
    span = batch_dates(data)
    return {**settings, "first_batch": first, "next_batch": first,
            "first_batch_dates": [span[0].isoformat(), span[1].isoformat()] if span else None}
