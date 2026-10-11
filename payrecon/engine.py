"""The reconciliation engine: pure functions from a Dataset to a Result.

Layers
- L2: payout integrity  (payout amount == sum of its lines' net)
- L1: payout arrival    (payout <-> bank credit)
- L3: booking           (settlement lines <-> ledger postings on the clearing account)
then the clearing-account proof, whose difference must be fully explained by break effects.
No I/O and no randomness: the same input always gives the same output.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from itertools import combinations

from .config import Config
from .entries import entry_for
from .explain import explain
from .models import (BankLine, Break, BreakClass, Category, Dataset, LineType,
                     Match, Payout, Proof, Result)

ZERO = Decimal("0.00")


def add_business_days(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def reconcile(ds: Dataset, period_start: date, period_end: date, as_of: date,
              cfg: Config | None = None) -> Result:
    cfg = cfg or Config()
    tol = cfg.tolerance
    in_period = lambda d: period_start <= d <= period_end  # noqa: E731
    matches: list[Match] = []
    breaks: list[Break] = []

    def add(cls: BreakClass, layer: str, psp: str, key: str, amount: Decimal, effect: Decimal,
            facts: dict, source_ids: list[str]):
        b = Break(cls=cls, layer=layer, psp=psp, key=key, amount=amount, proof_effect=effect,
                  explanation=explain(cls, psp, facts), source_ids=source_ids)
        b.entry = entry_for(b, facts, cfg)
        breaks.append(b)

    lines_by_payout = defaultdict(list)
    for l in ds.lines:
        if l.payout_id:
            lines_by_payout[l.payout_id].append(l)
    payouts = sorted(ds.payouts, key=lambda p: (p.paid_date, p.payout_id))
    psps = sorted({p.psp for p in payouts} | {l.psp for l in ds.lines})
    if not psps:                                  # ledger only (e.g. the first read from Exact): prove what the ledger has
        ledger_accounts = {x.account for x in ds.ledger}
        psps = sorted(psp for psp, acct in cfg.clearing_accounts.items() if acct in ledger_accounts)

    # ------------------------------------------------------------ L2 payout integrity
    for p in payouts:
        if p.amount_from_lines or not in_period(p.paid_date):
            continue
        lines_net = sum((l.net for l in lines_by_payout[p.payout_id]), ZERO)
        diff = p.amount - lines_net
        if abs(diff) > tol:
            add(BreakClass.PAYOUT_INTEGRITY, "L2", p.psp, p.payout_id, abs(diff), ZERO,
                {"payout": p, "lines_net": lines_net, "diff": diff}, [p.payout_id])
        else:
            matches.append(Match("L2", "payout_equals_lines", p.psp, [p.payout_id],
                                 [l.line_id for l in lines_by_payout[p.payout_id]]))

    # ------------------------------------------------------------ L1 payout arrival
    credits = [b for b in ds.bank if b.amount > 0 and cfg.psp_for_counterparty(b.counterparty)]
    credits.sort(key=lambda b: (b.booking_date, b.line_id))
    used_bank: set[str] = set()
    arrival: dict[str, BankLine] = {}
    window = timedelta(days=cfg.payout_arrival_window_days)

    def within(p: Payout, b: BankLine) -> bool:
        return p.paid_date - timedelta(days=1) <= b.booking_date <= p.paid_date + window

    # rule 1: reference in remittance text
    for p in payouts:
        refs = [r.upper() for r in (p.bank_reference, p.payout_id) if r]
        for b in credits:
            if b.line_id in used_bank or cfg.psp_for_counterparty(b.counterparty) != p.psp:
                continue
            text = f"{b.remittance} {b.bank_reference}".upper()
            if any(r in text for r in refs) and within(p, b):
                used_bank.add(b.line_id)
                arrival[p.payout_id] = b
                matches.append(Match("L1", "reference", p.psp, [p.payout_id], [b.line_id]))
                if b.amount != p.amount and in_period(p.paid_date):
                    add(BreakClass.AMOUNT_MISMATCH, "L1", p.psp, p.payout_id, abs(p.amount - b.amount),
                        p.amount - b.amount if in_period(b.booking_date) else ZERO,
                        {"payout": p, "bank": b}, [p.payout_id, b.line_id])
                break
    # rule 2: exact amount + counterparty + date window
    for p in payouts:
        if p.payout_id in arrival:
            continue
        for b in credits:
            if (b.line_id not in used_bank and cfg.psp_for_counterparty(b.counterparty) == p.psp
                    and b.amount == p.amount and p.paid_date <= b.booking_date <= p.paid_date + window):
                used_bank.add(b.line_id)
                arrival[p.payout_id] = b
                matches.append(Match("L1", "amount_date", p.psp, [p.payout_id], [b.line_id]))
                break
    # rule 3: one bank credit = sum of several payouts
    for b in credits:
        if b.line_id in used_bank:
            continue
        psp = cfg.psp_for_counterparty(b.counterparty)
        cands = [p for p in payouts if p.psp == psp and p.payout_id not in arrival
                 and p.paid_date <= b.booking_date <= p.paid_date + window][:12]
        found = None
        for k in range(2, min(cfg.max_payouts_per_bank_credit, len(cands)) + 1):
            for combo in combinations(cands, k):
                if sum((p.amount for p in combo), ZERO) == b.amount:
                    found = combo
                    break
            if found:
                break
        if found:
            used_bank.add(b.line_id)
            for p in found:
                arrival[p.payout_id] = b
            matches.append(Match("L1", "many_to_one", psp, [p.payout_id for p in found], [b.line_id]))

    for p in payouts:
        if not in_period(p.paid_date):
            continue
        b = arrival.get(p.payout_id)
        if b is None:
            due = add_business_days(p.paid_date, cfg.missing_after_business_days)
            if due < as_of:
                add(BreakClass.MISSING_PAYOUT, "L1", p.psp, p.payout_id, p.amount, ZERO,
                    {"payout": p, "due": due, "no_bank": not ds.bank}, [p.payout_id])
            else:
                add(BreakClass.IN_TRANSIT, "L1", p.psp, p.payout_id, p.amount, ZERO,
                    {"payout": p, "arrived": None}, [p.payout_id])
        elif b.booking_date > period_end:
            add(BreakClass.IN_TRANSIT, "L1", p.psp, p.payout_id, p.amount, ZERO,
                {"payout": p, "arrived": b.booking_date}, [p.payout_id, b.line_id])

    # ------------------------------------------------------------ L3 booking + proof, per PSP
    proofs: list[Proof] = []
    unknown_credits = [b for b in credits if b.line_id not in used_bank and in_period(b.booking_date)]

    for psp in psps:
        acct = cfg.clearing_accounts.get(psp)
        led = [x for x in ds.ledger if x.account == acct]
        opening = sum((x.amount for x in led if x.date < period_start), ZERO)
        led_p = [x for x in led if in_period(x.date)]
        lines = [l for l in ds.lines if l.psp == psp and in_period(l.event_date)]
        all_charges_by_ref = defaultdict(list)
        for l in ds.lines:
            if l.psp == psp and l.type == LineType.CHARGE and l.merchant_reference:
                all_charges_by_ref[l.merchant_reference].append(l)

        by_cat = defaultdict(lambda: defaultdict(list))
        for x in led_p:
            by_cat[x.category][x.reference].append(x)

        # --- charges
        charges = [l for l in lines if l.type == LineType.CHARGE]
        fx = defaultdict(lambda: [ZERO, 0])
        unmatched = []
        matched_refs: set[str] = set()
        for c in charges:
            bucket = by_cat[Category.SALE].get(c.merchant_reference)
            if c.merchant_reference and bucket:
                post = bucket.pop(0)
                matched_refs.add(c.merchant_reference)
                matches.append(Match("L3", "order_reference", psp, [c.line_id], [post.posting_id]))
                diff = post.amount - c.gross
                if diff != 0 and c.original_currency and c.original_currency != c.currency:
                    fx[c.original_currency][0] += diff
                    fx[c.original_currency][1] += 1
                elif abs(diff) > tol:
                    add(BreakClass.UNEXPLAINED, "L3", psp, c.merchant_reference, abs(diff), diff,
                        {"text": f"Sale {c.merchant_reference} booked at {post.amount}, PSP gross {c.gross}."},
                        [c.line_id, post.posting_id])
            else:
                unmatched.append(c)
        # daily-total fallback for ledgers that book one sale posting per day
        charge_refs = {c.merchant_reference for c in charges}
        daily_posts = defaultdict(list)
        for ref, posts in by_cat[Category.SALE].items():
            if ref not in charge_refs:
                for x in posts:
                    daily_posts[x.date].append(x)
        still = []
        by_day = defaultdict(list)
        for c in unmatched:
            by_day[c.event_date].append(c)
        for d, cs in by_day.items():
            total = sum((c.gross for c in cs), ZERO)
            hit = next((x for x in daily_posts.get(d, []) if x.amount == total), None)
            if hit is None and daily_posts.get(d):
                # a daily total that is short: find which orders are missing (subset of size <= 3)
                for x in daily_posts[d]:
                    gap = total - x.amount
                    miss = _subset(cs, gap, 3)
                    if miss is not None:
                        hit = x
                        still.extend(miss)
                        cs = [c for c in cs if c not in miss]
                        break
            if hit is not None:
                daily_posts[d].remove(hit)
                by_cat[Category.SALE][hit.reference].remove(hit)
                matches.append(Match("L3", "daily_total", psp, [c.line_id for c in cs], [hit.posting_id]))
                matched_refs.update(c.merchant_reference for c in cs)
            else:
                still.extend(cs)
        # sale postings without any reference (booked by hand, or into a ledger whose settings have no reference
        # pattern): a charge matches one when amount and date are the same and the pair is unique on that day
        loose = defaultdict(list)
        for x in by_cat[Category.SALE].get("", []):
            loose[(x.date, x.amount)].append(x)
        by_key = defaultdict(list)
        for c in still:
            by_key[(c.event_date, c.gross)].append(c)
        rest = []
        for c in still:
            k = (c.event_date, c.gross)
            if len(by_key[k]) == 1 and len(loose.get(k, [])) == 1:
                x = loose[k].pop()
                by_cat[Category.SALE][""].remove(x)
                matched_refs.add(c.merchant_reference)
                matches.append(Match("L3", "amount_date", psp, [c.line_id], [x.posting_id]))
            else:
                rest.append(c)
        still = rest
        for c in still:
            add(BreakClass.SALE_UNBOOKED, "L3", psp, c.merchant_reference, c.gross, -c.gross,
                {"line": c}, [c.line_id])
        for ref, posts in by_cat[Category.SALE].items():
            for x in posts:
                if ref in matched_refs:
                    add(BreakClass.DUPLICATE_POSTING, "L3", psp, ref, x.amount, x.amount,
                        {"posting": x}, [x.posting_id])
                else:
                    add(BreakClass.UNEXPLAINED, "L3", psp, x.posting_id, abs(x.amount), x.amount,
                        {"text": f"Sale posting {x.posting_id} ({x.description}) matches no PSP charge."},
                        [x.posting_id])
        for cur, (diff, n) in fx.items():
            if abs(diff) > tol:
                add(BreakClass.FX_VARIANCE, "L3", psp, f"{psp}:{cur}", abs(diff), diff,
                    {"currency": cur, "diff": diff, "count": n, "end": period_end}, [])

        # --- refunds
        for r in (l for l in lines if l.type == LineType.REFUND):
            bucket = by_cat[Category.REFUND].get(r.merchant_reference)
            if bucket:
                post = bucket.pop(0)
                matches.append(Match("L3", "order_reference", psp, [r.line_id], [post.posting_id]))
                diff = post.amount - r.gross
                if abs(diff) > tol:
                    add(BreakClass.UNEXPLAINED, "L3", psp, r.merchant_reference, abs(diff), diff,
                        {"text": f"Refund {r.merchant_reference} booked at {post.amount}, PSP {r.gross}."},
                        [r.line_id, post.posting_id])
                continue
            originals = all_charges_by_ref.get(r.merchant_reference, [])
            same_period = any(o.event_date >= period_start for o in originals)
            cls = BreakClass.REFUND_UNBOOKED if same_period else BreakClass.REFUND_CROSS_PERIOD
            add(cls, "L3", psp, r.merchant_reference, -r.gross, -r.gross,
                {"line": r, "original": originals[0] if originals else None}, [r.line_id])
        for ref, posts in by_cat[Category.REFUND].items():
            for x in posts:
                add(BreakClass.UNEXPLAINED, "L3", psp, x.posting_id, abs(x.amount), x.amount,
                    {"text": f"Refund posting {x.posting_id} ({x.description}) matches no PSP refund."},
                    [x.posting_id])

        # --- chargebacks (dispute + dispute fee, grouped by order)
        cb = defaultdict(list)
        for l in lines:
            if l.type in (LineType.CHARGEBACK, LineType.CHARGEBACK_FEE):
                cb[l.merchant_reference].append(l)
        for ref, ls in cb.items():
            total = -sum((l.net for l in ls), ZERO)
            posts = by_cat[Category.CHARGEBACK].pop(ref, [])
            booked = -sum((x.amount for x in posts), ZERO)
            if not posts:
                add(BreakClass.CHARGEBACK_UNBOOKED, "L3", psp, ref, total, total,
                    {"lines": ls, "total": total}, [l.line_id for l in ls])
            else:
                matches.append(Match("L3", "order_reference", psp, [l.line_id for l in ls],
                                     [x.posting_id for x in posts]))
                if abs(booked - total) > tol:
                    add(BreakClass.UNEXPLAINED, "L3", psp, ref, abs(booked - total), total - booked,
                        {"text": f"Chargeback {ref} booked {booked}, PSP {total}."}, [])
        for ref, posts in by_cat[Category.CHARGEBACK].items():
            for x in posts:
                add(BreakClass.UNEXPLAINED, "L3", psp, x.posting_id, abs(x.amount), x.amount,
                    {"text": f"Chargeback posting {x.posting_id} matches no PSP dispute."}, [x.posting_id])

        # --- fees (period totals)
        fee_total = sum((l.fee for l in lines if l.type in (LineType.CHARGE, LineType.REFUND,
                                                            LineType.ADJUSTMENT)), ZERO)
        fee_total += sum((-l.net for l in lines if l.type == LineType.FEE), ZERO)
        fees_booked = -sum((x.amount for posts in by_cat[Category.FEE].values() for x in posts), ZERO)
        fee_gap = fee_total - fees_booked
        if fee_gap > tol:
            add(BreakClass.FEE_UNBOOKED, "L3", psp, psp, fee_gap, fee_gap,
                {"fee_total": fee_total, "fees_booked": fees_booked, "gap": fee_gap,
                 "start": period_start, "end": period_end}, [])
        elif fee_gap < -tol:
            add(BreakClass.UNEXPLAINED, "L3", psp, f"{psp}:fees", -fee_gap, fee_gap,
                {"text": f"Fees booked ({fees_booked}) exceed PSP fees ({fee_total})."}, [])

        # --- payout postings vs bank credits
        pay_posts = [x for posts in by_cat[Category.PAYOUT].values() for x in posts]
        arrived_banks = {b.line_id: b for pid, b in arrival.items()
                         if b.line_id and in_period(b.booking_date)
                         and any(p.payout_id == pid and p.psp == psp for p in payouts)}
        for b in list(arrived_banks.values()) + [u for u in unknown_credits
                                                  if cfg.psp_for_counterparty(u.counterparty) == psp]:
            hit = next((x for x in pay_posts if x.amount == -b.amount
                        and abs((x.date - b.booking_date).days) <= 3), None)
            if hit:
                pay_posts.remove(hit)
                if b in unknown_credits:
                    continue
                matches.append(Match("L3", "bank_to_ledger", psp, [b.line_id], [hit.posting_id]))
            elif b not in unknown_credits:
                pay = sum((p.amount for p in payouts if arrival.get(p.payout_id) is b), ZERO)
                add(BreakClass.UNEXPLAINED, "L3", psp, b.line_id, pay, pay,
                    {"text": f"Payout credit of {b.amount} on {b.booking_date} is not booked on the clearing account."},
                    [b.line_id])
        for x in pay_posts:
            add(BreakClass.UNEXPLAINED, "L3", psp, x.posting_id, abs(x.amount), x.amount,
                {"text": f"Payout posting {x.posting_id} ({x.description}) matches no bank credit."},
                [x.posting_id])

        # --- unknown bank credits for this PSP (effect only if booked on the clearing account)
        for u in unknown_credits:
            if cfg.psp_for_counterparty(u.counterparty) != psp:
                continue
            booked = any(x.amount == -u.amount and abs((x.date - u.booking_date).days) <= 3
                         for x in led_p if x.category == Category.PAYOUT)
            add(BreakClass.UNKNOWN_BANK_CREDIT, "L1", psp, u.line_id, u.amount,
                -u.amount if booked else ZERO, {"bank": u, "booked": booked}, [u.line_id])

        # --- the proof
        sales = sum((l.gross for l in lines if l.type == LineType.CHARGE), ZERO)
        refunds = sum((l.gross for l in lines if l.type == LineType.REFUND), ZERO)
        chargebacks = sum((l.net for l in lines if l.type in (LineType.CHARGEBACK,
                                                               LineType.CHARGEBACK_FEE)), ZERO)
        other = sum((l.gross for l in lines if l.type == LineType.ADJUSTMENT), ZERO) + \
            sum((l.net for l in lines if l.type == LineType.RESERVE), ZERO)
        payouts_arrived = -sum((p.amount for p in payouts if p.psp == psp and p.payout_id in arrival
                                and in_period(arrival[p.payout_id].booking_date)), ZERO)
        expected = opening + sales + refunds + chargebacks - fee_total + other + payouts_arrived
        ledger_closing = opening + sum((x.amount for x in led_p if x.category != Category.OPENING), ZERO)
        difference = ledger_closing - expected
        explained = sum((b.proof_effect for b in breaks if b.psp == psp), ZERO)
        unexplained = difference - explained
        if abs(unexplained) > tol:
            add(BreakClass.UNEXPLAINED, "proof", psp, f"{psp}:proof", abs(unexplained), unexplained,
                {"text": f"Clearing account differs by {unexplained} after all classified breaks."}, [])
            explained += unexplained
            unexplained = ZERO
        in_transit = sum((b.amount for b in breaks if b.psp == psp and b.cls == BreakClass.IN_TRANSIT), ZERO)
        cur = next((l.currency for l in lines), cfg.ledger_currency)
        proofs.append(Proof(psp, cur, opening, sales, refunds, chargebacks, -fee_total, other,
                            payouts_arrived, expected, ledger_closing, difference, explained,
                            difference - explained, in_transit))

    n_lines = sum(1 for l in ds.lines if in_period(l.event_date))
    stats = {
        "settlement_lines_in_period": n_lines,
        "payouts_in_period": sum(1 for p in payouts if in_period(p.paid_date)),
        "ledger_postings_in_period": sum(1 for x in ds.ledger if in_period(x.date)),
        "bank_lines_in_period": sum(1 for b in ds.bank if in_period(b.booking_date)),
        "matches": len(matches),
        "breaks": sum(1 for b in breaks if b.cls != BreakClass.IN_TRANSIT),
        "in_transit": sum(1 for b in breaks if b.cls == BreakClass.IN_TRANSIT),
        "unexplained": sum(1 for b in breaks if b.cls == BreakClass.UNEXPLAINED),
    }
    return Result(period_start, period_end, as_of, matches, breaks, proofs, stats)


def _subset(items, target: Decimal, max_k: int):
    if target <= 0:
        return None
    for k in range(1, max_k + 1):
        for combo in combinations(items, k):
            if sum((c.gross for c in combo), ZERO) == target:
                return list(combo)
    return None
