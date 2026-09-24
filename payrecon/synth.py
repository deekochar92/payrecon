"""Synthetic month generator with planted breaks and a ground-truth file.

Writes the files a finance team would download (Stripe CSV, Mollie JSON, Adyen CSV, camt.053,
ledger CSV), so every run also exercises the parsers. The ledger is first built *correctly*,
then specific mistakes are planted; ground_truth.json lists each planted break.
"""
from __future__ import annotations

import calendar
import csv
import json
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from .models import money

Z = Decimal("0.00")
PSPS = ("stripe", "mollie", "adyen")
COUNTERPARTY = {"stripe": "STRIPE PAYMENTS EUROPE LTD", "mollie": "STG MOLLIE PAYMENTS",
                "adyen": "ADYEN N.V."}
CLEARING = {"stripe": "1105", "mollie": "1106", "adyen": "1107"}


@dataclass
class L:  # generator-side settlement line
    psp: str
    id: str
    type: str          # charge refund chargeback chargeback_fee fee
    order: str
    gross: Decimal
    fee: Decimal
    event: date
    ts: str
    ref: str = ""      # PSP payment reference
    orig: Decimal | None = None
    orig_cur: str | None = None
    erp_rate: Decimal | None = None
    payout: str = ""
    fee_parts: tuple = ()
    modref: str = ""
    fx_rate: Decimal | None = None

    @property
    def net(self) -> Decimal:
        return self.gross - self.fee


@dataclass
class P:
    psp: str
    id: str
    paid: date
    arrival: date
    ref: str
    lines: list = field(default_factory=list)
    reserve: Decimal = Z
    trace: str = ""
    costs4: list = field(default_factory=list)   # Mollie cost rows (4-decimal amounts)

    @property
    def amount(self) -> Decimal:
        return sum((l.net for l in self.lines), Z) - self.reserve


def _q(x) -> Decimal:
    return Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def generate(seed: int, out: str | Path, period_start: date = date(2026, 8, 1),
             period_end: date = date(2026, 8, 31), as_of: date = date(2026, 9, 7)) -> dict:
    rng = random.Random(seed)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    hexid = lambda n=14: "".join(rng.choice("0123456789abcdefghijklmnopqrstuvwxyz") for _ in range(n))  # noqa
    start, stop = period_start - timedelta(days=12), as_of - timedelta(days=2)
    order_no = [100000]

    def new_order():
        order_no[0] += 1
        return f"ORD-{order_no[0]}"

    lines: list[L] = []
    charges_by_psp = defaultdict(list)
    used_orders: set[str] = set()   # orders already refunded / disputed
    d = start
    while d <= stop:
        erp_rate = Decimal("1.1700") + Decimal(rng.randint(-150, 150)) / Decimal(10000)
        for psp in PSPS:
            n = {"stripe": rng.randint(18, 30), "mollie": rng.randint(15, 25), "adyen": rng.randint(18, 30)}[psp]
            for _ in range(n):
                amt = _q(Decimal(rng.randint(800, 25000)) / 100)
                ts = f"{d} {rng.randint(7, 22):02d}:{rng.randint(0, 59):02d}:{rng.randint(0, 59):02d}"
                o = new_order()
                if psp == "stripe":
                    if rng.random() < 0.15:
                        psp_rate = (erp_rate * Decimal(str(rng.uniform(0.980, 0.995)))).quantize(Decimal("0.000001"))
                        gross = _q(amt * psp_rate)
                        l = L(psp, "txn_" + hexid(), "charge", o, gross, _q(gross * Decimal("0.029") + Decimal("0.25")),
                              d, ts, "ch_" + hexid(), orig=amt, orig_cur="GBP", erp_rate=erp_rate)
                    else:
                        l = L(psp, "txn_" + hexid(), "charge", o, amt, _q(amt * Decimal("0.015") + Decimal("0.25")),
                              d, ts, "ch_" + hexid())
                elif psp == "mollie":
                    tr = "tr_" + hexid(10)
                    l = L(psp, tr, "charge", o, amt, Z, d, ts, tr)
                else:
                    orig = orig_cur = rate = None
                    gross = amt
                    if rng.random() < 0.10:
                        rate = Decimal(str(round(rng.uniform(0.85, 0.93), 16)))
                        orig, orig_cur = amt, "USD"
                        gross = _q(amt * rate)
                    parts = (Z, _q(gross * Decimal("0.002")), _q(gross * Decimal("0.002")),
                             _q(gross * Decimal("0.008")))
                    l = L(psp, hexid(16).upper(), "charge", o, gross, sum(parts, Z), d, ts, hexid(16).upper(),
                          fee_parts=parts, orig=orig, orig_cur=orig_cur, fx_rate=rate)
                lines.append(l)
                charges_by_psp[psp].append(l)
            # refunds of earlier EUR charges
            for _ in range(rng.choice((0, 0, 1, 1, 2))):
                pool = [c for c in charges_by_psp[psp] if c.event < d and not c.orig_cur and c.order not in used_orders]
                if not pool:
                    continue
                c = rng.choice(pool[-400:])
                used_orders.add(c.order)
                rid = {"stripe": "txn_", "mollie": "re_", "adyen": ""}[psp] + hexid(12)
                lines.append(L(psp, rid, "refund", c.order, -c.gross, Z, d,
                               f"{d} {rng.randint(8, 20):02d}:00:00", c.ref))
        d += timedelta(days=1)

    # chargebacks: 2 per PSP inside the period
    for psp in PSPS:
        for _ in range(2):
            day = period_start + timedelta(days=rng.randint(3, 27))
            pool = [c for c in charges_by_psp[psp] if c.event < day and not c.orig_cur and c.order not in used_orders]
            c = rng.choice(pool[-300:])
            used_orders.add(c.order)
            ts = f"{day} 11:00:00"
            if psp == "stripe":
                lines.append(L(psp, "txn_" + hexid(), "chargeback", c.order, -c.gross, Decimal("15.00"), day, ts, "dp_" + hexid()))
            elif psp == "adyen":
                lines.append(L(psp, hexid(16).upper(), "chargeback", c.order, -c.gross, Z, day, ts, c.ref))
                lines.append(L(psp, hexid(16).upper(), "chargeback_fee", c.order, Z, Decimal("15.00"), day, ts, c.ref,
                               modref="Chargeback fee"))
            else:
                lines.append(L(psp, "chb_" + hexid(10), "chargeback", c.order, -c.gross, Z, day, ts, c.ref))

    # cross-period refunds: refunds in the period for July orders, some in the data, some older
    gt: list[dict] = []
    cross_planted = []
    for psp in ("stripe", "mollie"):
        k = rng.randint(1, 2)
        for i in range(k):
            day = period_start + timedelta(days=rng.randint(1, 10))
            pool = [c for c in charges_by_psp[psp] if c.event < period_start and not c.orig_cur and c.order not in used_orders]
            if i == 0 and pool:
                c = rng.choice(pool)
                used_orders.add(c.order)
                order, amt, ref = c.order, c.gross, c.ref
            else:
                order, amt, ref = f"ORD-0{rng.randint(70000, 79999)}", _q(Decimal(rng.randint(2000, 20000)) / 100), ""
            rid = {"stripe": "txn_", "mollie": "re_"}[psp] + hexid(12)
            l = L(psp, rid, "refund", order, -amt, Z, day, f"{day} 10:00:00", ref)
            lines.append(l)
            cross_planted.append(l)

    # ------------------------------------------------------------ payouts
    payouts: list[P] = []
    by_psp_day = defaultdict(list)
    for l in lines:
        by_psp_day[(l.psp, l.event)].append(l)
    batch = [200]
    d = start
    mollie_bucket: list[L] = []
    stl_n = [0]
    while d <= stop:
        # Stripe: daily payout of day D, paid D+2, arrives D+3
        ls = by_psp_day[("stripe", d)]
        if ls:
            pid = "po_" + hexid(24)
            trace = ("NL" + "".join(rng.choice("0123456789") for _ in range(12))) if rng.random() < 0.5 else ""
            payouts.append(P("stripe", pid, d + timedelta(days=2), d + timedelta(days=3), trace or pid, ls,
                             trace=trace))
        # Adyen: daily batch paid D+1, arrives D+2; monthly invoice deduction on the last day
        ls = list(by_psp_day[("adyen", d)])
        n_ch = sum(1 for l in ls if l.type == "charge")
        if n_ch:
            tf = L("adyen", "TF" + hexid(10).upper(), "fee", "", Z, Decimal("0.11") * n_ch, d,
                   f"{d} 23:15:53", modref=f"Transaction Fees {d:%B %d %Y}")
            ls.append(tf)
            lines.append(tf)
        if (d + timedelta(days=1)).day == 1:
            inv = L("adyen", "INV" + hexid(10).upper(), "fee", "", Z, Decimal("75.00"), d, f"{d} 23:00:00",
                    modref=f"Invoice {d:%Y%m}{rng.randint(100000, 999999)}")
            ls.append(inv)
            lines.append(inv)
        if ls:
            batch[0] += 1
            ref = f"TX{rng.randint(1000000, 9999999)}XT"
            payouts.append(P("adyen", f"adyen-batch-{batch[0]}", d + timedelta(days=1), d + timedelta(days=2), ref, ls))
        # Mollie: settle every 3 days, paid next day, arrives the day after
        mollie_bucket += by_psp_day[("mollie", d)]
        if (d - start).days % 3 == 2 and mollie_bucket:
            stl_n[0] += 1
            paid = d + timedelta(days=1)
            n_pay = sum(1 for l in mollie_bucket if l.type == "charge")
            n_ref = sum(1 for l in mollie_bucket if l.type == "refund")
            cost_rows = []
            for desc, method, cnt, fixed in (("iDEAL", "ideal", n_pay, Decimal("0.29")),
                                             ("Refunds iDEAL", "refund", n_ref, Decimal("0.25"))):
                if cnt:
                    net4 = (fixed * cnt).quantize(Decimal("0.0001"))
                    vat4 = (net4 * Decimal("0.21")).quantize(Decimal("0.0001"))
                    cost_rows.append({"description": desc, "method": method, "count": cnt, "fixed": fixed,
                                      "net": net4, "vat": vat4, "gross": net4 + vat4})
            costs = _q(sum((c["gross"] for c in cost_rows), Decimal("0")))
            fee_line = L("mollie", "", "fee", "", Z, costs, paid, f"{paid} 06:00:00")
            sid = "stl_" + hexid(10)
            fee_line.id = f"{sid}-costs"
            lines.append(fee_line)
            ref = f"1234567.{paid:%y%m}.{stl_n[0]:02d}"
            payouts.append(P("mollie", sid, paid, paid + timedelta(days=1), ref, mollie_bucket + [fee_line],
                             costs4=cost_rows))
            mollie_bucket = []
        d += timedelta(days=1)
    payouts = [p for p in payouts if p.paid <= as_of]
    for p in payouts:
        for l in p.lines:
            l.payout = p.id
    exported = {l.id for p in payouts for l in p.lines}
    lines = [l for l in lines if l.id in exported]
    in_p = lambda x: period_start <= x <= period_end  # noqa

    # ------------------------------------------------------------ planted payout-level breaks
    mid = [p for p in payouts if date(2026, 8, 6) <= p.paid <= date(2026, 8, 22)]
    adyen_mid = [p for p in mid if p.psp == "adyen"]
    integ = rng.choice(adyen_mid)
    integ.reserve = Decimal("500.00")
    gt.append({"class": "payout_integrity", "psp": "adyen", "key": integ.id, "amount": "500.00"})
    mism = rng.choice([p for p in mid if p.psp in ("mollie", "adyen") and p is not integ])
    missing = rng.choice([p for p in mid if p.psp in ("stripe", "mollie") and p is not mism])
    mollie_mid = [p for p in payouts if p.psp == "mollie" and date(2026, 8, 3) <= p.paid <= date(2026, 8, 26)
                  and p not in (mism, missing)]
    pair = None
    for a, b in zip(mollie_mid, mollie_mid[1:]):
        if (b.arrival - a.paid).days <= 5 and rng.random() < 0.5:
            pair = (a, b)
            break
    if pair is None and len(mollie_mid) > 1:
        pair = (mollie_mid[0], mollie_mid[1])

    # ------------------------------------------------------------ bank statement
    bank: list[dict] = []
    bn = [0]

    def bank_line(d, amt, cp, rmt):
        bn[0] += 1
        row = {"id": f"B{seed:03d}{bn[0]:05d}", "date": d, "amount": amt, "cp": cp, "rmt": rmt}
        bank.append(row)
        return row

    bank_start = period_start
    for p in payouts:
        if p is missing or (pair and p in pair) or not (bank_start <= p.arrival <= as_of):
            continue
        amt = p.amount - (Decimal("2.50") if p is mism else Z)
        if p.psp == "stripe":
            rmt = f"STRIPE {p.trace}" if p.trace else "STRIPE PAYMENTS EUROPE"
        elif p.psp == "mollie":
            rmt = f"Mollie uitbetaling {p.ref}"
        else:
            rmt = f"{p.ref} batch {p.id.rsplit('-', 1)[1]}, DemoShopEUR"
        bank_line(p.arrival, amt, COUNTERPARTY[p.psp], rmt)
    if pair:
        bank_line(pair[1].arrival, pair[0].amount + pair[1].amount, COUNTERPARTY["mollie"], "MOLLIE UITBETALING")
    unk_amt = _q(Decimal(rng.randint(20000, 90000)) / 100)
    unk = bank_line(period_start + timedelta(days=rng.randint(8, 20)), unk_amt, COUNTERPARTY["stripe"], "STRIPE TRANSFER")
    for i in range(30):  # noise
        dd = period_start + timedelta(days=rng.randint(0, 36))
        if rng.random() < 0.5:
            bank_line(dd, -_q(Decimal(rng.randint(5000, 500000)) / 100), rng.choice(["KPN BV", "BELASTINGDIENST", "PAYROLL"]), "Incasso")
        else:
            bank_line(dd, _q(Decimal(rng.randint(5000, 300000)) / 100), rng.choice(["CUSTOMER A BV", "RETAILER X"]), "Factuur")
    bank.sort(key=lambda r: (r["date"], r["id"]))

    gt.append({"class": "amount_mismatch", "psp": mism.psp, "key": mism.id, "amount": "2.50"})
    gt.append({"class": "missing_payout", "psp": missing.psp, "key": missing.id, "amount": str(missing.amount)})
    gt.append({"class": "unknown_bank_credit", "psp": "stripe", "key": unk["id"], "amount": str(unk_amt)})
    for p in payouts:
        # Stripe exports only the expected arrival date, so a Stripe payout arriving after period
        # end is simply still at Stripe from the engine's point of view: not "in transit".
        if in_p(p.paid) and p.arrival > period_end and p is not missing and p.psp != "stripe":
            gt.append({"class": "in_transit", "psp": p.psp, "key": p.id, "amount": str(p.amount)})

    # ------------------------------------------------------------ ledger (correct first)
    ledger: list[dict] = []
    en = [0]

    def post(psp, d, amt, offset, desc, ref):
        en[0] += 1
        row = {"entry_id": f"J{en[0]:06d}", "date": d, "account": CLEARING[psp], "offset": offset,
               "desc": desc, "ref": ref, "amount": amt}
        ledger.append(row)
        return row

    def fee_of(l: L) -> Decimal:
        if l.type in ("charge", "refund"):
            return l.fee
        if l.type == "fee":
            return l.fee
        return Z

    arrival_by_line = {l.id: p.arrival for p in payouts for l in p.lines}
    for psp in PSPS:
        opening = sum((l.net for l in lines if l.psp == psp and l.event < period_start
                       and arrival_by_line[l.id] >= period_start), Z)
        # reserve withheld on the integrity payout is still an asset in clearing; no opening effect
        post(psp, period_start - timedelta(days=1), opening, "", "Beginsaldo", "")

    sale_rows = {}
    adyen_days = defaultdict(list)
    for l in lines:
        if not in_p(l.event):
            continue
        if l.type == "charge":
            if l.psp == "adyen":
                adyen_days[l.event].append(l)
            else:
                amt = _q(l.orig * l.erp_rate) if l.orig_cur else l.gross
                sale_rows[l.order] = post(l.psp, l.event, amt, "1300", f"Verkoop order {l.order}", l.order)
    adyen_day_rows = {}
    for d, ls in sorted(adyen_days.items()):
        adyen_day_rows[d] = post("adyen", d, sum((l.gross for l in ls), Z), "1300", f"Verkoop Adyen {d}", f"ADYEN-{d}")
    refund_rows = {}
    for l in lines:
        if in_p(l.event) and l.type == "refund":
            refund_rows[l.id] = post(l.psp, l.event, l.gross, "1300", f"Creditnota order {l.order}", l.order)
    cb_groups = defaultdict(list)
    for l in lines:
        if in_p(l.event) and l.type in ("chargeback", "chargeback_fee"):
            cb_groups[(l.psp, l.order)].append(l)
    cb_rows = {}
    for (psp, order), ls in cb_groups.items():
        cb_rows[(psp, order)] = post(psp, ls[0].event, sum((l.net for l in ls), Z), "4420",
                                     f"Chargeback order {order}", order)
    fee_rows = {}
    for psp in PSPS:
        tot = sum((fee_of(l) for l in lines if l.psp == psp and in_p(l.event)), Z)
        fee_rows[psp] = post(psp, period_end, -tot, "4410", f"Transactiekosten {psp.title()} augustus 2026", "")
    for r in bank:
        psp = next((k for k, v in COUNTERPARTY.items() if v == r["cp"]), None)
        if psp and in_p(r["date"]) and r["amount"] > 0:
            post(psp, r["date"], -r["amount"], "1100", f"Uitbetaling {psp.title()}", "")

    # ------------------------------------------------------------ planted booking mistakes
    fee_psp = rng.choice(PSPS)
    fr = fee_rows[fee_psp]
    full = -fr["amount"]
    if rng.random() < 0.5:
        ledger.remove(fr)
        gap = full
    else:
        booked = _q(full * Decimal("0.6"))
        fr["amount"] = -booked
        gap = full - booked
    gt.append({"class": "fee_unbooked", "psp": fee_psp, "key": fee_psp, "amount": str(gap)})

    period_refunds = [l for l in lines if in_p(l.event) and l.type == "refund" and l not in cross_planted]
    same_period = [l for l in period_refunds
                   if any(c.order == l.order and c.event >= period_start for c in charges_by_psp[l.psp])]
    for l in rng.sample(same_period, min(len(same_period), rng.randint(1, 2))):
        ledger.remove(refund_rows[l.id])
        gt.append({"class": "refund_unbooked", "psp": l.psp, "key": l.order, "amount": str(-l.gross)})
    for l in cross_planted:
        ledger.remove(refund_rows[l.id])
        gt.append({"class": "refund_cross_period", "psp": l.psp, "key": l.order, "amount": str(-l.gross)})

    (cbk, cbrow) = rng.choice(sorted(cb_rows.items(), key=lambda kv: kv[0]))
    ledger.remove(cbrow)
    gt.append({"class": "chargeback_unbooked", "psp": cbk[0], "key": cbk[1], "amount": str(-cbrow["amount"])})

    eur_orders = [l for l in lines if in_p(l.event) and l.type == "charge" and l.psp != "adyen"
                  and not l.orig_cur and l.order not in used_orders]
    picks = rng.sample(eur_orders, 5)
    for l in picks[:rng.randint(1, 3)]:
        ledger.remove(sale_rows[l.order])
        gt.append({"class": "sale_unbooked", "psp": l.psp, "key": l.order, "amount": str(l.gross)})
    for l in picks[3:3 + rng.randint(1, 2)]:
        row = dict(sale_rows[l.order])
        en[0] += 1
        row["entry_id"] = f"J{en[0]:06d}"
        ledger.append(row)
        gt.append({"class": "duplicate_posting", "psp": l.psp, "key": l.order, "amount": str(row["amount"])})
    # one Adyen order missing from a daily total
    day = rng.choice(sorted(adyen_days))
    victim = rng.choice([l for l in adyen_days[day] if l.order not in used_orders])
    adyen_day_rows[day]["amount"] -= victim.gross
    gt.append({"class": "sale_unbooked", "psp": "adyen", "key": victim.order, "amount": str(victim.gross)})

    fx = sum((_q(l.orig * l.erp_rate) - l.gross for l in lines
              if in_p(l.event) and l.type == "charge" and l.erp_rate), Z)
    if fx:
        gt.append({"class": "fx_variance", "psp": "stripe", "key": "stripe:GBP", "amount": str(abs(fx))})

    # ------------------------------------------------------------ write files
    _write_stripe(out / "stripe_payout_reconciliation.csv", [p for p in payouts if p.psp == "stripe"])
    _write_mollie(out / "mollie_settlements.json", [p for p in payouts if p.psp == "mollie"])
    _write_adyen(out / "adyen_settlement_details.csv", [p for p in payouts if p.psp == "adyen"])
    _write_camt(out / "bank_camt053.xml", bank, period_start, as_of, seed)
    _write_ledger(out / "ledger_export.csv", ledger)
    _write_exact(out / "exact_transactionlines.json", ledger, rng)
    _write_exact_csv(out / "exact_transactions.csv", ledger)
    truth = {"seed": seed, "period_start": str(period_start), "period_end": str(period_end),
             "as_of": str(as_of), "breaks": gt,
             "many_to_one": [p.id for p in pair] if pair else []}
    (out / "ground_truth.json").write_text(json.dumps(truth, indent=2))
    return truth


# ---------------------------------------------------------------- writers
def _write_stripe(path, payouts):
    """payout_reconciliation.itemized.7: default columns + the optional ones we use (alphabetical, as in the docs)."""
    cols = ["automatic_payout_effective_at", "automatic_payout_id", "available_on", "balance_transaction_id",
            "charge_id", "created", "currency", "customer_facing_amount", "customer_facing_currency", "description",
            "fee", "gross", "net", "payment_metadata[order_id]", "reporting_category", "source_id", "trace_id",
            "trace_id_status"]
    cat = {"charge": "charge", "refund": "refund", "chargeback": "dispute"}
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for p in payouts:
            for l in p.lines:
                cf_amt = l.orig if l.orig_cur else abs(l.gross)
                w.writerow([f"{p.arrival} 00:00:00", p.id, f"{p.paid} 00:00:00", l.id,
                            l.ref if l.type == "charge" else "", l.ts, "eur", cf_amt,
                            (l.orig_cur or "EUR").lower(), f"Order {l.order}", l.fee, l.gross, l.net, l.order,
                            cat[l.type], l.ref, p.trace, "supported" if p.trace else "unsupported"])


def _write_mollie(path, payouts):
    """Settlement objects as returned by GET /v2/settlements/{id}, with the list endpoints'
    payments / refunds / chargebacks embedded (the snapshot our connector stores)."""
    out = []
    for p in payouts:
        pays, refs, cbs = [], [], []
        for l in p.lines:
            iso = l.ts.replace(" ", "T") + "+00:00"
            if l.type == "charge":
                pays.append({"resource": "payment", "id": l.id, "mode": "live",
                             "amount": {"value": str(l.gross), "currency": "EUR"},
                             "description": f"Order #{l.order}", "method": "ideal", "status": "paid",
                             "metadata": json.dumps({"order_id": l.order}), "createdAt": iso, "paidAt": iso,
                             "settlementId": p.id})
            elif l.type == "refund":
                refs.append({"resource": "refund", "id": l.id, "mode": "live", "description": "Order",
                             "amount": {"value": str(-l.gross), "currency": "EUR"},
                             "settlementAmount": {"value": str(l.gross), "currency": "EUR"},
                             "status": "refunded", "metadata": {"order_id": l.order}, "paymentId": l.ref,
                             "settlementId": p.id, "createdAt": iso})
            elif l.type == "chargeback":
                cbs.append({"resource": "chargeback", "id": l.id,
                            "amount": {"value": str(-l.gross), "currency": "EUR"},
                            "settlementAmount": {"value": str(l.gross), "currency": "EUR"},
                            "reason": {"code": "AC01", "description": "Account identifier incorrect"},
                            "paymentId": l.ref, "settlementId": p.id, "createdAt": iso, "reversedAt": None,
                            "mode": "live"})
        pay_sum = sum((l.gross for l in p.lines if l.type == "charge"), Z)
        ref_sum = sum((l.gross for l in p.lines if l.type == "refund"), Z)
        revenue = [{"description": "iDEAL", "method": "ideal", "count": len(pays),
                    "amountNet": {"currency": "EUR", "value": f"{pay_sum:.4f}"}, "amountVat": None,
                    "amountGross": {"currency": "EUR", "value": f"{pay_sum:.4f}"}}]
        if refs:
            revenue.append({"description": "Refunds iDEAL", "method": "refund", "count": len(refs),
                            "amountNet": {"currency": "EUR", "value": f"{ref_sum:.4f}"}, "amountVat": None,
                            "amountGross": {"currency": "EUR", "value": f"{ref_sum:.4f}"}})
        costs = [{"description": c["description"], "method": c["method"], "count": c["count"],
                  "rate": {"fixed": {"currency": "EUR", "value": f"{c['fixed']:.4f}"}, "percentage": None},
                  "amountNet": {"currency": "EUR", "value": f"{c['net']:.4f}"},
                  "amountVat": {"currency": "EUR", "value": f"{c['vat']:.4f}"},
                  "amountGross": {"currency": "EUR", "value": f"{c['gross']:.4f}"}} for c in p.costs4]
        inv = "inv_" + p.id[4:]
        ts = f"{p.paid}T06:00:00+00:00"
        out.append({"resource": "settlement", "id": p.id, "reference": p.ref, "createdAt": ts, "status": "paidout",
                    "amount": {"currency": "EUR", "value": str(p.amount)}, "balanceId": "bal_DemoShop01",
                    "invoiceId": inv,
                    "periods": {str(p.paid.year): {f"{p.paid.month:02d}": {"revenue": revenue, "costs": costs,
                                                                           "invoiceId": inv}}},
                    "settledAt": ts,
                    "_embedded": {"payments": pays, "refunds": refs, "chargebacks": cbs}})
    Path(path).write_text(json.dumps({"settlements": out}, indent=1))


ADYEN_HEADER = ("Company Account,Merchant Account,Psp Reference,Merchant Reference,Payment Method,Creation Date,"
                "TimeZone,Creation Date (AMS),Type,Modification Reference,Gross Currency,Gross Debit (GC),"
                "Gross Credit (GC),Exchange Rate,Net Currency,Net Debit (NC),Net Credit (NC),Commission (NC),"
                "Markup (NC),Scheme Fees (NC),Interchange (NC),DCC Markup (NC),Advanced (NC),Advancement Code,"
                "Advancement Batch,Booking Type,Payment Method Variant,Batch Number,Reserved1,Reserved2,Reserved3,"
                "Reserved4,Reserved5,Reserved6,Reserved7,Reserved8,Reserved9,Reserved10,Acquirer,"
                "Modification Merchant Reference,Split Settlement,Booking Date,Booking Date TimeZone,"
                "Booking Date (AMS),AdditionalType,Issuer Country,Shopper Country,Clearing Network,Terminal ID,"
                "Tender Reference,Merchant Order Reference,Metadata,Pos Transaction Date,"
                "Pos Transaction Date TimeZone,Store,Dispute Reference,Register Booking Type,ARN,Shopper Reference,"
                "Payment Transaction Group,Settlement Flow,Split Payment Data,Authorisation Code,Card Number"
                ).split(",")


def _write_adyen(path, payouts):
    """Settlement details report, extended header exactly as in Adyen's published sample file."""
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ADYEN_HEADER)
        w.writeheader()
        for p in payouts:
            batch = p.id.rsplit("-", 1)[1]
            for l in p.lines:
                r = {"Company Account": "DemoCompany", "Merchant Account": "DemoShopEUR", "Creation Date": l.ts,
                     "TimeZone": "CEST", "Creation Date (AMS)": l.ts, "Net Currency": "EUR", "Batch Number": batch,
                     "Booking Date": l.ts, "Booking Date TimeZone": "CEST", "Booking Date (AMS)": l.ts}
                if l.type in ("charge", "refund", "chargeback"):
                    r.update({"Psp Reference": l.ref if l.type == "charge" else l.id[:16],
                              "Merchant Reference": l.order, "Payment Method": "visa",
                              "Modification Reference": l.id[:16] if l.type == "charge" else l.ref,
                              "Gross Currency": l.orig_cur or "EUR",
                              "Exchange Rate": str(l.fx_rate) if l.fx_rate else "1.0",
                              "Payment Method Variant": "visa", "Acquirer": "DemoAcquirer"})
                    gc_amt = l.orig if l.orig_cur else abs(l.gross)
                if l.type == "charge":
                    c, m, sch, i = l.fee_parts
                    r.update({"Type": "Settled", "Gross Credit (GC)": gc_amt, "Net Credit (NC)": l.net,
                              "Commission (NC)": c, "Markup (NC)": m, "Scheme Fees (NC)": sch,
                              "Interchange (NC)": i, "AdditionalType": "FundsRelease"})
                elif l.type == "refund":
                    r.update({"Type": "Refunded", "Gross Debit (GC)": gc_amt, "Net Debit (NC)": -l.net})
                elif l.type == "chargeback":
                    r.update({"Type": "Chargeback", "Gross Debit (GC)": gc_amt, "Net Debit (NC)": -l.net})
                elif l.type == "chargeback_fee":
                    r.update({"Type": "Fee", "Merchant Reference": l.order, "Modification Reference": l.modref,
                              "Net Debit (NC)": l.fee})
                elif l.type == "fee":
                    typ = "InvoiceDeduction" if l.modref.startswith("Invoice") else "Fee"
                    r.update({"Type": typ, "Modification Reference": l.modref, "Net Debit (NC)": l.fee})
                w.writerow(r)
            w.writerow({"Company Account": "DemoCompany", "Merchant Account": "DemoShopEUR",
                        "Creation Date": f"{p.paid} 06:00:00", "TimeZone": "CEST",
                        "Creation Date (AMS)": f"{p.paid} 06:00:00", "Type": "MerchantPayout",
                        "Modification Reference": f"{p.ref} batch {batch}, DemoShopEUR",
                        "Net Currency": "EUR", "Net Debit (NC)": p.amount, "Batch Number": batch})


def _write_camt(path, bank, start, end, seed):
    """camt.053.001.02 following the Dutch Payments Association implementation guideline structure."""
    opening = Decimal("25000.00")
    in_rng = [r for r in bank if start <= r["date"] <= end]
    closing = opening + sum((r["amount"] for r in in_rng), Z)
    ntries = []
    for r in in_rng:
        amt = r["amount"]
        credit = amt > 0
        ind = "CRDT" if credit else "DBIT"
        party, acct = ("Dbtr", "DbtrAcct") if credit else ("Cdtr", "CdtrAcct")
        fam = "RCDT" if credit else "ICDT"
        ntries.append(f"""   <Ntry>
    <Amt Ccy="EUR">{abs(amt)}</Amt>
    <CdtDbtInd>{ind}</CdtDbtInd>
    <Sts>BOOK</Sts>
    <BookgDt><Dt>{r['date']}</Dt></BookgDt>
    <ValDt><Dt>{r['date']}</Dt></ValDt>
    <AcctSvcrRef>{r['id']}</AcctSvcrRef>
    <BkTxCd><Domn><Cd>PMNT</Cd><Fmly><Cd>{fam}</Cd><SubFmlyCd>ESCT</SubFmlyCd></Fmly></Domn></BkTxCd>
    <NtryDtls><TxDtls>
     <Refs><EndToEndId>{r['id']}E2E</EndToEndId></Refs>
     <AmtDtls><TxAmt><Amt Ccy="EUR">{abs(amt)}</Amt></TxAmt></AmtDtls>
     <RltdPties><{party}><Nm>{r['cp']}</Nm></{party}><{acct}><Id><IBAN>NL02ABNA0123456789</IBAN></Id></{acct}></RltdPties>
     <RmtInf><Ustrd>{r['rmt']}</Ustrd></RmtInf>
    </TxDtls></NtryDtls>
   </Ntry>""")
    bal = lambda code, amt, d: (f'   <Bal><Tp><CdOrPrtry><Cd>{code}</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">{abs(amt)}</Amt>'  # noqa
                                f'<CdtDbtInd>{"CRDT" if amt >= 0 else "DBIT"}</CdtDbtInd><Dt><Dt>{d}</Dt></Dt></Bal>')
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
 <BkToCstmrStmt>
  <GrpHdr><MsgId>DEMO{seed:04d}{end:%Y%m%d}</MsgId><CreDtTm>{end}T08:00:00</CreDtTm></GrpHdr>
  <Stmt>
   <Id>DEMO{seed:04d}-{start:%Y%m%d}</Id>
   <ElctrncSeqNb>{start:%j}</ElctrncSeqNb>
   <CreDtTm>{end}T08:00:00</CreDtTm>
   <Acct><Id><IBAN>NL91ABNA0417164300</IBAN></Id><Ccy>EUR</Ccy></Acct>
{bal("OPBD", opening, start)}
{bal("CLBD", closing, end)}
{chr(10).join(ntries)}
  </Stmt>
 </BkToCstmrStmt>
</Document>
"""
    Path(path).write_text(xml)


def _write_ledger(path, ledger):
    ledger = sorted(ledger, key=lambda r: (r["date"], r["entry_id"]))
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["entry_id", "date", "account", "offset_account", "description", "reference",
                    "debit", "credit", "currency"])
        for r in ledger:
            a = r["amount"]
            w.writerow([r["entry_id"], r["date"], r["account"], r["offset"], r["desc"], r["ref"],
                        a if a > 0 else "", -a if a < 0 else "", "EUR"])


GL_NAMES = {"1100": "Bank", "1105": "Tussenrekening Stripe", "1106": "Tussenrekening Mollie",
            "1107": "Tussenrekening Adyen", "1300": "Debiteuren", "1520": "Te vorderen btw",
            "4410": "Transactiekosten PSP", "4420": "Chargebacks", "0999": "Beginbalans"}


def _exact_entries(ledger):
    """Each ledger row as one Exact entry: (entry number, journal type, journal code, journal name,
    [(gl code, amount), ...]) with the clearing line first and its offset line(s) after it."""
    for n, r in enumerate(sorted(ledger, key=lambda r: (r["date"], r["entry_id"])), start=1):
        off = r["offset"] or "0999"
        typ, jc, jd = (10, "90", "Memoriaal") if not r["offset"] else \
            ((40, "20", "Bank") if off == "1100" else (90, "90", "Memoriaal"))
        amt = r["amount"]
        offsets = [(off, -amt)]
        if off == "4410" and r["account"] == CLEARING["mollie"]:
            net = _q(-amt / Decimal("1.21"))
            offsets = [("4410", net), ("1520", -amt - net)]
        yield r, 26000000 + n, typ, jc, jd, [(r["account"], amt)] + offsets


def _write_exact(path, ledger, rng):
    """Exact Online REST financialtransaction/TransactionLines, OData v2 JSON. Each ledger row becomes one
    entry with the clearing line and its offset line(s). Dates as /Date(ms)/; AmountDC debit positive."""
    import uuid
    rows = []
    for r, entry_no, typ, jc, jd, lines in _exact_entries(ledger):
        eid = str(uuid.UUID(int=rng.getrandbits(128)))
        ms = calendar.timegm(r["date"].timetuple()) * 1000   # UTC midnight, as Exact returns date-only fields
        for ln, (code, a) in enumerate(lines, start=1):
            rows.append({"ID": str(uuid.UUID(int=rng.getrandbits(128))), "EntryID": eid,
                         "EntryNumber": entry_no, "LineNumber": ln, "Date": f"/Date({ms})/",
                         "FinancialYear": r["date"].year, "FinancialPeriod": r["date"].month,
                         "JournalCode": jc, "JournalDescription": jd, "Type": typ,
                         "GLAccountCode": code, "GLAccountDescription": GL_NAMES.get(code, code),
                         "AmountDC": float(a), "AmountFC": float(a), "Currency": "EUR",
                         "Description": r["desc"], "YourRef": r["ref"] or None, "Status": 50,
                         "Division": 1234567})
    Path(path).write_text(json.dumps({"d": {"results": rows}}, indent=1))


def _nl_amount(a: Decimal) -> str:
    """Exact NL export format: thousands '.', decimals ',', negatives with a leading space."""
    s = f"{abs(a):,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f" -{s}" if a < 0 else s


def _write_exact_csv(path, ledger):
    """Exact Online Import/Export > Transactions CSV export, byte-for-byte in the layout of the trial
    export in tests/fixtures: UTF-16 LE with BOM, tab-separated, all fields quoted, the default column
    set (no YourRef, no offset account), dd-mm-yyyy dates, NL amounts, a non-breaking space in the
    period column."""
    cols = ["ReportingYearPeriod", "EntryDate", "EntryNumber", "GLAccountCodeDescriptionCode",
            "GLAccountCodeDescriptionDescription", "Description", "AccountCodeNameCode",
            "AccountCodeNameDescription", "AmountDC"]
    with open(path, "w", newline="", encoding="utf-16") as f:
        w = csv.writer(f, delimiter="\t", quoting=csv.QUOTE_ALL, lineterminator="\r\n")
        w.writerow(cols)
        for r, entry_no, _typ, _jc, _jd, lines in _exact_entries(ledger):
            d = r["date"]
            for code, a in lines:
                w.writerow([f"{d.year}\xa0-\xa0{d.month}", f"{d:%d-%m-%Y}", entry_no, code,
                            GL_NAMES.get(code, code), r["desc"], "", "", _nl_amount(a)])
