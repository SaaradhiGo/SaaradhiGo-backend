"""1 Dec (owner review of the app trip): the on-trip ETA falls back to the planned route, never a
straight line, and the rider and driver see the same minutes; the receipt says how it was paid
(never "pending") and names the trip's zone."""

import asyncio
import json
from datetime import datetime, timedelta, timezone as dt_tz
from decimal import Decimal as D
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from base.market_dates import stamp
from servers.consumers import DriverLocationConsumer, TripStatusConsumer
from servers.ride import eta
from servers.ride.models import Trip, TripStatus
from servers.ride.receipts import payment_status_words
from servers.ride.route_eta import along
from servers.safety.geometry import decode_polyline
from servers.sharing.services import _encode

pytestmark = pytest.mark.django_db

# Mind Space to RGIA, roughly along the ORR: the QA trip that read 101 min against the driver's 39.
MIND_SPACE = (17.4410, 78.3810)
RGIA = (17.2403, 78.4294)
ROUTE = [MIND_SPACE, (17.4200, 78.3400), (17.3600, 78.3300), (17.3000, 78.3600), (17.2600, 78.4000), RGIA]


def _trip(rider, driver, code='in_progress', route=True, started=None):
    st, _ = TripStatus.objects.get_or_create(status_code=code)
    trip = Trip.objects.create(
        user_id=rider, driver_id=driver.driver,
        pickup_lat=D(str(MIND_SPACE[0])), pickup_long=D(str(MIND_SPACE[1])),
        destination_lat=D(str(RGIA[0])), destination_long=D(str(RGIA[1])),
        estimated_fare=D('769.00'), status_id=st, started_at=started)
    if route:
        poly = _encode(ROUTE)
        _, length = along(decode_polyline(poly), *MIND_SPACE)
        trip.planned_route_polyline = poly
        trip.planned_route_distance_m = int(length)
        trip.planned_route_duration_s = 39 * 60
        trip.save()
    return trip


@pytest.fixture
def no_live_routing():
    with mock.patch.object(eta, '_routed', return_value=None):
        yield


def test_airport_trip_reads_the_planned_39_minutes_not_101(auth_client_rider, auth_client_driver, no_live_routing):
    trip = _trip(auth_client_rider[1], auth_client_driver[1])
    out = eta.compute(trip, driver_at=MIND_SPACE)
    assert out['source'] == 'planned_route'
    assert abs(out['drop_eta_min'] - 39) <= 1
    straight = eta._minutes(eta.road_metres(eta.haversine_m(*MIND_SPACE, *RGIA)), 'IN')
    assert straight > 60, 'the old fallback, for the record'


def test_it_counts_down_along_the_route(auth_client_rider, auth_client_driver, no_live_routing):
    trip = _trip(auth_client_rider[1], auth_client_driver[1])
    start = eta.compute(trip, driver_at=MIND_SPACE)['drop_eta_min']
    later = eta.compute(trip, driver_at=ROUTE[3])['drop_eta_min']
    near = eta.compute(trip, driver_at=(RGIA[0] + 0.0005, RGIA[1]))['drop_eta_min']
    assert start > later > near >= 1


def test_off_the_route_still_uses_the_plan(auth_client_rider, auth_client_driver):
    trip = _trip(auth_client_rider[1], auth_client_driver[1])
    off = (ROUTE[2][0], ROUTE[2][1] - 0.01)   # about 1 km west of the route: live routing says no
    with mock.patch('servers.ride.route_eta.request_reroute'):
        out = eta.compute(trip, driver_at=off)
    assert out['source'] == 'planned_route'
    assert out['drop_eta_min'] < 39


def test_duration_only_plan_counts_down_from_the_start(auth_client_rider, auth_client_driver, no_live_routing):
    now = datetime(2026, 12, 1, 7, 0, tzinfo=dt_tz.utc)
    trip = _trip(auth_client_rider[1], auth_client_driver[1], started=now - timedelta(minutes=10))
    trip.planned_route_polyline = None
    out = eta.compute(trip, driver_at=ROUTE[2], now=now)
    assert out['drop_eta_min'] == 29 and out['source'] == 'planned_route'


def test_no_planned_route_means_no_eta_not_a_guess(auth_client_rider, auth_client_driver, no_live_routing):
    trip = _trip(auth_client_rider[1], auth_client_driver[1], route=False)
    assert eta.compute(trip, driver_at=MIND_SPACE) is None


def test_rider_and_driver_minutes_agree(auth_client_rider, auth_client_driver, no_live_routing):
    """One estimate per ping: the rider's copy goes through the trip group, the driver's back on
    its own location socket. Same payload, so the minutes agree."""
    trip = _trip(auth_client_rider[1], auth_client_driver[1])
    payload = eta.compute(trip, driver_at=ROUTE[1])
    driver = DriverLocationConsumer()
    driver.channel_layer = mock.Mock(group_send=mock.AsyncMock())
    driver.send = mock.AsyncMock()
    with mock.patch.object(eta, 'for_trip_id', return_value=payload):
        asyncio.run(driver._maybe_push_eta(trip.id, *ROUTE[1]))
    group_event = driver.channel_layer.group_send.call_args.args[1]
    rider_frames = []
    rider = TripStatusConsumer()
    rider.participation = 'rider'
    rider._queue_location_frame = rider_frames.append
    asyncio.run(rider.trip_eta_update(group_event))
    driver_frame = json.loads(driver.send.call_args.kwargs['text_data'])
    assert driver_frame['type'] == 'trip_eta_update'
    assert abs(rider_frames[0]['eta']['drop_eta_min'] - driver_frame['eta']['drop_eta_min']) <= 1


def test_the_driver_command_socket_stays_clean():
    frames = []
    consumer = TripStatusConsumer()
    consumer.participation = 'assigned_driver'
    consumer._queue_location_frame = frames.append
    asyncio.run(consumer.trip_eta_update({'trip_id': 7, 'eta': {'drop_eta_min': 4}}))
    assert frames == []


@pytest.mark.parametrize('method,status,words', [
    ('cash', 'completed', 'Paid in cash'), ('card', 'completed', 'Paid by card'),
    ('upi', 'completed', 'Paid by UPI'), ('cash', 'pending', 'To pay in cash'),
    ('card', 'processing', 'Payment in progress'), ('cash', 'refunded', 'Refunded'),
])
def test_payment_status_in_words(method, status, words):
    assert payment_status_words(method, status) == words
    assert 'pending' not in words.lower()


def test_stamp_names_the_zone():
    at = datetime(2026, 12, 1, 7, 15, tzinfo=dt_tz.utc)
    assert stamp(at.astimezone(ZoneInfo('Asia/Kolkata')), 'IN') == '1 Dec 2026, 12:45 PM IST'
    assert stamp(at.astimezone(ZoneInfo('America/Denver')), 'US') == 'Dec 1, 2026, 12:15 AM MST'


def test_pdf_is_rebuilt_once_the_cash_is_collected(auth_client_rider, auth_client_driver, settings, tmp_path):
    from django.core.files.storage import FileSystemStorage
    from django.utils import timezone
    from servers.ride.models import FarePricing, Receipt
    from servers.ride.receipts import _build_receipt_pdf, issue_receipt

    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    client, rider = auth_client_rider
    trip = _trip(rider, auth_client_driver[1], code='completed')
    Trip.objects.filter(pk=trip.pk).update(completed_at=timezone.now(), final_fare_minor=76900,
                                           payment_method='cash', payment_status='pending')
    trip.refresh_from_db()
    FarePricing.objects.create(trip_id=trip, base_fare=D('60'), distance_fare=D('600'), time_fare=D('109'),
                               surge_multiplier=D('1.00'), total_fare=D('769'))
    local = FileSystemStorage(location=str(tmp_path), base_url='/media/test/')
    seen = []
    real = _build_receipt_pdf

    def spy(receipt):
        trip_now = Trip.objects.get(pk=receipt.trip_id_id)
        seen.append(payment_status_words(trip_now.payment_method, trip_now.payment_status))
        return real(receipt)

    with mock.patch.object(Receipt._meta.get_field('pdf_file'), 'storage', local), \
            mock.patch('servers.ride.receipts._build_receipt_pdf', side_effect=spy):
        issue_receipt(trip)
        Trip.objects.filter(pk=trip.pk).update(payment_status='completed')
        r = client.get(f'/api/v1/ride/trip/{trip.id}/receipt/pdf/')
        assert r.status_code == 200, r.content
        client.get(f'/api/v1/ride/trip/{trip.id}/receipt/pdf/')   # settled: no third build
    assert seen == ['To pay in cash', 'Paid in cash']
    assert Receipt.objects.get(trip_id=trip).payment_status == 'completed'
