"""2 Dec review: payout setup is one honest state everywhere, and a statement trip row adds up.

Steps: add -> verifying (or activation, when SaaradhiGo's payout account is not on) -> ready
(held for 24 h after a change); fix when the bank check failed. An action only when the driver has
something to do. The checklist item and the console say the same step.
"""
from datetime import timedelta

import pytest
from django.utils import timezone

from finance_world import make_trip, settle
from servers.driver import payout_setup as ps
from servers.driver.models import DriverBankAccount, DriverUPIContact
from servers.driver import requirements
from test_inr_whole_rupees_1123 import india  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.no_default_commission]
KEYS = dict(RAZORPAYX_KEY_ID='k', RAZORPAYX_KEY_SECRET='s', RAZORPAYX_ACCOUNT_NUMBER='1')


def _item(driver):
    return next(i for i in requirements.checklist(driver)['items'] if i['key'] == 'payout_method')


def test_nothing_on_file_asks_the_driver_to_add_one(india):  # noqa: F811
    d = india.driver
    d.upi_id = ''
    d.save()
    s = ps.setup(d, 'IN')
    assert (s['step'], s['action']) == (ps.ADD, 'Set up payouts')
    assert _item(d)['status'] == 'missing'


def test_a_typed_upi_waits_for_our_payout_account_with_no_button(india, settings):  # noqa: F811
    d = india.driver
    d.upi_id = 'priya@okrazorpay'
    d.save()
    for k in KEYS:
        setattr(settings, k, '')
    s = ps.setup(d, 'IN')
    assert s['step'] == ps.ACTIVATION and s['action'] is None
    assert s['line'].startswith('UPI ') and 'payouts start once SaaradhiGo activates your payout account' in s['line']
    item = _item(d)
    assert item['status'] == 'in_review' and item['reason'] == s['line']   # the checklist says the same


def test_with_our_account_on_a_typed_upi_is_verification_pending(india, settings):  # noqa: F811
    d = india.driver
    d.upi_id = 'priya@okrazorpay'
    d.save()
    for k, v in KEYS.items():
        setattr(settings, k, v)
    s = ps.setup(d, 'IN')
    assert s['step'] == ps.VERIFYING and s['action'] is None
    assert s['line'].endswith('added. We are checking it; payouts start once it is confirmed.')
    DriverUPIContact.objects.create(driver=d, upi_id=d.upi_id, gateway_fund_account_id='fa_1', is_active=True)
    assert ps.setup(d, 'IN')['step'] == ps.READY
    assert _item(d)['status'] == 'approved'


def test_a_failed_bank_check_asks_for_a_fix(india, settings):  # noqa: F811
    d = india.driver
    d.upi_id = ''
    d.save()
    for k, v in KEYS.items():
        setattr(settings, k, v)
    DriverBankAccount.objects.create(driver=d, holder_name='Priya Reddy', account_number='123456781234',
                                     ifsc_code='HDFC0000001', verification_status='failed')
    s = ps.setup(d, 'IN')
    assert (s['step'], s['action']) == (ps.FIX, 'Fix payout details')
    assert s['method'] == 'Bank account ••1234'
    assert _item(d)['status'] == 'rejected'


def test_a_verified_bank_is_ready_and_held_after_a_change(india):  # noqa: F811
    d = india.driver
    DriverBankAccount.objects.create(driver=d, holder_name='Priya Reddy', account_number='123456781234',
                                     ifsc_code='HDFC0000001', verification_status='verified')
    assert ps.setup(d, 'IN')['step'] == ps.READY
    d.payout_details_changed_at = timezone.now() - timedelta(hours=1)
    d.save()
    s = ps.setup(d, 'IN')
    assert s['step'] == ps.HELD and s['action'] is None and s['held_until']


def test_the_driver_and_console_payloads_carry_the_step(india):  # noqa: F811
    from servers.driver.admin_drivers import _requirements_summary
    from servers.driver.profile_views import payout_method_dict

    d = india.driver
    assert payout_method_dict(d, 'IN')['setup']['step'] == ps.setup(d, 'IN')['step']
    assert _requirements_summary(d)['payout_setup']['step'] == ps.setup(d, 'IN')['step']


def test_a_statement_trip_row_adds_up_to_the_cash_collected(india):  # noqa: F811
    from datetime import datetime

    from base.market_time import driver_timezone
    from servers.driver import earnings_history as eh

    trip = make_trip(india.hyd, india.rider, india.driver, fare='300')
    settle(trip)
    today = datetime.now(driver_timezone(india.driver)).date()
    st = eh.statement(india.driver, today.year, today.month)
    row = st['trips'][0]
    assert {'tolls', 'cash'} <= set(row)
    if st['cash_column']:
        from decimal import Decimal
        assert Decimal(row['earned']) + Decimal(row['tolls']) == Decimal(row['cash'])
    shown = lambda v: eh.money_text(v, 'INR')  # noqa: E731  paise apart reads the same
    assert st['fare_column'] == any(shown(t['fare']) != shown(t['earned']) for t in st['trips'])


def test_the_files_show_tolls_and_cash_and_drop_an_equal_fare():
    import csv
    import io

    from test_statement_sum_1202 import _st

    st = _st(fare_column=False, tolls_column=True, cash_column=True)
    st['trips'][0].update(fare='944.00', tolls='42.00', cash='986.00')
    rows = list(csv.reader(io.StringIO(eh_csv(st).lstrip('﻿'))))
    head = rows[rows.index(['Trips']) + 1]
    assert head == ['Date and time', 'Trip', 'Paid by', 'You earned', 'Tolls paid back', 'Cash collected']
    assert rows[rows.index(['Trips']) + 2][3:] == ['₹944', '₹42', '₹986']


def eh_csv(st):
    from servers.driver.earnings_history import statement_csv

    return statement_csv(st)
