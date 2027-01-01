"""2 Dec review: the driver statement (PDF and CSV) made the same as the earnings card.

The summary is a sum that adds up (opening + earned + tolls - cash +/- payouts and fees = closing),
India's amounts are whole rupees with the rupee sign, trips show their reference, dates read
"2 Dec 2026, 1:54 AM IST", the plan is named, and the PDF sits on the receipt's type scale.
A ledger reference left with paise (QA's 0.46) gets one whole-rupee correction line.
"""
import csv
import io
import re
from datetime import date
from decimal import Decimal
from io import StringIO
from unittest import mock

import pytest
from django.core.management import call_command

from finance_world import make_trip, settle
from servers.driver import earnings_history as eh
from servers.rider.models import Wallet, WalletTransaction
from test_inr_whole_rupees_1123 import ACTOR, _balance, actor, india  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.no_default_commission]


def _st(**over):
    st = {'driver': 'Priya Reddy', 'pan_masked': '', 'country': 'IN', 'phone_masked': '', 'city': 'Hyderabad',
          'company': {'name': 'DeepTrics Software Solutions Pvt Ltd', 'address': '', 'cin': '', 'gstin': ''},
          'number': 'SG-202612-1', 'produced_on': '2026-12-02', 'fee_note': '₹10 a trip, at most ₹149 a day',
          'plan': 'Per-trip plan: ₹10 a trip, at most ₹149 a day', 'tz': 'Asia/Kolkata',
          'month': '2026-12', 'start': '2026-12-01', 'end': '2026-12-31', 'so_far': True, 'currency': 'INR',
          'tips_enabled': False, 'fee_column': False,
          'summary': {'trips': 1, 'fares': '986.00', 'platform_fee': '30.00', 'tips': '0.00', 'earned': '914.00',
                      'paid_to_bank': '0.00', 'cash_collected': '986.00'},
          'sum': {'balance_before': '216.46', 'earned': '944.00', 'tolls_paid_back': '42.00',
                  'cash_collected': '986.00', 'period_balance': '0.00', 'other_changes': '-30.00',
                  'balance_now': '186.46'},
          'opening': '216.46', 'closing': '186.46',
          'trips': [{'at': '2026-12-01T20:24:00+00:00', 'trip_id': 1392, 'trip_ref': 'HYD-261202-UAEM',
                     'method': 'cash', 'fare': '986.00', 'fee': '0.00', 'tip': '0.00', 'earned': '944.00'}],
          'fees': [{'at': '2026-12-01T18:35:00+00:00', 'day': '2026-12-01', 'amount': '30.00',
                    'note': '1 Dec: 3 trips × ₹10 = ₹30'}],
          'payouts': []}
    st.update(over)
    return st


def _rows(text):
    return {r[0]: r[1:] for r in csv.reader(io.StringIO(text.lstrip('﻿'))) if r}


def _trip_head(text):
    rows = list(csv.reader(io.StringIO(text.lstrip('﻿'))))
    return rows[rows.index(['Trips']) + 1]


def test_the_csv_summary_is_a_sum_and_keeps_real_paise():
    text = eh.statement_csv(_st())
    rows = _rows(text)
    assert rows['Opening balance'] == ['₹216.46'] and rows['You earned'] == ['+₹944']
    assert rows['Tolls paid back'] == ['+₹42'] and rows['Cash you collected'] == ['−₹986']
    assert rows['Payouts and fees'] == ['−₹30'] and rows['Closing balance'] == ['₹186.46']
    assert 216 + 944 + 42 - 986 - 30 == 186
    assert text.startswith('﻿')
    assert not re.search(r'\bINR\b|\bRs\b|\.00\b', text), 'no INR, no Rs, no .00'


def test_trips_show_the_reference_and_dates_read_in_full():
    text = eh.statement_csv(_st())
    rows = _rows(text)
    assert _trip_head(text) == ['Date and time', 'Trip', 'Paid by', 'Fare', 'You earned']   # no Fee, no Tip
    trip = rows['2 Dec 2026, 1:54 AM IST']
    assert trip == ['HYD-261202-UAEM', 'Cash', '₹986', '₹944']
    assert rows['1 Dec 2026'] == ['₹30', '1 Dec: 3 trips × ₹10 = ₹30']        # the fee's own day
    assert rows['Plan'] == ['Per-trip plan: ₹10 a trip, at most ₹149 a day']
    assert rows['Period'][0].endswith('1 Dec 2026 to 31 Dec 2026')


def test_a_fee_column_only_where_trips_pay_a_fee():
    st = _st(fee_column=True)
    st['trips'][0]['fee'] = '148.00'
    text = eh.statement_csv(st)
    rows = _rows(text)
    assert _trip_head(text) == ['Date and time', 'Trip', 'Paid by', 'Fare', 'Fee', 'You earned']
    assert rows['2 Dec 2026, 1:54 AM IST'][3] == '₹148'


def test_usd_keeps_cents_and_us_dates():
    st = _st(country='US', currency='USD', tz='America/Chicago')
    rows = _rows(eh.statement_csv(st))
    assert rows['You earned'] == ['+$944.00']
    assert any(k.startswith('Dec 1, 2026') for k in rows)


def test_the_pdf_uses_the_receipt_type_scale_and_a_rupee_font():
    with mock.patch('reportlab.rl_config.pageCompression', 0):
        pdf = eh.statement_pdf(_st())
    sizes = {float(x) for x in re.findall(rb'/F\d+\+?\d* ([\d.]+) Tf', pdf)}
    assert sizes and min(sizes) >= 10.5, sizes
    assert 12.0 in sizes and 15.0 in sizes                      # body rows and the closing balance
    assert b'NotoSans' in pdf or b'SG-Sans' in pdf               # the font that has the rupee sign


def test_the_statement_sum_matches_the_ledger(india):  # noqa: F811
    trip = make_trip(india.hyd, india.rider, india.driver, fare='300')
    settle(trip)
    from base.market_time import driver_timezone
    from datetime import datetime

    today = datetime.now(driver_timezone(india.driver)).date()
    st = eh.statement(india.driver, today.year, today.month)
    x = {k: Decimal(v) for k, v in st['sum'].items()}
    assert x['balance_before'] + x['earned'] + x['tolls_paid_back'] - x['cash_collected'] + x['other_changes'] \
        == x['balance_now']
    assert x['balance_now'] * 100 == _balance(india.driver)
    assert st['trips'][0]['trip_ref'] == trip.public_ref
    assert 'tz' in st and st['plan'] is not None


def test_a_reference_left_with_paise_gets_one_whole_rupee_line(india, actor):  # noqa: F811
    trip = make_trip(india.hyd, india.rider, india.driver, fare='200')
    settle(trip)
    # QA's 1 Nov card trip: no stored fare, and a net of 196.46 on the ledger.
    WalletTransaction.objects.create(user_id=india.driver.user_id, currency='INR', amount_minor=46,
                                     txn_type='credit', status='completed', purpose='trip_earnings',
                                     reference_id=f'TRIP_{trip.id}', idempotency_key=f'OLD_{trip.id}')
    Wallet.objects.filter(user_id=india.driver.user_id, scope=Wallet.SCOPE_DRIVER).update(
        balance_minor=_balance(india.driver) + 46)
    before = _balance(india.driver)
    assert before % 100 == 46

    out = StringIO()
    call_command('round_inr_money_to_rupees', '--driver', str(india.driver.id), stdout=out)
    assert f'TRIP_{trip.id}: net' in out.getvalue() and _balance(india.driver) == before   # dry run

    call_command('round_inr_money_to_rupees', '--confirm', '--actor-email', ACTOR, stdout=StringIO())
    assert _balance(india.driver) == before - 46
    fix = WalletTransaction.objects.get(reference_id=f'TRIP_{trip.id}', purpose='whole_rupee_correction')
    assert (fix.txn_type, fix.amount_minor) == ('debit', 46)
    call_command('round_inr_money_to_rupees', '--confirm', '--actor-email', ACTOR, stdout=StringIO())
    assert WalletTransaction.objects.filter(purpose='whole_rupee_correction').count() == 1   # a second run: nothing


def test_the_daily_fee_day_comes_from_its_reference():
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    row = mock.Mock(reference_id='DAY_20261201', created_at=datetime(2026, 12, 1, 18, 35, tzinfo=timezone.utc))
    assert eh._fee_day(row, ZoneInfo('Asia/Kolkata')) == '2026-12-01'
    row.reference_id = ''
    assert eh._fee_day(row, ZoneInfo('Asia/Kolkata')) == date(2026, 12, 2).isoformat()



def test_the_pdf_has_no_empty_payouts_table_and_titles_keep_with_their_tables():
    from reportlab.platypus import Paragraph, Table

    built = []
    with mock.patch('reportlab.platypus.SimpleDocTemplate.build', lambda self, story, **kw: built.extend(story)):
        eh.statement_pdf(_st())
    titles = [f for f in built if isinstance(f, Paragraph) and f.style.name == 'sg-title-keep']
    assert titles and all(f.style.keepWithNext for f in titles)
    last = built[-1]
    assert isinstance(last, Paragraph) and last.text == 'No payouts in this period.'
    assert not isinstance(built[-2], Table)
