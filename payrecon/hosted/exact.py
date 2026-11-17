"""Exact Online connector (roadmap 6.3, Linear LEA-58): OAuth2 and reading the ledger through the REST API.

What it does
- "Connect Exact Online": authorisation-code flow against start.exactonline.<country>; tokens (access 10 min,
  refresh single-use) are stored encrypted per tenant and rotated on every refresh.
- division picker: the administrations the user can see; the current one is the default.
- chart of accounts: `financial/GLAccounts`, cached in the connector settings to pre-fill the settings page.
- write-back (Linear LEA-69): a confirmed proposed entry is posted as one `generaljournalentry/GeneralJournalEntries`
  in the memorial journal, lines by GL account guid, the break id in every line's Notes. Exact answers with
  EntryID and EntryNumber, which the workspace records per break so nothing is ever booked twice.
- bank lines (Linear LEA-61, step 1): the period's `financialtransaction/BankEntryLines`, one bank movement per
  entry (the lines of one entry are the offsets of one statement line, so the bank-side amount is minus their
  sum), written as a minimal camt.053 so the existing bank parser, aliases and L1 matching apply unchanged.
  Assumptions to verify on the first real administration: AmountDC of an offset line is negative for money
  received; AccountName carries the relation (counterparty) when the line is booked on one, Description the
  statement text otherwise.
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
from collections import Counter
from decimal import Decimal

COUNTRIES = {"nl": "https://start.exactonline.nl", "be": "https://start.exactonline.be",
             "de": "https://start.exactonline.de", "uk": "https://start.exactonline.co.uk",
             "fr": "https://start.exactonline.fr", "es": "https://start.exactonline.es",
             "us": "https://start.exactonline.com"}
PAGE = 1000
LINE_FIELDS = ("ID,EntryID,EntryNumber,LineNumber,Date,FinancialYear,FinancialPeriod,JournalCode,"
               "JournalDescription,Type,GLAccountCode,GLAccountDescription,AmountDC,AmountFC,Currency,"
               "Description,YourRef,Notes,Status")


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
    now = int(time.time())
    return {"access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
            "expires_at": now + int(tok.get("expires_in", 600)) - 30, "issued_at": now}


def exchange_code(code: str, redirect_uri: str) -> dict:
    c = config()
    return _token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                           "client_id": c["client_id"], "client_secret": c["client_secret"]})


EXPIRED_TEXT = ("The Exact Online connection has expired: Exact ends a connection that has not been used for 30 days. "
                "Reconnect under Settings > Exact Online; the administration and the chart of accounts are kept.")
KEEPALIVE_AFTER = 7 * 86400          # refresh a connection nobody used for a week; Exact's refresh token lives 30 days


class ExactExpired(ExactError):
    """The refresh token is no longer accepted: only a person logging in at Exact again brings the connection back."""


def refresh(tokens: dict) -> dict:
    c = config()
    try:
        return _token_request({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                               "client_id": c["client_id"], "client_secret": c["client_secret"]})
    except ExactError as e:
        text = str(e).lower()
        if "http 400" in text and ("refresh token" in text or "invalid_grant" in text):
            raise ExactExpired(EXPIRED_TEXT) from None
        raise


def issued_at(tokens: dict) -> int:
    """When the stored tokens were issued (tokens from before `issued_at` existed: ten minutes before they expire)."""
    return int(tokens.get("issued_at") or tokens.get("expires_at", 0) - 570)


# ---------------------------------------------------------------- client
class Exact:
    """Thin OData client. `save(tokens)` is called after every refresh: Exact's refresh tokens are single-use,
    so a token that is not persisted immediately is a lost connection."""

    def __init__(self, tokens: dict, save, base: str | None = None, on_expired=None):
        self.tokens, self.save, self.base, self.on_expired = dict(tokens), save, base or config()["base"], on_expired

    def renew(self) -> None:
        """A new token pair now, persisted at once. ExactExpired when Exact no longer accepts the refresh token."""
        try:
            self.tokens = refresh(self.tokens)
        except ExactExpired:
            if self.on_expired:
                self.on_expired()
            raise
        self.save(self.tokens)

    def _ensure_token(self) -> str:
        if self.tokens.get("expires_at", 0) <= int(time.time()):
            self.renew()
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
        rows = self.get(f"{current}/system/Divisions", {"$select": "Code,Description,Country,Currency"})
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
        return {"entry_id": r.get("EntryID"), "entry_number": r.get("EntryNumber"), "status": r.get("Status")}

    # ---- ledger
    def _lines(self, division: int, flt: str) -> list[dict]:
        return self.get(f"{division}/bulk/Financial/TransactionLines", {"$filter": flt, "$select": LINE_FIELDS, "$top": PAGE})

    def transaction_lines(self, division: int, accounts: list[str], start: date, end: date,
                          gl_ids: dict[str, str] | None = None) -> list[dict]:
        """Every line of every entry that touches one of `accounts` in [start, end]. Exact filters lines by the
        account's guid (GLAccount), not by code (learned on the first real call, 2026-10-11): with the chart of
        accounts loaded the filter uses the guids; without it the period's lines are fetched and filtered here."""
        period = f"Date ge datetime'{start:%Y-%m-%d}T00:00:00' and Date le datetime'{end:%Y-%m-%d}T23:59:59'"
        ids = [gl_ids[a] for a in accounts if gl_ids and gl_ids.get(a)]
        if gl_ids and len(ids) == len(accounts):
            acc = " or ".join(f"GLAccount eq guid'{i}'" for i in ids)
            hits = self._lines(division, f"({acc}) and {period}")
        else:
            wanted = set(accounts)
            hits = [r for r in self._lines(division, period) if str(r.get("GLAccountCode") or "").strip() in wanted]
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

    def opening_balance(self, division: int, account: str, start: date, gl_id: str | None = None) -> float:
        """Balance of `account` before `start`, from financial/ReportingBalance (one row per period). Filters by
        the account guid when known (as TransactionLines requires), else by code."""
        y, m = start.year, start.month
        who = f"GLAccount eq guid'{gl_id}'" if gl_id else f"GLAccountCode eq '{account}'"
        flt = f"{who} and (ReportingYear lt {y} or (ReportingYear eq {y} and ReportingPeriod lt {m}))"
        rows = self.get(f"{division}/financial/ReportingBalance", {"$filter": flt, "$select": "Amount,ReportingYear,ReportingPeriod"})
        return round(sum(float(r.get("Amount") or 0) for r in rows), 2)


BANK_FIELDS = "ID,EntryID,EntryNumber,LineNumber,Date,AmountDC,Description,AccountName,OurRef,GLAccountCode,Document"


def bank_entry_lines(client: Exact, division: int, start: date, end: date) -> list[dict]:
    flt = f"Date ge datetime'{start:%Y-%m-%d}T00:00:00' and Date le datetime'{end:%Y-%m-%d}T23:59:59'"
    return client.get(f"{division}/financialtransaction/BankEntryLines", {"$filter": flt, "$select": BANK_FIELDS, "$top": PAGE})


def latest_bank_entry_date(client: Exact, division: int) -> date | None:
    """The date of the newest bank entry line in the administration, so an empty month can say where the data ends."""
    rows = client.get(f"{division}/financialtransaction/BankEntryLines", {"$select": "Date", "$orderby": "Date desc", "$top": 1})
    return _odata_date(rows[0]["Date"]) if rows and rows[0].get("Date") else None


def _odata_date(v) -> date:
    if isinstance(v, str) and v.startswith("/Date("):
        return datetime.fromtimestamp(int(v[6:-2].split("+")[0]) / 1000, tz=timezone.utc).date()
    return date.fromisoformat(str(v)[:10])


def bank_camt(rows: list[dict], start: date, end: date, division: int = 0) -> bytes:
    """One camt.053 entry per bank transaction. In Exact one bank entry (EntryID / EntryNumber) is a whole statement
    whose lines are separate transactions (seen on the trial, 2026-10-11: nine payees in one entry), so lines are
    grouped by entry + date + counterparty (AccountName, else the description): the offset lines of one transfer stay
    together, different transfers on one statement stay apart. Amount = -(sum of the offset lines); booked status
    only; no balances (the parser does not read them, the proof uses the ledger)."""
    from xml.sax.saxutils import escape
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        who = (r.get("AccountName") or r.get("Description") or "").strip().lower()
        key = (str(r.get("EntryID") or r.get("ID")), _odata_date(r["Date"]), who)
        groups.setdefault(key, []).append(r)
    per_entry = Counter(k[0] for k in groups)
    ntries = []
    for n, (key, ls) in enumerate(sorted(groups.items(), key=lambda kv: (kv[0][1], str(kv[1][0].get("EntryNumber") or ""),
                                                                           int(kv[1][0].get("LineNumber") or 0))), start=1):
        amount = -sum(Decimal(str(l.get("AmountDC") or 0)) for l in ls)
        amount = amount.quantize(Decimal("0.01"))
        if amount == 0:
            continue
        first = ls[0]
        d = key[1]
        name = (first.get("AccountName") or "").strip()
        text = " ".join(str(l.get("Description") or "").strip() for l in ls if l.get("Description")).strip()
        ref = str(first.get("EntryNumber") or key[0])
        if per_entry[key[0]] > 1:                      # several transactions on one statement: keep their ids apart
            ref += f"-{first.get('LineNumber') or n}"
        credit = amount > 0
        party = "Dbtr" if credit else "Cdtr"
        ntries.append(f"""   <Ntry>
    <Amt Ccy="EUR">{abs(amount)}</Amt>
    <CdtDbtInd>{"CRDT" if credit else "DBIT"}</CdtDbtInd>
    <Sts>BOOK</Sts>
    <BookgDt><Dt>{d}</Dt></BookgDt>
    <AcctSvcrRef>{escape(ref)}</AcctSvcrRef>
    <NtryDtls><TxDtls>
     <Refs><EndToEndId>{escape(str(first.get("OurRef") or ""))}</EndToEndId></Refs>
     <RltdPties><{party}><Nm>{escape(name or text[:70])}</Nm></{party}></RltdPties>
     <RmtInf><Ustrd>{escape(text)}</Ustrd></RmtInf>
    </TxDtls></NtryDtls>
   </Ntry>""")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">
 <BkToCstmrStmt>
  <GrpHdr><MsgId>EXACT{division}-{start:%Y%m%d}</MsgId><CreDtTm>{end}T00:00:00</CreDtTm><AddtlInf>bank entries read from Exact Online, administration {division}</AddtlInf></GrpHdr>
  <Stmt>
   <Id>EXACT{division}-{start:%Y%m}</Id>
   <CreDtTm>{end}T00:00:00</CreDtTm>
   <Acct><Id><Othr><Id>exact-bank-journal</Id></Othr></Id><Ccy>EUR</Ccy></Acct>
{chr(10).join(ntries)}
  </Stmt>
 </BkToCstmrStmt>
</Document>
"""
    return xml.encode()


def ledger_json(client: Exact, division: int, accounts: list[str], start: date, end: date,
                gl_ids: dict[str, str] | None = None) -> bytes:
    """The period's ledger in the OData shape the parser reads, with one synthetic opening line per account."""
    rows = client.transaction_lines(division, accounts, start, end, gl_ids)
    opening_day = start - timedelta(days=1)
    ms = calendar.timegm(opening_day.timetuple()) * 1000
    for i, a in enumerate(accounts, start=1):
        bal = client.opening_balance(division, a, start, (gl_ids or {}).get(a))
        rows.append({"ID": f"opening-{a}", "EntryID": f"opening-{a}", "EntryNumber": 0, "LineNumber": i,
                     "Date": f"/Date({ms})/", "Type": 10, "GLAccountCode": a, "GLAccountDescription": "Opening balance",
                     "AmountDC": bal, "AmountFC": bal, "Currency": "EUR", "Description": "Opening balance (ReportingBalance)",
                     "YourRef": None, "Status": 50, "Division": division})
    return json.dumps({"d": {"results": rows}}, indent=1).encode()


def journal_entry_body(entry, journal_code: str, break_id: str, gl_ids: dict[str, str], period_end: date,
                       processed: bool = False) -> dict:
    """The GeneralJournalEntries payload for one ProposedEntry. Amounts: debit positive, credit negative
    (AmountFC, the sign convention of Exact's own AmountDC); every line carries the break id in Notes.
    Raises ExactError when a GL account of the entry is not in the administration's chart."""
    missing = sorted({l.account for l in entry.lines} - set(gl_ids))
    if missing:
        raise ExactError(f"GL account(s) {', '.join(missing)} do not exist in this administration: create them in Exact, "
                         f"or change the account under Settings and start a new run (a run books with the accounts it was "
                         f"computed with)")
    d = entry.date or period_end
    lines = []
    for l in entry.lines:
        amount = l.debit - l.credit
        lines.append({"GLAccount": gl_ids[l.account], "AmountFC": float(amount), "Date": f"{d:%Y-%m-%d}T00:00:00",
                      "Description": (l.description or entry.description)[:60],
                      "Notes": f"payrecon {break_id}" + (f" ref:{entry.reference}" if entry.reference else "")})
    body = {"JournalCode": journal_code, "FinancialYear": d.year, "FinancialPeriod": d.month,
            "GeneralJournalEntryLines": lines}
    if processed:               # ask Exact to create the entry as processed (Status 50) instead of open (20)
        body["Status"] = 50
    return body


def new_state() -> str:
    return secrets.token_urlsafe(24)
