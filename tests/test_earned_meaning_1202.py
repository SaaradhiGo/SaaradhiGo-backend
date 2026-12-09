"""2 Dec review: one meaning of "You earned" everywhere (trip earnings before the daily platform
fees) and "After platform fees" for the figure with them taken off; the plan's rule built from its
stored fields. The app's period card, the driver web's history and month table, the statement and
the console's money tab must agree for a driver who paid a daily fee.
"""
from decimal import Decimal

import pytest

from servers.driver import earnings_history as eh
from servers.pricing import fee_plans
from servers.pricing.fee_plan_models import DriverDailyFee
from test_driver_fee_plans import india, trips_on  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401

pytestmark = pytest.mark.django_db


def _api(user):
    from rest_framework.test import APIClient
    from rest_framework_simplejwt.tokens import AccessToken

    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
    return c


def _data(r):
    body = r.json()
    return body.get('data', body)


def test_the_surfaces_agree_for_a_driver_with_a_daily_fee(india):  # noqa: F811
    from servers.driver.admin_views import driver_full_detail_admin  # noqa: F401 - the console's payload

    day = fee_plans.local_day('IN')
    trips_on(india, day, 12)                        # ₹1,800 of fares: over the ₹1,000 floor
    row = fee_plans.charge_day(india.driver, 'IN', day)
    fee = Decimal(row.fee_minor) / 100
    assert fee > 0

    client = _api(india.driver.user_id)
    period = _data(client.get('/api/v1/driver/earnings/period/?period=month'))
    history = _data(client.get('/api/v1/driver/earnings/history/?period=month'))['summary']
    month = _data(client.get('/api/v1/driver/earnings/months/'))['months'][0]
    st = eh.statement(india.driver, day.year, day.month)

    earned = Decimal(period['earned'])
    assert Decimal(history['earned']) == Decimal(month['earned']) == Decimal(st['sum']['earned']) == earned
    assert Decimal(history['after_fees']) == Decimal(month['after_fees']) == earned - fee
    rows = [r for r in __import__('csv').reader(eh.statement_csv(st).lstrip('﻿').splitlines()) if r]
    said = [r[1] for r in rows if r[0] == 'You earned']   # in the sum, then above Platform fee
    assert said == [eh.money_text(earned, 'INR', sign=True), eh.money_text(earned, 'INR')]

    from django.contrib.auth import get_user_model
    from rest_framework.test import APIClient
    from rest_framework_simplejwt.tokens import AccessToken

    admin = get_user_model().objects.create_superuser(phone_number='+919600000881', password='x', email='sa.1202@saaradhigo.test')
    ops = APIClient()
    ops.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(admin)}')
    money = _data(ops.get(f'/api/v1/driver/admin/{india.driver.id}/full/'))['earnings']
    assert Decimal(money['month_earned']) == earned
    assert Decimal(money['month_after_fees']) == earned - fee
    assert money['plan_words'] == fee_plans.fee_words(india.driver)


def test_the_plan_states_its_real_rule_from_its_fields(india):  # noqa: F811
    words = fee_plans.fee_words(india.driver, today=fee_plans.local_day('IN'))
    assert words == 'Fair-share plan: ₹10 a trip on days you earn ₹1,000 or more, at most ₹149 a day'
    # A console edit changes the words: no hand-written copy.
    india.plan.earnings_floor_minor = 50000
    india.plan.daily_cap_minor = 9900
    india.plan.save()
    assert fee_plans.fee_words(india.driver) == ('Fair-share plan: ₹10 a trip on days you earn ₹500 or more, '
                                                'at most ₹99 a day')
    day = fee_plans.local_day("IN")
    assert eh.plan_line(india.driver, day, day) == fee_plans.fee_words(india.driver)


def test_a_daily_pass_and_free_trips_read_from_their_fields(india):  # noqa: F811
    india.plan.plan_type = 'daily_pass'
    india.plan.amounts = {'sedan': {'daily_pass_minor': 14900}}
    india.plan.save()
    assert fee_plans.fee_words(india.driver).startswith('Daily plan: ₹149 a day, only on days you complete a trip')
    india.plan.plan_type = 'per_trip_fee'
    india.plan.amounts = {'sedan': {'per_trip_fee_minor': 1000, 'fee_free_after_trips': 12}}
    india.plan.save()
    assert 'free after 12 trips' in fee_plans.fee_words(india.driver)
    assert not DriverDailyFee.objects.exists()


def test_the_statement_names_the_after_fee_figure(india):  # noqa: F811
    day = fee_plans.local_day('IN')
    trips_on(india, day, 12)
    fee_plans.charge_day(india.driver, 'IN', day)
    st = eh.statement(india.driver, day.year, day.month)
    rows = eh.after_fees_rows(st)
    # 2 Dec review: the order of every Earnings screen.
    assert [r[0] for r in rows] == ['You earned', 'Platform fee', 'After platform fees']
    assert rows[1][1].startswith('−') and rows[2][1] == eh.money_text(st['summary']['after_fees'], 'INR')
    csv = eh.statement_csv(st)
    assert csv.index('Platform fee,') < csv.index('After platform fees')
    assert eh.statement_pdf(st)[:4] == b'%PDF'
