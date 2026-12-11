"""India receipts in whole rupees with the rupee sign, rounding inside the fare lines (owner, 10 Dec).

AWS QA receipt QA-DTS/2026-27/000009 read "Amount (INR)", "60.00" and a line "Fare adjustment -1.00":
the demand line was rounded on its own, so the snapshot fell one rupee short of the total and the
gap became a line. Rounding now goes into the largest fare line and amounts read "₹919".
"""
import re
from decimal import Decimal
from types import SimpleNamespace

from servers.ride import invoice_lines
from servers.ride.receipts import amount_heading, format_money

D = Decimal


def _receipt_lines(total, base, distance, time, surge):
    trip = SimpleNamespace(zone=SimpleNamespace(tax_mode='inclusive', per_trip_fee=0), end_rule='',
                           waiting_minor=0)
    fp = SimpleNamespace(base_fare=base, distance_fare=distance, time_fare=time, surge_multiplier=surge,
                         rider_platform_fee_minor=0, trip_extras=[
                             {'who_pays': 'rider', 'amount_minor': 4200, 'label': 'Toll: Outer Ring Road'}],
                         per_trip_fee_minor=None)
    receipt = SimpleNamespace(total_fare=total, gst_amount=D('0'), currency='INR')
    return invoice_lines.from_receipt(trip, receipt, fp, D('0'), 'GST')


def test_a_one_rupee_gap_goes_inside_the_fare_lines():
    # Receipt 000009: 60 + 642 + 176 (demand, rounded) + 42 toll = 920 against 919 charged.
    inv = _receipt_lines(D('919'), D('60'), D('500'), D('142'), D('1.25'))
    labels = [x['label'] for x in inv['lines']]
    assert 'Fare adjustment' not in labels and 'Rounding' not in labels
    assert invoice_lines.adds_up(inv)
    assert sum(D(x['amount']) for x in inv['lines']) + D('42') == D('919')
    assert all(D(x['amount']) == D(x['amount']).to_integral_value() for x in inv['lines'])


def test_a_real_shortfall_is_still_named():
    inv = _receipt_lines(D('1000'), D('60'), D('500'), D('142'), D('1'))
    assert [x['label'] for x in inv['lines']][-1] == 'Minimum fare adjustment'
    assert invoice_lines.adds_up(inv)


def test_rupees_read_whole_with_the_sign():
    assert format_money(D('919.00'), 'INR', with_symbol=False) == '₹919'
    assert format_money(D('-1'), 'INR') == '-₹1'
    assert format_money(D('12345'), 'INR') == '₹12,345'
    assert amount_heading('INR') == 'Amount'
    # A pre-whole-rupee receipt keeps its paise so it still adds up; dollars are unchanged.
    assert format_money(D('8.71'), 'INR') == '₹8.71'
    assert format_money(D('18.40'), 'USD', with_symbol=False) == '$18.40'
    assert amount_heading('USD') == 'Amount'


def test_a_us_statement_csv_reads_in_dollars_with_no_bare_number():
    import csv
    import io

    from test_statement_sum_1202 import _st

    from servers.driver.earnings_history import statement_csv

    st = _st(currency='USD', country='US', fee_column=True, tips_enabled=True)
    st['trips'][0].update(fare='23.65', fee='1.50', tip='2.00', earned='24.15')
    text = statement_csv(st)
    rows = list(csv.reader(io.StringIO(text.lstrip('\ufeff'))))
    trip = rows[rows.index(['Trips']) + 2]
    assert '$23.65' in trip and '$1.50' in trip and '$24.15' in trip
    assert '(USD)' not in text
    money = [c for r in rows for c in r if re.fullmatch(r'[-−+]?\d+\.\d\d', c)]
    assert money == []


