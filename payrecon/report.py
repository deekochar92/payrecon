"""Outputs: HTML break report, journal-entry CSV (Exact-style import), breaks JSON."""
from __future__ import annotations

import csv
import html
import json
from collections import Counter
from datetime import date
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


REPORT_CSS = """:root{--bg:#fff;--fg:#000;--muted:#6f6f6f;--rule:#000;--line:#e2e2e2;--ok:#0f7a3a;--bad:#d1261d;--warn:#b2640a;--accent:#1d3fe0;--sans:"Helvetica Neue",Helvetica,Arial,"Liberation Sans","Segoe UI",system-ui,sans-serif;--mono:"SF Mono","Cascadia Mono",Consolas,Menlo,"Liberation Mono","DejaVu Sans Mono",monospace}
@media (prefers-color-scheme:dark){:root{--bg:#0e0e0e;--fg:#f1f1f1;--muted:#8d8d8d;--rule:#f1f1f1;--line:#2b2b2b;--ok:#4fcf7e;--bad:#ff6a5e;--warn:#e8a04a;--accent:#8ea0ff}}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 var(--sans);background:var(--bg);color:var(--fg);-webkit-font-smoothing:antialiased}
.sheet{max-width:1180px;margin:0 auto;padding:36px 24px 80px}
h1,h2,h3{font-weight:700;letter-spacing:-.02em;margin:0}
h1{font-size:44px;line-height:1;margin:0 0 10px} h2{font-size:20px;line-height:1.2;margin:48px 0 14px;padding-top:12px;border-top:1px solid var(--rule)} h3{font-size:15px;margin:36px 0 10px}
a{color:var(--fg);text-decoration:underline;text-underline-offset:3px;text-decoration-thickness:1px} a:hover{color:var(--accent)}
.muted{color:var(--muted);font-weight:400}
.eyebrow{font-size:13px;color:var(--muted);margin:0 0 10px}
.num,.je,.mono,.kpi b,table.proof td:not(:first-child),table.proof th:not(:first-child){font-family:var(--mono);font-variant-numeric:tabular-nums}
.statement-head{display:grid;grid-template-columns:1fr auto;gap:24px 48px;align-items:end;margin:4px 0 0}
.statement-head .verdict{text-align:right} .verdict b{display:block;font:500 40px/1 var(--mono);letter-spacing:-.02em} .verdict span{display:block;font-size:12px;color:var(--muted);margin-top:6px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:0 18px;margin:26px 0 0;padding:14px 0 0;border-top:1px solid var(--rule)}
.kpi{font-size:12px;color:var(--muted);padding-bottom:12px} .kpi b{display:block;font-size:22px;font-weight:500;line-height:1.1;color:var(--fg);margin-bottom:4px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{border-bottom:1px solid var(--line);padding:7px 10px;text-align:left;vertical-align:top}
th{font-size:12px;color:var(--muted);font-weight:400;border-bottom:1px solid var(--rule);padding-bottom:6px}
td:first-child,th:first-child{padding-left:0} td:last-child,th:last-child{padding-right:0}
.num{white-space:nowrap;text-align:right} th.num{text-align:right}
table.proof{max-width:860px} table.proof th:not(:first-child),table.proof td:not(:first-child){text-align:right;white-space:nowrap;width:150px}
table.proof td{padding-top:6px;padding-bottom:6px;border-bottom:0} table.proof tr.sum td{border-top:1px solid var(--rule);padding-top:8px;font-weight:700}
table.proof tr.final td{border-top:1px solid var(--rule);border-bottom:3px double var(--rule);padding:8px 10px;font-weight:700} table.proof tr.final td:first-child{padding-left:0}
table.proof tr.memo td{color:var(--muted);padding-top:12px} table.proof td.label{color:var(--fg)} table.proof .sign{display:inline-block;width:14px;color:var(--muted)}
.je{white-space:nowrap;font-size:12px}
.ok{color:var(--ok);font-weight:600} .bad{color:var(--bad);font-weight:600} .wrap{overflow-x:auto}
.notice{border:1px solid var(--rule);padding:12px 16px;margin:18px 0;max-width:860px}
"""


def render_html(res: Result) -> str:
    return (f"""<!doctype html><html><head><meta charset="utf-8"><title>Payout reconciliation {res.period_start:%B %Y}</title>
<style>{REPORT_CSS}</style></head><body><main class="sheet">{render_body(res)}</main></body></html>""")


def render_body(res: Result) -> str:
    """The report without the document shell, so the web app can embed it."""
    return render_proof(res) + render_breaks(res)


def render_proof(res: Result) -> str:
    """Title, figures and the clearing-account proof, from a Result."""
    return render_proof_data(to_json(res))


PROOF_LINES = [("opening", "Opening balance", ""), ("sales", "Sales settled", "+"), ("refunds", "Refunds", "−"),
               ("chargebacks", "Chargebacks", "−"), ("fees", "Fees", "−"), ("other", "Other PSP movements", "±"),
               ("payouts_arrived", "Payouts arrived at the bank", "−")]


def render_proof_data(doc: dict) -> str:
    """The proof as an accountant's roll-forward: one column per PSP plus a total, opening to closing, a single rule
    over the totals and a double rule under the unexplained line. Takes the breaks.json layout (`to_json`), so a stored
    run renders the same statement as a fresh one."""
    e = html.escape
    D = lambda x: Decimal(str(x))  # noqa: E731
    proofs = doc.get("proofs") or []
    pstart, pend = (date.fromisoformat(doc["period"][0]), date.fromisoformat(doc["period"][1]))
    as_of = date.fromisoformat(doc["as_of"])
    s = doc["stats"]
    counts = Counter(b["class"] for b in doc.get("breaks", []))
    action = sum(v for k, v in counts.items() if k != BreakClass.IN_TRANSIT.value)
    notice = ""
    if not s["settlement_lines_in_period"] and not s["payouts_in_period"] and s.get("ledger_postings_in_period"):
        notice = ("<div class=\"notice\"><b>Ledger only.</b> No PSP report and no bank statement were given for this month, so "
                  "nothing can confirm what the ledger says. Every posting on the clearing accounts is listed below as a break "
                  "with no PSP counterpart, and no entry is proposed. These are not errors in the ledger: add the Stripe, Mollie "
                  "or Adyen report (and the bank statement) and run the month again to reconcile.</div>")
    verdict = ""
    if proofs:
        open_amount = sum((D(p["unexplained"]) for p in proofs), Decimal("0"))
        if notice:
            verdict = f'<div class="verdict"><b>{eur(open_amount)}</b><span>unconfirmed: ledger only</span></div>'
        elif open_amount == 0:
            verdict = '<div class="verdict"><b class="ok">0.00</b><span>unexplained · every difference is accounted for</span></div>'
        else:
            verdict = f'<div class="verdict"><b class="bad">{eur(open_amount)}</b><span>unexplained · still to find</span></div>'
    cols = [PSP_NAMES.get(p["psp"], p["psp"]) for p in proofs]
    total = len(proofs) > 1

    def row(key, label, sign, cls=""):
        vals = [D(p[key]) for p in proofs]
        if key == "other" and all(v == 0 for v in vals):
            return ""
        cells = "".join(f"<td>{eur(v)}</td>" for v in vals)
        if total:
            cells += f"<td>{eur(sum(vals, Decimal('0')))}</td>"
        return f"<tr class='{cls}'><td class='label'><span class='sign'>{sign}</span>{e(label)}</td>{cells}</tr>"

    def unexplained_row():
        vals = [D(p["unexplained"]) for p in proofs]
        cells = "".join(f"<td class='{'ok' if v == 0 else 'bad'}'>{eur(v)}</td>" for v in vals)
        if total:
            t = sum(vals, Decimal("0"))
            cells += f"<td class='{'ok' if t == 0 else 'bad'}'>{eur(t)}</td>"
        return f"<tr class='final'><td class='label'><span class='sign'></span>Unexplained</td>{cells}</tr>"

    body = "".join(row(k, l, sg) for k, l, sg in PROOF_LINES)
    body += row("expected_closing", "Expected closing", "=", "sum")
    body += row("ledger_closing", "Closing per the ledger", "")
    body += row("difference", "Difference", "", "sum")
    body += row("explained", "Explained by the breaks below", "−")
    body += unexplained_row()
    if any(D(p.get("in_transit", 0)) for p in proofs):
        body += row("in_transit", "Memo: payouts in transit at period end", "")
    head = "<th></th>" + "".join(f"<th>{e(c)}</th>" for c in cols) + ("<th>Total</th>" if total else "")
    table = (f'<div class="wrap"><table class="proof"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'
             if proofs else '<p class="muted">No clearing account in this run.</p>')
    return f"""<header class="statement-head"><div><p class="eyebrow">Payout reconciliation · data as of {as_of:%-d %B %Y} · generated by payrecon M0</p>
<h1>{pstart:%B %Y}</h1>
<div class="muted">Clearing accounts of {", ".join(e(c) for c in cols) or "the PSPs"} · {pstart:%-d %b} to {pend:%-d %b %Y}</div></div>{verdict}</header>
{notice}
<div class="kpis">
<div class="kpi"><b>{s['settlement_lines_in_period']:,}</b>settlement lines</div>
<div class="kpi"><b>{s['payouts_in_period']}</b>payouts</div>
<div class="kpi"><b>{s.get('bank_lines_in_period', 0):,}</b>bank lines</div>
<div class="kpi"><b>{s.get('ledger_postings_in_period', 0):,}</b>ledger postings</div>
<div class="kpi"><b>{s['matches']:,}</b>matches</div>
<div class="kpi"><b>{action}</b>breaks to review</div>
<div class="kpi"><b>{counts.get(BreakClass.IN_TRANSIT.value, 0)}</b>in transit</div>
<div class="kpi"><b>{counts.get(BreakClass.UNEXPLAINED.value, 0)}</b>unexplained</div>
</div>
<h2>Clearing-account proof</h2>
<p class="muted" style="max-width:860px">Opening balance plus what the PSP settled, less refunds, chargebacks, fees and the payouts that reached the bank, gives the expected closing balance. The difference to the ledger's closing balance must be fully explained by the breaks below.</p>
{table}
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
                      f"<table><thead><tr><th>PSP</th><th class='num'>Amount</th><th>What happened</th>"
                      f"<th>Proposed entry</th></tr></thead><tbody>{''.join(rows)}</tbody></table>")
    return f"""<h2>Breaks</h2>
<div class="wrap">{''.join(groups)}</div>
"""
