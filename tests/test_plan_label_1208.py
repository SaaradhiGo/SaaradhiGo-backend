"""8 Dec review: the plan named on the earnings card, the statement and the console Money tab is the
plan actually charged (stored on the day's fee row), never the plan for the driver's vehicle now.
QA driver 1 drove sedan trips under the Hyderabad daily pass and was shown "A commission on each
trip" because her active vehicle had since become a bike. A period under more than one plan lists
each with its dates."""
from datetime import date, timedelta

import pytest

from servers.driver import earnings_history as eh
from servers.driver.models import Vehicle, VehicleType
from servers.pricing import fee_plans
from servers.pricing.fee_plan_models import DriverFeePlan
from test_driver_fee_plans import india, trips_on  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.no_default_commission]

DAY = date(2026, 11, 20)
FAIR = 'Fair-share plan: ₹10 a trip on days you earn ₹1,000 or more, at most ₹149 a day'
DAILY = 'Daily plan: ₹49 a day, only on days you complete a trip'


def _now_on_a_bike(driver):
    # As the app's "add vehicle" does (QA driver 1, after 7 Dec): the sedan archived, a bike active.
    bike, _ = VehicleType.objects.get_or_create(type='bike')
    Vehicle.objects.filter(driver_id=driver, status='active').update(status='archived')
    driver.active_vehicle = Vehicle.objects.create(driver_id=driver, vehicle_type_id=bike,
                                                   vehicle_number='BIKE1208', capacity=1)
    driver.save(update_fields=['active_vehicle'])


def test_one_plan_is_named_from_the_fee_row_not_the_vehicle_now(india):  # noqa: F811
    trips_on(india, DAY, 12)
    assert fee_plans.charge_day(india.driver, 'IN', DAY).fee_minor > 0
    _now_on_a_bike(india.driver)
    # The plan in force for a bike names no plan: the old label for the period.
    assert fee_plans.fee_words(india.driver, today=DAY) == fee_plans.COMMISSION_WORDS
    assert fee_plans.period_plan_words(india.driver, DAY, DAY) == FAIR
    assert eh.plan_line(india.driver, DAY.replace(day=1), DAY + timedelta(days=5)) == FAIR
    assert eh.fee_note(india.driver, DAY.replace(day=1), DAY + timedelta(days=5)) == FAIR


def test_two_plans_in_a_period_are_each_listed_with_their_dates(india):  # noqa: F811
    trips_on(india, DAY, 12)
    trips_on(india, DAY + timedelta(days=1), 12)
    fee_plans.charge_day(india.driver, 'IN', DAY)
    fee_plans.charge_day(india.driver, 'IN', DAY + timedelta(days=1))
    # From 23 Nov the city's daily pass replaces the country's fair-share plan.
    DriverFeePlan.objects.create(country='IN', scope_code='IN-TG-HYD', plan_type='daily_pass', version=1,
                                 status='active', effective_from=DAY + timedelta(days=3),
                                 amounts={'sedan': {'daily_pass_minor': 4900}})
    later = DAY + timedelta(days=3)
    trips_on(india, later, 2)
    assert fee_plans.charge_day(india.driver, 'IN', later).fee_minor == 4900
    _now_on_a_bike(india.driver)

    words = fee_plans.period_plan_words(india.driver, date(2026, 11, 1), date(2026, 11, 30))
    assert words == f'{FAIR} (20 Nov–21 Nov); {DAILY} (23 Nov)'
    # A period inside one plan names only that plan, without dates.
    assert fee_plans.period_plan_words(india.driver, later, later) == DAILY

    month = eh.statement(india.driver, 2026, 11)
    assert month['plan'] == words and month['fee_note'] == words
    card = eh.history(india.driver, 'month', anchor=DAY)
    assert card['summary']['fee_note'] == words


def test_a_period_with_no_trips_shows_the_plan_in_force(india):  # noqa: F811
    assert fee_plans.period_plan_words(india.driver, DAY, DAY) == fee_plans.fee_words(india.driver, today=DAY)


def test_the_app_week_card_gets_the_fee_actually_charged(india):  # noqa: F811
    """8 Dec: the app's week card said "Commission ₹0 · after commission" under a daily plan. The
    period endpoint now sends the fee taken that period and how it was taken."""
    from datetime import datetime
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from servers.driver.views import _period_fee

    DriverFeePlan.objects.create(country='IN', scope_code='IN-TG-HYD', plan_type='daily_pass', version=1,
                                 status='active', effective_from=DAY - timedelta(days=3),
                                 amounts={'sedan': {'daily_pass_minor': 4900}})
    trips_on(india, DAY, 2)
    fee_plans.charge_day(india.driver, 'IN', DAY)
    _now_on_a_bike(india.driver)
    tz = ZoneInfo('Asia/Kolkata')
    start = datetime.combine(DAY - timedelta(days=DAY.weekday()), datetime.min.time(), tz)
    last = start.date() + timedelta(days=6)
    today = datetime.combine(last, datetime.min.time(), tz)
    fee = _period_fee(india.driver, start, last, today, Decimal('0.00'))
    assert fee == {'daily_fee': '49.00', 'platform_fee': '49.00', 'fee_basis': 'daily', 'fee_note': DAILY}


def test_a_commission_only_period_says_commission(india):  # noqa: F811
    from datetime import datetime
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from servers.driver.views import _period_fee

    tz = ZoneInfo('Asia/Kolkata')
    start = datetime.combine(DAY, datetime.min.time(), tz)
    fee = _period_fee(india.driver, start, DAY, start, Decimal('12.00'))
    assert fee['fee_basis'] == 'commission' and fee['platform_fee'] == '12.00' and fee['daily_fee'] == '0.00'


def test_a_refunded_day_fee_is_not_on_the_week_card(india):  # noqa: F811
    from datetime import datetime
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from servers.driver.views import _period_fee

    DriverFeePlan.objects.create(country='IN', scope_code='IN-TG-HYD', plan_type='daily_pass', version=1,
                                 status='active', effective_from=DAY - timedelta(days=3),
                                 amounts={'sedan': {'daily_pass_minor': 4900}})
    trips_on(india, DAY, 2)
    fee_plans.charge_day(india.driver, 'IN', DAY)
    fee_plans.refund_day(india.driver, DAY, apply=True)
    start = datetime.combine(DAY, datetime.min.time(), ZoneInfo('Asia/Kolkata'))
    fee = _period_fee(india.driver, start, DAY, start, Decimal('0.00'))
    assert fee['daily_fee'] == '0.00' and fee['fee_basis'] == 'daily'


def test_a_day_with_no_trips_under_a_daily_plan_is_not_commission(india):  # noqa: F811
    """9 Dec, on QA: the app's Today card read "₹0 · after commission" for a driver on the daily
    plan with no trip yet today. With no trips, the basis is the plan in force."""
    from datetime import datetime
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from servers.driver.views import _period_fee

    DriverFeePlan.objects.create(country='IN', scope_code='IN-TG-HYD', plan_type='daily_pass', version=1,
                                 status='active', effective_from=DAY - timedelta(days=3),
                                 amounts={'sedan': {'daily_pass_minor': 4900}})
    start = datetime.combine(DAY, datetime.min.time(), ZoneInfo('Asia/Kolkata'))
    fee = _period_fee(india.driver, start, DAY, start, Decimal('0.00'))
    assert fee['fee_basis'] == 'daily' and fee['daily_fee'] == '0.00'
