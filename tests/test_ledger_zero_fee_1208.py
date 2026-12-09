"""Console ledger (8 Dec): a cash trip with no commission under a daily-fee plan is not a
"Commission on a cash trip ₹0" row. It names the trip and why there is no fee, as the statement does.
"""
import pytest

from finance_world import make_driver, make_rider, make_trip, settle, zone
from servers.payments import ledger
from servers.pricing.fee_plan_models import DAILY_PASS, FAIR_SHARE
from servers.rider.models import WalletTransaction
from test_pricing_module import geo  # noqa: F401

pytestmark = pytest.mark.django_db


def _cash_trip(geo, tag, plan_type, commission_minor):  # noqa: F811
    hyd = zone('IN-TG-HYD', geo['IN-TG-HYD'])
    driver = make_driver(geo, 'IN-TG-HYD', tag, currency='INR', calling='91')
    trip = make_trip(hyd, make_rider(tag, '91'), driver, fare='300.00', method='cash')
    settle(trip)
    type(trip).objects.filter(pk=trip.pk).update(fee_plan_type=plan_type)
    WalletTransaction.objects.filter(reference_id=f'TRIP_{trip.id}', purpose='trip_commission').update(
        amount_minor=commission_minor)
    trip.refresh_from_db()
    return driver, trip


def _commission_entry(driver):
    rows = ledger.driver_rows(driver, 'INR')
    return next(e for e in ledger.entry_dicts(driver, rows, 0, 0, 50) if e['purpose'] == 'trip_commission')


def test_a_daily_plan_cash_trip_names_the_trip_and_has_no_fee(geo):  # noqa: F811
    driver, trip = _cash_trip(geo, 'Z1', DAILY_PASS, 0)
    entry = _commission_entry(driver)
    assert trip.public_ref and entry['trip_ref'] == trip.public_ref
    assert entry['label'] == f'{trip.public_ref}: no per-trip fee (daily plan)'
    assert 'Commission' not in entry['label']


def test_a_fair_share_cash_trip_points_at_the_days_fee(geo):  # noqa: F811
    driver, trip = _cash_trip(geo, 'Z2', FAIR_SHARE, 0)
    assert _commission_entry(driver)['label'] == (
        f"{trip.public_ref}: fee taken with the day's platform fee (fair-share plan)")


def test_a_real_commission_keeps_its_label(geo):  # noqa: F811
    driver, trip = _cash_trip(geo, 'Z3', '', 4500)
    entry = _commission_entry(driver)
    assert entry['label'] == 'Commission on a cash trip' and entry['trip_ref'] == trip.public_ref
