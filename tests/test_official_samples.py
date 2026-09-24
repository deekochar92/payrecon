"""Parsers against verbatim rows and objects from the providers' own documentation and sample files.

Sources:
- Adyen docs example rows: docs.adyen.com/reporting/settlement-reconciliation/transaction-level/settlement-details-report
  (Batch Number filled in as 4 so rows group; the docs leave it blank in some rows)
- Adyen published sample: 1.1_SAMPLE_settlement_detail_report_batch_134_2023_migration.csv (first rows)
- Mollie: settlement example from docs.mollie.com/reference/get-settlement, refund and chargeback examples
  from the list endpoints, embedded under _embedded (as our connector stores them)
"""
from datetime import date
from decimal import Decimal
from pathlib import Path

from payrecon.models import LineType
from payrecon.parsers import parse_adyen, parse_mollie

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


def test_adyen_published_sample_extended_header():
    lines, payouts = parse_adyen(F / "adyen_official_sample.csv")
    settled = [l for l in lines if l.type == LineType.CHARGE]
    assert len(settled) == 3 and not payouts
    usd = next(l for l in settled if l.psp_reference == "ZVA14XO8S0GYIJU2")
    # USD 5.00 at 0.89694 -> EUR 4.48 gross, 0.09 fees, 4.39 net
    assert (usd.gross, usd.fee, usd.net) == (Decimal("4.48"), Decimal("0.09"), Decimal("4.39"))
    assert (usd.original_amount, usd.original_currency) == (Decimal("5.00"), "USD")
    bt = [l for l in lines if l.type == LineType.BALANCE_TRANSFER]
    assert sorted(l.net for l in bt) == [Decimal("-4015315.41"), Decimal("4014796.34")]
    fee = next(l for l in lines if l.type == LineType.FEE)
    assert fee.fee == Decimal("3.56")
    # batch 134: carried in + settled net - fee - carried out = 0 when no payout is made
    total = sum(l.net for l in lines)
    assert total == Decimal("4014796.34") + Decimal("4.39") + Decimal("4.91") + Decimal("17.58") \
        - Decimal("3.56") - Decimal("4015315.41")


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
