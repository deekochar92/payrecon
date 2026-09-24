"""Exports with the review decisions applied (roadmap 3.4): an Excel workbook and the Exact import file.

Decision semantics, shared by both files:
- dismissed breaks are left out;
- changed (re-classified) breaks stay in the workbook with their new label, but their proposed journal
  entry is left out of the import file: the engine proposed it for the old class, and nothing is booked
  under a label a person has overruled;
- confirmed and open breaks are in; `confirmed_only=True` narrows the import file to confirmed ones.
Numbers come from the engine's Result unchanged; a decision never edits an amount.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from .models import BREAK_LABELS, Break, BreakClass, Result

STATUS_OF = lambda decisions, bid: decisions.get(bid, {}).get("status", "open")  # noqa: E731


def break_ids(res: Result) -> list[str]:
    from .report import break_id
    return [break_id(i, b) for i, b in enumerate(res.breaks)]


def effective_breaks(res: Result, decisions: dict | None) -> list[tuple[str, Break, dict]]:
    """(id, break, decision) for every break that is not dismissed."""
    decisions = decisions or {}
    out = []
    for bid, b in zip(break_ids(res), res.breaks):
        d = decisions.get(bid, {})
        if d.get("status") == "dismissed":
            continue
        out.append((bid, b, d))
    return out


def entries_to_book(res: Result, decisions: dict | None, confirmed_only: bool = False) -> list[tuple[str, Break]]:
    out = []
    for bid, b, d in effective_breaks(res, decisions):
        st = d.get("status", "open")
        if not b.entry or st == "changed" or (confirmed_only and st != "confirmed"):
            continue
        out.append((bid, b))
    return out


def write_xlsx(res: Result, path: str | Path, decisions: dict | None = None, cfg=None) -> None:
    """Workbook: Proof, Breaks (with review status, new class and comments), Entries (what the import file
    holds), Decisions summary. Requires openpyxl (`pip install .[export]`)."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    decisions = decisions or {}
    wb = Workbook()
    head = Font(bold=True)
    fill = PatternFill("solid", fgColor="F2F2F5")
    money = '#,##0.00;[Red]-#,##0.00'

    def sheet(ws, headers, rows, money_cols=(), widths=None):
        ws.append(headers)
        for c in ws[1]:
            c.font, c.fill = head, fill
        for r in rows:
            ws.append([float(v) if isinstance(v, Decimal) else v for v in r])
        for col in money_cols:
            for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
                row[0].number_format = money
        for i, w in enumerate(widths or [], start=1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"

    ws = wb.active
    ws.title = "Proof"
    ws.append([f"Payout reconciliation {res.period_start:%d-%m-%Y} to {res.period_end:%d-%m-%Y}, data as of "
               f"{res.as_of:%d-%m-%Y}"])
    ws["A1"].font = Font(bold=True, size=12)
    ws.append([])
    hdr = ["PSP", "Currency", "Opening", "Sales", "Refunds", "Chargebacks", "Fees", "Other", "Payouts arrived",
           "Expected closing", "Ledger closing", "Difference", "Explained", "Unexplained", "In transit"]
    ws.append(hdr)
    for c in ws[3]:
        c.font, c.fill = head, fill
    for p in res.proofs:
        ws.append([p.psp.title(), p.currency] + [float(x) for x in (
            p.opening, p.sales, p.refunds, p.chargebacks, p.fees, p.other, p.payouts_arrived, p.expected_closing,
            p.ledger_closing, p.difference, p.explained, p.unexplained, p.in_transit)])
    for row in ws.iter_rows(min_row=4, min_col=3, max_col=15):
        for c in row:
            c.number_format = money
    ws.column_dimensions["A"].width = 10
    for i in range(3, 16):
        ws.column_dimensions[get_column_letter(i)].width = 15

    rows = []
    for bid, b, d in effective_breaks(res, decisions):
        st = d.get("status", "open")
        new = d.get("new_class")
        rows.append([BREAK_LABELS[b.cls], BREAK_LABELS[BreakClass(new)] if new else "", st, b.psp.title(), b.layer,
                     b.key, b.amount, b.proof_effect, b.explanation,
                     " | ".join(f"{l.account} {'Dr' if l.debit else 'Cr'} {l.debit or l.credit}" for l in b.entry.lines)
                     if b.entry else "",
                     " / ".join(c["text"] for c in d.get("comments", [])), ", ".join(b.source_ids), bid])
    sheet(wb.create_sheet("Breaks"),
          ["Class", "Changed to", "Status", "PSP", "Layer", "Key", "Amount", "Proof effect", "What happened",
           "Proposed entry", "Comments", "Sources", "Break id"], rows, money_cols=(7, 8),
          widths=[22, 20, 11, 9, 7, 26, 13, 13, 80, 40, 30, 40, 40])

    erows = []
    for n, (bid, b) in enumerate(entries_to_book(res, decisions), start=1):
        for l in b.entry.lines:
            erows.append([n, b.entry.date or res.period_end, l.account, l.description, l.debit - l.credit,
                          b.entry.reference, BREAK_LABELS[b.cls], STATUS_OF(decisions, bid)])
    sheet(wb.create_sheet("Entries"), ["Entry", "Date", "GL account", "Description", "Amount (Dr +)",
                                       "Reference", "Break class", "Status"], erows, money_cols=(5,),
          widths=[7, 12, 11, 60, 14, 24, 22, 11])
    for row in wb["Entries"].iter_rows(min_row=2, min_col=2, max_col=2):
        row[0].number_format = "DD-MM-YYYY"

    counts = {"open": 0, "confirmed": 0, "changed": 0, "dismissed": 0}
    for bid in break_ids(res):
        counts[STATUS_OF(decisions, bid)] += 1
    sheet(wb.create_sheet("Review"), ["Status", "Breaks"], [[k, v] for k, v in counts.items()], widths=[12, 8])
    wb["Review"].append([])
    wb["Review"].append(["Exported", date.today().isoformat()])
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                c.alignment = Alignment(vertical="top", wrap_text=isinstance(c.value, str) and len(c.value) > 60)
    wb.save(path)
