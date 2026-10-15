"""Parsers against verbatim rows, objects and files from the providers' own documentation and samples.

Sources:
- Adyen docs example rows: docs.adyen.com/reporting/settlement-reconciliation/transaction-level/settlement-details-report
  (Batch Number filled in as 4 so rows group; the docs leave it blank in some rows)
- Adyen published sample: 1.1_SAMPLE_settlement_detail_report_batch_134_2023_migration.csv, the whole file
  (Balancetransfer, Settled in EUR and USD, Fee rows; it has no Refunded or MerchantPayout rows)
- Mollie: settlement example from docs.mollie.com/reference/get-settlement, refund and chargeback examples
  from the list endpoints, embedded under _embedded (as our connector stores them)
- ABN AMRO: "camt053 voorbeeldbestand" zip from abnamro.nl (13 entries: SCT, iDEAL, batches, SDD, reject,
  return). Verbatim except for two unclosed <Rsn> tags in the original, see the comment in the fixture.
- Exact Online: Import/Export > Transactions CSV and > General ledger accounts CSV, exported from the
  "Exact Online Sample Administration" of a trial (UTF-16, tab-separated, Dutch locale).
"""
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from payrecon.config import Config
from payrecon.models import Category, LineType
from payrecon.parsers import (parse_adyen, parse_camt053, parse_exact_csv, parse_mollie,
                              read_exact_export)

F = Path(__file__).parent / "fixtures"


def test_adyen_docs_example():
    lines, payouts = parse_adyen(F / "adyen_docs_example.csv")
    by = {l.type: l for l in lines}
    s = by[LineType.CHARGE]
    assert (s.gross, s.fee, s.net, s.currency) == (Decimal("5.00"), Decimal("0.12"), Decimal("4.88"), "GBP")
    cb = by[LineType.CHARGEBACK]
    assert (cb.gross, cb.fee, cb.net) == (Decimal("-349.99"), Decimal("7.50"), Decimal("-357.49"))
    assert by[LineType.FEE].net == Decimal("-1.46")
    assert len(payouts) == 1 and payouts[0].amount == Decimal("1842.21")
    assert payouts[0].bank_reference == "TX4313726XT" and payouts[0].paid_date == date(2013, 6, 11)


def test_adyen_published_sample_full_batch():
    lines, payouts = parse_adyen(F / "adyen_official_sample.csv")
    settled = [l for l in lines if l.type == LineType.CHARGE]
    assert len(settled) == 58 and not payouts
    usd = next(l for l in settled if l.psp_reference == "ZVA14XO8S0GYIJU2")
    # USD 5.00 at 0.89694 -> EUR 4.48 gross, 0.09 fees, 4.39 net
    assert (usd.gross, usd.fee, usd.net) == (Decimal("4.48"), Decimal("0.09"), Decimal("4.39"))
    assert (usd.original_amount, usd.original_currency) == (Decimal("5.00"), "USD")
    assert usd.event_date == date(2023, 7, 31)
    eur = next(l for l in settled if l.psp_reference == "X4J8X927MZNPIFY2")
    assert (eur.gross, eur.fee, eur.net, eur.original_currency) == (Decimal("5.00"), Decimal("0.09"), Decimal("4.91"), None)
    bt = [l for l in lines if l.type == LineType.BALANCE_TRANSFER]
    assert sorted(l.net for l in bt) == [Decimal("-4015315.41"), Decimal("4014796.34")]
    fees = sorted(l.fee for l in lines if l.type == LineType.FEE)
    assert fees == [Decimal("0.18"), Decimal("2.46"), Decimal("3.56")]
    # the batch is closed with no payout: carried in + settled net - fees - carried out = 0.00
    assert sum(l.net for l in lines) == Decimal("0.00")
    assert len({l.line_id for l in lines}) == len(lines)


def test_mollie_docs_settlement():
    lines, payouts = parse_mollie(F / "mollie_docs_settlement.json")
    assert payouts[0].amount == Decimal("39.75") and payouts[0].bank_reference == "1234567.2404.03"
    fee = next(l for l in lines if l.type == LineType.FEE)
    assert fee.fee == Decimal("3.15")                       # 2.5410 + 0.6050 = 3.1460 -> 3.15
    pay = next(l for l in lines if l.type == LineType.CHARGE)
    assert pay.merchant_reference == "12345"                 # metadata is a JSON string
    ref = next(l for l in lines if l.type == LineType.REFUND)
    assert ref.gross == Decimal("-5.95") and ref.merchant_reference == "12345"   # via paymentId
    cb = next(l for l in lines if l.type == LineType.CHARGEBACK)
    assert cb.gross == Decimal("-35.07")                     # settlement currency, not the USD amount


def test_abnamro_camt053_sample():
    bank = parse_camt053(F / "abnamro_camt053_sample.xml")
    assert len(bank) == 13
    assert len({b.line_id for b in bank}) == 13              # AcctSvcrRef repeats; line ids must not
    by = {b.line_id: b for b in bank}
    ideal = by["3922000TRP7K6HAZ0BI"]
    assert (ideal.amount, ideal.counterparty) == (Decimal("1.00"), "ING Bank")
    assert "Mud Masters" in ideal.remittance and ideal.bank_reference == "01-04-2013 21:01 0050001248302363"
    # no NtryDtls at all: the only text is AddtlNtryInf
    assert by["2102830989503100038"].remittance == "11.11.111.111 Naam Adres 7 2960 Dorp"
    # structured creditor reference (acceptgiro) instead of Ustrd
    assert by["3095D4322561460S0PS"].remittance == "1234567812345678"
    # batch entry: booked amount is the batch total
    assert by["3095D4322561460S0PS-2"].amount == Decimal("10.00")
    # debits are negative; SDD return of 921.00
    assert by["GB030000738195160AO"].amount == Decimal("-921.00")
    assert by["3088J0537755115S0EC"].counterparty == "Naam" and by["3088J0537755115S0EC"].amount == Decimal("-1.00")
    assert all(b.currency == "EUR" for b in bank)
    assert {b.booking_date for b in bank} == {date(2013, 4, 2), date(2012, 4, 2)}


def test_camt053_skips_pending_entries(tmp_path):
    xml = (F / "abnamro_camt053_sample.xml").read_text(encoding="utf-8")
    xml = xml.replace("<Sts>BOOK</Sts>", "<Sts>PDNG</Sts>", 1)
    p = tmp_path / "c.xml"
    p.write_text(xml, encoding="utf-8")
    assert len(parse_camt053(p)) == 12


def test_exact_transactions_csv_export():
    # treat the ING bank account of the sample administration as the account under reconciliation
    cfg = Config(clearing_accounts={"ing": "1021"},
                 offset_categories={"1300": "sale_or_refund", "1600": "fee"})
    posts = parse_exact_csv(F / "exact_transactions_export.csv", cfg)
    assert len(posts) == 47 and {p.account for p in posts} == {"1021"}
    by = {p.posting_id: p for p in posts}
    # UTF-16, tab-separated, "21.078,00" and " -55.000,00", dd-mm-yyyy
    a = by["26300001-1"]
    assert (a.amount, a.date, a.description) == (Decimal("21078.00"), date(2026, 1, 31), "Factuur januari")
    assert by["26300001-2"].amount == Decimal("-55000.00")
    # a 17-line bank entry: each bank line gets the offset that mirrors its amount (1300 for the
    # 21,078.00 receipt -> sale; 1600 for the -150.00 KPN payment -> "fee" in this test mapping)
    assert a.category == Category.SALE
    assert by["26300001-12"].amount == Decimal("-150.00") and by["26300001-12"].category == Category.FEE
    assert all(p.currency == "EUR" for p in posts)


def test_exact_csv_amounts_and_entries_balance():
    rows = read_exact_export(F / "exact_transactions_export.csv")
    assert len(rows) == 351
    from payrecon.parsers import _exact_amount
    totals = {}
    for r in rows:
        totals[r["EntryNumber"]] = totals.get(r["EntryNumber"], Decimal("0")) + _exact_amount(r["AmountDC"])
    assert all(v == 0 for v in totals.values()), {k: v for k, v in totals.items() if v}
    assert _exact_amount("1,234.56") == Decimal("1234.56") and _exact_amount("1234.56") == Decimal("1234.56")
    assert _exact_amount("1.078") == Decimal("1078.00") and _exact_amount("1,07") == Decimal("1.07")
    assert _exact_amount(" -0,71") == Decimal("-0.71")


def test_exact_csv_optional_columns(tmp_path):
    """The column set is user-chosen: OffsetGLCode, TransactionType, YourRef and LineNumber are honoured."""
    p = tmp_path / "t.csv"
    p.write_text("EntryNumber;LineNumber;EntryDate;GLAccountCode;OffsetGLCode;TransactionType;Description;YourRef;AmountDC\n"
                 "1;1;01-08-2026;1105;1300;20;Verkoop;ORD-7;100,00\n"
                 "1;2;01-08-2026;1300;1105;20;Verkoop;ORD-7;-100,00\n"
                 "2;1;01-01-2026;1105;;10;Beginbalans;;50,00\n", encoding="utf-8")
    posts = parse_exact_csv(p, Config())
    assert [(x.posting_id, x.category, x.reference) for x in posts] == \
        [("1-1", Category.SALE, "ORD-7"), ("2-1", Category.OPENING, "")]


def test_sample_tenant_config_matches_exact_chart():
    """Every account in config/exact_sample_tenant.json exists in the sample administration's chart,
    except the PSP clearing accounts and the reserve account, which a tenant creates."""
    cfg = Config.load(Path(__file__).parent.parent / "config" / "exact_sample_tenant.json")
    chart = {r["Code"]: r["DescriptionDescription"] for r in read_exact_export(F / "exact_glaccounts_export.csv")}
    assert len(chart) == 91 and chart["1021"] == "ING bank"
    to_create = set(cfg.clearing_accounts.values()) | {cfg.accounts["psp_reserve"]}
    used = set(cfg.accounts.values()) | set(cfg.offset_categories) | {cfg.bank_account}
    assert used - to_create <= set(chart), used - to_create - set(chart)
    assert not (to_create & set(chart))
    assert cfg.reference_pattern and cfg.memorial_journal == "90"


def test_adyen_test_account_batch_1():
    """The first real file from the owner's Adyen test account (2026-10-15, LEA-60): four Settled card payments
    (one in GBP, settled in EUR at Adyen's rate) and a Balancetransfer to batch 2 instead of a MerchantPayout, so
    the batch nets to zero and nothing is paid out. The figures here are what the hosted run showed for October."""
    from decimal import Decimal
    from payrecon.models import LineType
    from payrecon.parsers import parse_adyen
    lines, payouts = parse_adyen("tests/fixtures/adyen_test_account_batch_1.csv")
    assert payouts == []                                         # no MerchantPayout in this batch
    charges = [l for l in lines if l.type == LineType.CHARGE]
    assert len(charges) == 4 and all(l.currency == "EUR" and l.payout_id == "adyen-batch-1" for l in charges)
    assert sum(l.gross for l in charges) == Decimal("112.59")
    assert sum(l.fee for l in charges) == Decimal("1.74")
    assert sum(l.net for l in charges) == Decimal("110.85")
    gbp = next(l for l in charges if l.merchant_reference == "ORD-2004")
    assert (gbp.gross, gbp.fee, gbp.net) == (Decimal("35.09"), Decimal("0.54"), Decimal("34.55"))
    assert (gbp.original_amount, gbp.original_currency) == (Decimal("30.00"), "GBP")
    bt = [l for l in lines if l.type == LineType.BALANCE_TRANSFER]
    assert len(bt) == 1 and bt[0].net == Decimal("-110.85") and bt[0].psp_reference == "Balancetransfer to batch 2"
    assert sum(l.net for l in lines) == Decimal("0.00")         # the batch nets to zero
