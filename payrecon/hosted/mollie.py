"""Mollie connector (Linear LEA-59): the Settlements API with the account's live key.

Mollie settles the balance to the bank account on a schedule (daily, weekly or monthly); each settlement lists
the payments, refunds and chargebacks it carried and, under `periods`, the costs Mollie charged. Settlements
exist in live mode only (business-operations endpoints have no test mode), so a test key is refused at the
door. The key is stored encrypted under the tenant's key and used for reads only.

    GET /v2/settlements?limit=250                   newest first; open and pending ones have no settledAt
    GET /v2/settlements/{id}/payments|refunds|chargebacks   paginated through _links.next

The connector picks the settlements paid out inside the period and hands the engine one JSON document in
the layout `parse_mollie` reads (`{"settlements": [...]}` with `_embedded` lists), the same as the fixture
from Mollie's documentation. Built against that documentation; the first pull from the owner's account is
the acceptance test.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

API = "https://api.mollie.com/v2"
PAGE = 250


class MollieError(RuntimeError):
    pass


def _call(key: str, path: str, params: dict | None = None) -> dict:
    url = path if path.startswith("http") else f"{API}{path}"
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            j = json.loads(body)
            msg = j.get("detail") or j.get("title") or body
        except ValueError:
            msg = body
        raise MollieError(f"HTTP {e.code}: {msg}") from None
    except urllib.error.URLError as e:
        raise MollieError(f"cannot reach Mollie: {e.reason}") from None


def _pages(key: str, path: str, kind: str) -> list[dict]:
    """Every item of a paginated list endpoint (`_embedded[kind]`, `_links.next`)."""
    out, url, params = [], path, {"limit": PAGE}
    while url:
        page = _call(key, url, params)
        out += (page.get("_embedded") or {}).get(kind, [])
        nxt = (page.get("_links") or {}).get("next") or {}
        url, params = nxt.get("href"), None
    return out


def settled_on(s: dict) -> date | None:
    stamp = s.get("settledAt") or ""
    return date.fromisoformat(stamp[:10]) if stamp[:10] else None


def check_key(key: str) -> dict:
    """The key must be a live key that can list settlements; returns what is stored next to it (never the key)."""
    if not key.startswith(("live_", "access_")):
        raise MollieError("settlements exist in live mode only: use the live API key (live_…), not a test key")
    page = _call(key, "/settlements", {"limit": 1})
    latest = ((page.get("_embedded") or {}).get("settlements") or [None])[0]
    return {"mode": "live", "settlements": page.get("count", 0),
            "latest_settlement": {"reference": latest.get("reference"), "settled_at": latest.get("settledAt")} if latest else None}


def settlements_in(key: str, start: date, end: date) -> tuple[list[dict], date | None]:
    """Settlements paid out in [start, end] (newest first as Mollie lists them), and the newest settled date seen."""
    chosen, newest, url, params = [], None, "/settlements", {"limit": PAGE}
    while url:
        page = _call(key, url, params)
        for s in (page.get("_embedded") or {}).get("settlements", []):
            d = settled_on(s)
            if d is None:                                   # open or pending: not paid out yet
                continue
            newest = max(newest, d) if newest else d
            if d < start:
                return chosen, newest                        # older than the period: the list is newest first
            if d <= end:
                chosen.append(s)
        nxt = (page.get("_links") or {}).get("next") or {}
        url, params = nxt.get("href"), None
    return chosen, newest


def fetch_period(key: str, start: date, end: date, period: str = "") -> bytes:
    """One JSON document in the parser's layout with every settlement paid out in the period."""
    chosen, newest = settlements_in(key, start, end)
    if not chosen:
        hint = f"the newest settlement was paid out on {newest.isoformat()}" if newest else "this account has no settlements yet"
        raise MollieError(f"no Mollie settlement was paid out in {period or f'{start} to {end}'} ({hint})")
    out = []
    for s in chosen:
        sid = s["id"]
        doc = {k: v for k, v in s.items() if k != "_links"}
        doc["_embedded"] = {kind: [{k: v for k, v in item.items() if k != "_links"}
                                   for item in _pages(key, f"/settlements/{sid}/{kind}", kind)]
                            for kind in ("payments", "refunds", "chargebacks")}
        out.append(doc)
    return json.dumps({"settlements": out}, indent=1).encode("utf-8")
