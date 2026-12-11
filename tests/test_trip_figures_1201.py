"""1 Dec (owner review of the 28 app screens): one trip distance and duration everywhere, the driver's
earnings card adds up, no Tips lines where the market has no tips, and the receipt PDF uses the
standard type scale."""

import re
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock

import pytest
from django.utils import timezone

from servers.ride import trip_figures
from servers.ride.actual_metrics import record_actuals
from servers.ride.models import Trip, TripLocationPoint, TripStatus

pytestmark = pytest.mark.django_db

START = (17.4410, 78.3810)
END = (17.2403, 78.4294)


def _trip(rider, driver, *, plan_km=33.5, plan_min=39, minutes=40):
    st, _ = TripStatus.objects.get_or_create(status_code='completed')
    started = timezone.now() - timedelta(minutes=minutes + 5)
    return Trip.objects.create(
        user_id=rider, driver_id=driver.driver, status_id=st,
        pickup_lat=D(str(START[0])), pickup_long=D(str(START[1])),
        destination_lat=D(str(END[0])), destination_long=D(str(END[1])),
        pickup_address='Raheja Mindspace IT Park', destination_address='Rajiv Gandhi International Airport',
        estimated_fare=D('769.00'), final_fare_minor=76900, payment_method='cash', payment_status='completed',
        planned_route_distance_m=int(plan_km * 1000) if plan_km else None,
        planned_route_duration_s=int(plan_min * 60) if plan_min else None,
        started_at=started, completed_at=started + timedelta(minutes=minutes))


def _trail(trip, km, every_s=60):
    """Points on a straight line from START southwards, `km` long, one every `every_s` seconds."""
    span = (trip.completed_at - trip.started_at).total_seconds()
    n = max(2, int(span // every_s) + 1)
    step = km / 111.0 / (n - 1)    # degrees of latitude per point
    for i in range(n):
        TripLocationPoint.objects.create(
            trip=trip, driver=trip.driver_id, latitude=D(str(round(START[0] - step * i, 7))),
            longitude=D(str(START[1])), recorded_at=trip.started_at + timedelta(seconds=min(span, every_s * i)),
            sequence=i)


# -- the rule ---------------------------------------------------------------

@pytest.mark.parametrize('km, minutes, gap, shown, estimated', [
    (D('34.10'), D('41'), 60, (D('34.10'), D('41.00')), False),     # plausible: recorded
    (D('4.39'), D('2'), 60, (D('33.50'), D('39.00')), True),        # the emulator trip: the plan
    (D('0'), D('39'), 60, (D('33.50'), D('39.00')), True),          # never 0
    (D('34'), D('39'), 180, (D('33.50'), D('39.00')), True),        # a 3-minute hole in the trail
    (D('43'), D('39'), 60, (D('33.50'), D('39.00')), True),         # 28% over the plan
    (None, D('39'), None, (D('33.50'), D('39.00')), True),          # no trail at all
])
def test_the_rule(auth_client_rider, auth_client_driver, km, minutes, gap, shown, estimated):
    trip = _trip(auth_client_rider[1], auth_client_driver[1])
    got = trip_figures.decide(trip, km, minutes, gap)
    assert got == (*shown, estimated)


def test_no_plan_and_no_trail_shows_nothing_rather_than_zero(auth_client_rider, auth_client_driver):
    trip = _trip(auth_client_rider[1], auth_client_driver[1], plan_km=None, plan_min=None)
    assert trip_figures.decide(trip, D('0'), D('0'), 30) == (None, None, True)


# -- one figure on every screen ---------------------------------------------

def _everywhere(trip, rider_client, driver_client, admin_client):
    from servers.ride.receipts import _format_distance

    trip.refresh_from_db()
    rider = rider_client.get(f'/api/v1/ride/trip/{trip.id}/').json()
    rider = rider.get('data', rider)
    driver = driver_client.get(f'/api/v1/driver/trips/{trip.id}/').json()
    driver = driver.get('data', driver)
    history = driver_client.get('/api/v1/ride/driver-history/').json()
    rows = history.get('data', history)
    rows = rows.get('results', rows) if isinstance(rows, dict) else rows
    row = next(r for r in rows if r['id'] == trip.id)
    console = admin_client.get(f'/api/v1/ride/admin/trips/{trip.id}/').json()
    console = console.get('data', console)
    return {
        'rider': (rider['distance_km'], rider['duration_min']),
        'driver detail': (driver['distance_km'], driver['duration_min']),
        'driver list': (row['distance_km'], row['duration_min']),
        'console': (console['fare']['distance_km'], console['fare']['duration_min']),
        'receipt': _format_distance(trip),
        'estimated': (rider['distance_estimated'], console['fare']['distance_estimated']),
    }


def test_the_emulator_trip_shows_the_plan_everywhere_and_ops_see_estimated(
        auth_client_rider, auth_client_driver, auth_client_admin):
    trip = _trip(auth_client_rider[1], auth_client_driver[1], minutes=2)
    _trail(trip, 4.39)
    record_actuals(trip)
    seen = _everywhere(trip, auth_client_rider[0], auth_client_driver[0], auth_client_admin[0])
    for screen in ('rider', 'driver detail', 'driver list', 'console'):
        assert seen[screen] == ('33.50', '39.00'), screen
    assert seen['receipt'].startswith('33.5')
    assert seen['estimated'] == (True, True)


def test_a_plausible_trail_is_shown_everywhere(auth_client_rider, auth_client_driver, auth_client_admin):
    trip = _trip(auth_client_rider[1], auth_client_driver[1], minutes=41)
    _trail(trip, 34.1)
    out = record_actuals(trip)
    assert out['figures']['estimated'] is False
    seen = _everywhere(trip, auth_client_rider[0], auth_client_driver[0], auth_client_admin[0])
    km = seen['rider'][0]
    assert D(km) == pytest.approx(D('34.1'), abs=D('0.2'))
    for screen in ('rider', 'driver detail', 'driver list', 'console'):
        assert seen[screen] == (km, '41.00'), screen
    assert seen['estimated'] == (False, False)


def test_before_the_decision_every_screen_shows_the_plan(auth_client_rider, auth_client_driver, auth_client_admin):
    trip = _trip(auth_client_rider[1], auth_client_driver[1], minutes=2)
    Trip.objects.filter(pk=trip.pk).update(actual_distance_km=D('0.00'), actual_duration_min=D('2.00'))
    seen = _everywhere(trip, auth_client_rider[0], auth_client_driver[0], auth_client_admin[0])
    for screen in ('rider', 'driver detail', 'driver list', 'console'):
        assert seen[screen] == ('33.50', '39.00'), screen


# -- tips -------------------------------------------------------------------

def test_india_trip_detail_has_no_tips_line(auth_client_rider, auth_client_driver):
    trip = _trip(auth_client_rider[1], auth_client_driver[1])
    body = auth_client_driver[0].get(f'/api/v1/driver/trips/{trip.id}/').json()
    body = body.get('data', body)
    assert body['tips'] is None and body['tips_enabled'] is False


def test_india_statement_files_have_no_tips(auth_client_driver):
    from servers.driver.earnings_history import statement_csv, statement_pdf

    st = {'driver': 'Priya Reddy', 'pan_masked': '', 'country': 'IN', 'phone_masked': '', 'city': 'Hyderabad',
          'company': {'name': 'DeepTrics Software Solutions Pvt Ltd', 'address': '', 'cin': '', 'gstin': ''},
          'number': 'SG-202612-1', 'produced_on': '2026-12-01', 'fee_note': '', 'month': '2026-12',
          'start': '2026-12-01', 'end': '2026-12-31', 'so_far': True, 'currency': 'INR', 'tips_enabled': False,
          'summary': {'trips': 1, 'fares': '769.00', 'platform_fee': '0.00', 'tips': '0.00', 'earned': '727.00',
                      'paid_to_bank': '0.00', 'cash_collected': '769.00'},
          'opening': '216.00', 'closing': '216.00',
          'trips': [{'at': '2026-12-01T12:45:00+05:30', 'trip_id': 5, 'trip_ref': 'HYD-261201-EDDJ', 'method': 'cash',
                     'fare': '727.00', 'fee': '0.00', 'tip': '0.00', 'earned': '727.00'}],
          'fees': [], 'payouts': []}
    csv = statement_csv(st)
    assert 'Tip' not in csv
    with mock.patch('reportlab.rl_config.pageCompression', 0):
        pdf = statement_pdf(st)
    assert b'Tips' not in pdf and b'(Tip)' not in pdf
    assert 'Tip' in statement_csv({**st, 'tips_enabled': True})


# -- the earnings card adds up ------------------------------------------------

def test_the_earnings_card_sum_adds_up(auth_client_driver):
    client, _ = auth_client_driver
    body = client.get('/api/v1/driver/earnings/period/?period=today').json()
    body = body.get('data', body)
    assert body['tips_enabled'] is False
    if 'period_balance' not in body:      # a driver with no wallet has no balance lines
        return
    earned, tolls, cash = D(body['earned']), D(body['tolls_paid_back']), D(body['cash_collected'])
    assert D(body['period_balance']) == earned + tolls - cash
    assert (D(body['balance_before']) + D(body['period_balance']) + D(body['other_changes'])
            == D(body['balance_now']))


# -- the receipt PDF's type scale ---------------------------------------------

def test_receipt_pdf_type_scale(auth_client_rider, auth_client_driver, settings, tmp_path):
    from servers.ride.models import FarePricing, Receipt
    from servers.ride.receipts import _build_receipt_pdf, issue_receipt

    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    trip = _trip(auth_client_rider[1], auth_client_driver[1])
    FarePricing.objects.create(trip_id=trip, base_fare=D('60'), distance_fare=D('600'), time_fare=D('109'),
                               surge_multiplier=D('1.00'), total_fare=D('769'))
    with mock.patch('servers.ride.receipts._attach_pdf_to_receipt', return_value=False):
        issue_receipt(trip)
    receipt = Receipt.objects.get(trip_id=trip)
    with mock.patch('reportlab.rl_config.pageCompression', 0):
        pdf = _build_receipt_pdf(receipt)
    # 10 Dec: an India receipt embeds Noto Sans (the rupee sign), whose subset fonts read "/F2+0".
    sizes = [float(x) for x in re.findall(rb'/F\d+\+?\d* ([\d.]+) Tf', pdf)]
    assert sizes and min(sizes) >= 10, sizes
    assert 15 in sizes                         # the total is larger than the rows
    assert sizes.count(12) > sizes.count(10.5)  # rows and running text at 12 pt
    assert b'NotoSans' in pdf or b'SG-Sans' in pdf
    # Embedded-font text is glyph codes, so the words are checked on the same receipt's HTML.
    for words in ('Fare breakdown', 'Here is your receipt', 'Total fare'):
        assert words in receipt.html_body
