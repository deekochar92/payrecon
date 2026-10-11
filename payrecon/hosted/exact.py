"""Exact Online connector (roadmap 6.3, Linear LEA-58): OAuth2 and reading the ledger through the REST API.

What it does
- "Connect Exact Online": authorisation-code flow against start.exactonline.<country>; tokens (access 10 min,
  refresh single-use) are stored encrypted per tenant and rotated on every refresh.
- division picker: the administrations the user can see; the current one is the default.
- chart of accounts: `financial/GLAccounts`, cached in the connector settings to pre-fill the settings page.
- write-back (Linear LEA-69): a confirmed proposed entry is posted as one `generaljournalentry/GeneralJournalEntries`
  in the memorial journal, lines by GL account guid, the break id in every line's Notes. Exact answers with
  EntryID and EntryNumber, which the workspace records per break so nothing is ever booked twice.
- ledger for a period: transaction lines on the clearing accounts in the period, then the *whole* entries
  those lines belong to (the engine categorises a clearing line by its offset lines), plus one synthetic
  opening line per clearing account from `financial/ReportingBalance`. Written in the OData shape
  `{"d": {"results": [...]}}` that `parse_exact_transactionlines` already reads, so a connected ledger goes
  through exactly the same loader, engine and tests as an exported one.

Endpoints follow Exact's API reference (bulk TransactionLines pages at 1000 rows, 60 calls/minute). The
first call against a real administration is the acceptance test; recorded shapes back the unit tests.
"""
from __future__ import annotations

import base64
import calendar
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

COUNTRIES = {"nl": "https://start.exactonline.nl", "be": "https://start.exactonline.be",
             "de": "https://start.exactonline.de", "uk": "https://start.exactonline.co.uk",
             "fr": "https://start.exactonline.fr", "es": "https://start.exactonline.es",
             "us": "https://start.exactonline.com"}
PAGE = 1000
LINE_FIELDS = ("ID,EntryID,EntryNumber,LineNumber,Date,FinancialYear,FinancialPeriod,JournalCode,"
               "JournalDescription,Type,GLAccountCode,GLAccountDescription,AmountDC,AmountFC,Currency,"
               "Description,YourRef,Status")


class ExactError(RuntimeError):
    pass


def config() -> dict:
    """Client registration from the environment; the secret never lives in the repo or the database."""
    return {"client_id": os.environ.get("EXACT_CLIENT_ID", ""), "client_secret": os.environ.get("EXACT_CLIENT_SECRET", ""),
            "base": COUNTRIES.get(os.environ.get("EXACT_COUNTRY", "nl"), COUNTRIES["nl"])}


def configured() -> bool:
    c = config()
    return bool(c["client_id"] and c["client_secret"])


# ---------------------------------------------------------------- OAuth
def auth_url(redirect_uri: str, state: str) -> str:
    c = config()
    q = urllib.parse.urlencode({"client_id": c["client_id"], "redirect_uri": redirect_uri,
                                "response_type": "code", "state": state, "force_login": "0"})
    return f"{c['base']}/api/oauth2/auth?{q}"


def _token_request(form: dict) -> dict:
    c = config()
    req = urllib.request.Request(f"{c['base']}/api/oauth2/token", data=urllib.parse.urlencode(form).encode(), method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            tok = json.load(resp)
    except urllib.error.HTTPError as e:
        raise ExactError(f"token request refused: HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from None
    except urllib.error.URLError as e:
        raise ExactError(f"cannot reach Exact Online: {e.reason}") from None
    return {"access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
            "expires_at": int(time.time()) + int(tok.get("expires_in", 600)) - 30}


def exchange_code(code: str, redirect_uri: str) -> dict:
    c = config()
    return _token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                           "client_id": c["client_id"], "client_secret": c["client_secret"]})


def refresh(tokens: dict) -> dict:
    c = config()
    return _token_request({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                           "client_id": c["client_id"], "client_secret": c["client_secret"]})


# ---------------------------------------------------------------- client
class Exact:
    """Thin OData client. `save(tokens)` is called after every refresh: Exact's refresh tokens are single-use,
    so a token that is not persisted immediately is a lost connection."""

    def __init__(self, tokens: dict, save, base: str | None = None):
        self.tokens, self.save, self.base = dict(tokens), save, base or config()["base"]

    def _ensure_token(self) -> str:
        if self.tokens.get("expires_at", 0) <= int(time.time()):
            self.tokens = refresh(self.tokens)
            self.save(self.tokens)
        return self.tokens["access_token"]

    def get(self, path: str, params: dict | None = None) -> list[dict]:
        """GET with pagination (`__next`). `path` is relative to /api/v1/, e.g. 'current/Me' or '{div}/financial/GLAccounts'."""
        url = f"{self.base}/api/v1/{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
        out: list[dict] = []
        for _ in range(500):                      # a hard stop against a broken __next loop
            req = urllib.request.Request(url)
            req.add_header("Authorization", f"Bearer {self._ensure_token()}")
            req.add_header("Accept", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    doc = json.load(resp)
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")[:300]
                if e.code == 429:
                    raise ExactError("Exact Online rate limit reached (60 calls per minute); try again in a minute") from None
                raise ExactError(f"GET {path}: HTTP {e.code}: {body}") from None
            except urllib.error.URLError as e:
                raise ExactError(f"cannot reach Exact Online: {e.reason}") from None
            d = doc.get("d", doc)
            results = d.get("results", d) if isinstance(d, dict) else d
            out += results if isinstance(results, list) else [results]
            url = d.get("__next") if isinstance(d, dict) else None
            if not url:
                break
        return out

    # ---- discovery
    def me(self) -> dict:
        return self.get("current/Me", {"$select": "CurrentDivision,FullName,Email,UserName"})[0]

    def divisions(self, current: int) -> list[dict]:
        rows = self.get(f"{current}/system/Divisions", {"$select": "Code,Description,Country,Currency,HID"})
        return [{"code": int(r["Code"]), "name": r.get("Description") or str(r["Code"]), "country": r.get("Country"),
                 "currency": r.get("Currency")} for r in rows]

    def gl_accounts(self, division: int) -> list[dict]:
        rows = self.get(f"{division}/financial/GLAccounts", {"$select": "ID,Code,Description,Type,TypeDescription"})
        return sorted(({"code": str(r["Code"]).strip(), "description": r.get("Description") or "", "id": r.get("ID"),
                        "type": r.get("TypeDescription") or str(r.get("Type") or "")} for r in rows), key=lambda a: a["code"])

    def post(self, path: str, body: dict) -> dict:
        url = f"{self.base}/api/v1/{path}"
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
        req.add_header("Authorization", f"Bearer {self._ensure_token()}")
        req.add_header("Accept", "application/json")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                doc = json.load(resp)
        except urllib.error.HTTPError as e:
            body_text = e.read().decode(errors="replace")
            try:
                msg = json.loads(body_text)["error"]["message"]["value"]
            except (ValueError, KeyError, TypeError):
                msg = body_text[:300]
            raise ExactError(f"POST {path}: HTTP {e.code}: {msg}") from None
        except urllib.error.URLError as e:
            raise ExactError(f"cannot reach Exact Online: {e.reason}") from None
        d = doc.get("d", doc)
        return d.get("results", d) if isinstance(d, dict) else d

    # ---- write-back (LEA-69)
    def book_entry(self, division: int, body: dict) -> dict:
        """POST one general journal entry; returns {"entry_id", "entry_number"}."""
        r = self.post(f"{division}/generaljournalentry/GeneralJournalEntries", body)
        if isinstance(r, list):
            r = r[0] if r else {}
        return {"entry_id": r.get("EntryID"), "entry_number": r.get("EntryNumber")}

    # ---- ledger
    def _lines(self, division: int, flt: str) -> list[dict]:
        return self.get(f"{division}/bulk/Financial/TransactionLines", {"$filter": flt, "$select": LINE_FIELDS, "$top": PAGE})

    def transaction_lines(self, division: int, accounts: list[str], start: date, end: date) -> list[dict]:
        """Every line of every entry that touches one of `accounts` in [start, end]."""
        acc = " or ".join(f"GLAccountCode eq '{a}'" for a in accounts)
        flt = f"({acc}) and Date ge datetime'{start:%Y-%m-%d}T00:00:00' and Date le datetime'{end:%Y-%m-%d}T23:59:59'"
        hits = self._lines(division, flt)
        entries = sorted({r["EntryID"] for r in hits})
        rows: list[dict] = []
        for i in range(0, len(entries), 25):      # the whole entries, 25 guids per filter
            chunk = " or ".join(f"EntryID eq guid'{e}'" for e in entries[i:i + 25])
            rows += self._lines(division, chunk)
        seen, out = set(), []
        for r in rows:
            if r["ID"] not in seen:
                seen.add(r["ID"])
                out.append(r)
        return out

    def opening_balance(self, division: int, account: str, start: date) -> float:
        """Balance of `account` before `start`, from financial/ReportingBalance (one row per period)."""
        y, m = start.year, start.month
        flt = (f"GLAccountCode eq '{account}' and (ReportingYear lt {y} or (ReportingYear eq {y} and ReportingPeriod lt {m}))")
        rows = self.get(f"{division}/financial/ReportingBalance", {"$filter": flt, "$select": "Amount,ReportingYear,ReportingPeriod"})
        return round(sum(float(r.get("Amount") or 0) for r in rows), 2)


def ledger_json(client: Exact, division: int, accounts: list[str], start: date, end: date) -> bytes:
    """The period's ledger in the OData shape the parser reads, with one synthetic opening line per account."""
    rows = client.transaction_lines(division, accounts, start, end)
    opening_day = start - timedelta(days=1)
    ms = calendar.timegm(opening_day.timetuple()) * 1000
    for i, a in enumerate(accounts, start=1):
        bal = client.opening_balance(division, a, start)
        rows.append({"ID": f"opening-{a}", "EntryID": f"opening-{a}", "EntryNumber": 0, "LineNumber": i,
                     "Date": f"/Date({ms})/", "Type": 10, "GLAccountCode": a, "GLAccountDescription": "Opening balance",
                     "AmountDC": bal, "AmountFC": bal, "Currency": "EUR", "Description": "Opening balance (ReportingBalance)",
                     "YourRef": None, "Status": 50, "Division": division})
    return json.dumps({"d": {"results": rows}}, indent=1).encode()


def journal_entry_body(entry, journal_code: str, break_id: str, gl_ids: dict[str, str], period_end: date) -> dict:
    """The GeneralJournalEntries payload for one ProposedEntry. Amounts: debit positive, credit negative
    (AmountFC, the sign convention of Exact's own AmountDC); every line carries the break id in Notes.
    Raises ExactError when a GL account of the entry is not in the administration's chart."""
    missing = sorted({l.account for l in entry.lines} - set(gl_ids))
    if missing:
        raise ExactError(f"GL account(s) {', '.join(missing)} do not exist in this administration: create them in Exact "
                         f"or change the account under Settings")
    d = entry.date or period_end
    lines = []
    for l in entry.lines:
        amount = l.debit - l.credit
        lines.append({"GLAccount": gl_ids[l.account], "AmountFC": float(amount), "Date": f"{d:%Y-%m-%d}T00:00:00",
                      "Description": (l.description or entry.description)[:60], "Notes": f"payrecon {break_id}"})
    return {"JournalCode": journal_code, "FinancialYear": d.year, "FinancialPeriod": d.month,
            "GeneralJournalEntryLines": lines}


def new_state() -> str:
    return secrets.token_urlsafe(24)
