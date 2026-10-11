"""Outputs: HTML break report, journal-entry CSV (Exact-style import), breaks JSON."""
from __future__ import annotations

import csv
import html
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

from .config import Config
from .explain import PSP_NAMES, eur
from .models import BREAK_LABELS, BreakClass, Result

ORDER = [BreakClass.UNEXPLAINED, BreakClass.MISSING_PAYOUT, BreakClass.UNKNOWN_BANK_CREDIT,
         BreakClass.SALE_UNBOOKED, BreakClass.DUPLICATE_POSTING, BreakClass.CHARGEBACK_UNBOOKED,
         BreakClass.REFUND_UNBOOKED, BreakClass.REFUND_CROSS_PERIOD, BreakClass.FEE_UNBOOKED,
         BreakClass.FX_VARIANCE, BreakClass.AMOUNT_MISMATCH, BreakClass.PAYOUT_INTEGRITY,
         BreakClass.IN_TRANSIT]


def write_all(res: Result, out: str | Path, cfg: Config | None = None) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    paths = {"html": out / "report.html", "entries": out / "journal_entries.csv", "json": out / "breaks.json"}
    paths["html"].write_text(render_html(res))
    write_entries(res, paths["entries"], cfg)
    paths["json"].write_text(json.dumps(to_json(res), indent=2, default=str))
    try:
        from .export import write_xlsx
        write_xlsx(res, out / "breaks.xlsx", None, cfg)
        paths["xlsx"] = out / "breaks.xlsx"
    except ImportError:          # openpyxl is the optional [export] extra
        pass
    return {k: str(v) for k, v in paths.items()}


def to_json(res: Result) -> dict:
    return {
        "period": [str(res.period_start), str(res.period_end)], "as_of": str(res.as_of), "stats": res.stats,
        "proofs": [p.__dict__ for p in res.proofs],
        "arrived_payouts": sorted({pid for m in res.matches if m.layer == "L1" for pid in m.left}),
        "breaks": [{"id": break_id(i, b), "class": b.cls.value, "layer": b.layer, "psp": b.psp, "key": b.key, "amount": str(b.amount),
                    "proof_effect": str(b.proof_effect), "explanation": b.explanation, "sources": b.source_ids,
                    "entry": None if not b.entry else {
                        "date": str(b.entry.date), "reference": b.entry.reference, "description": b.entry.description,
                        "lines": [{"account": l.account, "debit": str(l.debit), "credit": str(l.credit)}
                                  for l in b.entry.lines]}}
                   for i, b in enumerate(res.breaks)],
    }


def break_id(i: int, b) -> str:
    """Stable within a run: the engine is deterministic, so position + class + psp + key identifies a break."""
    return f"{i}:{b.cls.value}:{b.psp}:{b.key}"


ENTRY_COLUMNS = ["EntryNumber", "Journal", "Year", "Period", "EntryDate", "GLAccount", "Description",
                 "Amount FC", "Remarks"]


def write_entries(res: Result, path: Path, cfg: Config | None = None, decisions: dict | None = None,
                  confirmed_only: bool = False) -> int:
    """Exact Online Import/Export (CSV) > Financial > Journal entries (Import Service) layout.

    Header fields EntryNumber (Integer 9), Journal (diary code), Year, Period; subrule fields EntryDate,
    GLAccount (obliged), Description (String 60), Amount FC (Double 16,2; debit positive, credit negative,
    the sign convention of Exact's own AmountDC), Remarks (free text). Semicolon-separated, dd-mm-yyyy,
    decimal separator per the administration's settings (cfg.csv_decimal_separator).
    With decisions (review screen): dismissed and re-classified breaks are left out; confirmed_only narrows
    to confirmed ones. Returns the number of entries written."""
    from .export import entries_to_book
    cfg = cfg or Config()
    n = 0
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        if cfg.csv_header_row:
            w.writerow(ENTRY_COLUMNS)
        for n, (_bid, b) in enumerate(entries_to_book(res, decisions, confirmed_only), start=1):
            d = b.entry.date or res.period_end
            for l in b.entry.lines:
                amount = l.debit - l.credit
                w.writerow([n, cfg.memorial_journal, d.year, d.month, f"{d:%d-%m-%Y}", l.account,
                            l.description[:60], f"{amount:.2f}".replace(".", cfg.csv_decimal_separator),
                            b.entry.reference])
    return n


REPORT_CSS = """:root{--bg:#fff;--fg:#1d1d1f;--muted:#6e6e73;--line:#e5e5ea;--ok:#1a7f37;--bad:#c62828;--card:#f6f6f8}
@media (prefers-color-scheme:dark){:root{--bg:#131316;--fg:#ececf0;--muted:#9a9aa3;--line:#2c2c33;--ok:#5bd17a;--bad:#ff7a7a;--card:#1c1c21}}
body{font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg);margin:0;padding:24px 16px;max-width:1200px;margin:auto}
h1{font-size:22px;margin:0 0 4px} h2{font-size:17px;margin:28px 0 8px} h3{font-size:15px;margin:22px 0 6px}
.muted{color:var(--muted);font-weight:400} .kpis{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
.kpi{background:var(--card);border-radius:10px;padding:10px 14px;min-width:130px} .kpi b{display:block;font-size:20px}
table{border-collapse:collapse;width:100%;font-size:13px} th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:500} .num{white-space:nowrap;text-align:right} .je{white-space:nowrap;font-family:ui-monospace,monospace;font-size:12px}
.ok{color:var(--ok);font-weight:600} .bad{color:var(--bad);font-weight:600} .wrap{overflow-x:auto}
.notice{background:var(--card);border-left:3px solid var(--muted);border-radius:8px;padding:10px 14px;margin:14px 0}
"""


def render_html(res: Result) -> str:
    return (f"""<!doctype html><html><head><meta charset="utf-8"><title>Payout reconciliation {res.period_start:%B %Y}</title>
<style>{REPORT_CSS}</style></head><body>{render_body(res)}</body></html>""")


def render_body(res: Result) -> str:
    """The report without the document shell, so the web app can embed it."""
    return render_proof(res) + render_breaks(res)


def render_proof(res: Result) -> str:
    """Title, KPIs and the clearing-account proof table."""
    e = html.escape
    counts = Counter(b.cls for b in res.breaks)
    action = [b for b in res.breaks if b.cls != BreakClass.IN_TRANSIT]
    proof_rows = "".join(
        f"<tr><td>{e(PSP_NAMES.get(p.psp, p.psp))}</td><td>{eur(p.opening)}</td><td>{eur(p.sales)}</td>"
        f"<td>{eur(p.refunds)}</td><td>{eur(p.chargebacks)}</td><td>{eur(p.fees)}</td>"
        f"<td>{eur(p.payouts_arrived)}</td><td><b>{eur(p.expected_closing)}</b></td>"
        f"<td><b>{eur(p.ledger_closing)}</b></td><td>{eur(p.difference)}</td><td>{eur(p.explained)}</td>"
        f"<td class='{'ok' if p.unexplained == 0 else 'bad'}'>{eur(p.unexplained)}</td></tr>"
        for p in res.proofs)
    s = res.stats
    notice = ""
    if not s["settlement_lines_in_period"] and not s["payouts_in_period"] and s.get("ledger_postings_in_period"):
        notice = ("<div class=\"notice\"><b>Ledger only.</b> No PSP report and no bank statement were given for this month, so "
                  "nothing can confirm what the ledger says. Every posting on the clearing accounts is listed below as a break "
                  "with no PSP counterpart, and no entry is proposed. These are not errors in the ledger: add the Stripe, Mollie "
                  "or Adyen report (and the bank statement) and run the month again to reconcile.</div>")
    return f"""<h1>Payout reconciliation · {res.period_start:%-d %b} – {res.period_end:%-d %b %Y}</h1>
<div class="muted">Data as of {res.as_of:%-d %b %Y} · generated by payrecon M0</div>
{notice}
<div class="kpis">
<div class="kpi"><b>{s['settlement_lines_in_period']:,}</b>settlement lines</div>
<div class="kpi"><b>{s['payouts_in_period']}</b>payouts</div>
<div class="kpi"><b>{s.get('bank_lines_in_period', 0):,}</b>bank lines</div>
<div class="kpi"><b>{s.get('ledger_postings_in_period', 0):,}</b>ledger postings</div>
<div class="kpi"><b>{s['matches']:,}</b>matches</div>
<div class="kpi"><b>{len(action)}</b>breaks to review</div>
<div class="kpi"><b>{counts.get(BreakClass.IN_TRANSIT, 0)}</b>in transit</div>
<div class="kpi"><b>{counts.get(BreakClass.UNEXPLAINED, 0)}</b>unexplained</div>
</div>
<h2>Clearing-account proof</h2>
<p class="muted">Expected closing = opening + sales + refunds + chargebacks + fees + payouts arrived. The difference to the ledger must be fully explained by the breaks below.</p>
<div class="wrap"><table><thead><tr><th>PSP</th><th>Opening</th><th>Sales</th><th>Refunds</th><th>Chargebacks</th><th>Fees</th><th>Payouts arrived</th><th>Expected closing</th><th>Ledger closing</th><th>Difference</th><th>Explained</th><th>Unexplained</th></tr></thead><tbody>{proof_rows}</tbody></table></div>
"""


def render_breaks(res: Result) -> str:
    """The break list grouped by class (static; the web app renders its own reviewable version)."""
    e = html.escape
    groups = []
    for cls in ORDER:
        bs = [b for b in res.breaks if b.cls == cls]
        if not bs:
            continue
        rows = []
        for b in bs:
            je = ""
            if b.entry:
                je = "<br>".join(
                    f"{'Dr' if l.debit else 'Cr'} {e(l.account)} {eur(l.debit or l.credit)}" for l in b.entry.lines)
            rows.append(f"<tr><td>{e(PSP_NAMES.get(b.psp, b.psp))}</td><td class='num'>{eur(b.amount)}</td>"
                        f"<td>{e(b.explanation)}</td><td class='je'>{je or '—'}</td></tr>")
        total = sum((b.amount for b in bs), Decimal("0"))
        groups.append(f"<h3>{e(BREAK_LABELS[cls])} <span class='muted'>· {len(bs)} · {eur(total)}</span></h3>"
                      f"<table><thead><tr><th>PSP</th><th>Amount</th><th>What happened</th>"
                      f"<th>Proposed entry</th></tr></thead><tbody>{''.join(rows)}</tbody></table>")
    return f"""<h2>Breaks</h2>
<div class="wrap">{''.join(groups)}</div>
"""
