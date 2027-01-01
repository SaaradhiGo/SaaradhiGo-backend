"""Round 20 item 1: trip 1525 was quoted ₹596 and charged ₹598 — the pickup waiting charge.

The driver arrived, the ride started 4 min 47 s later: 4 whole minutes, 3 free, 1 x ₹2. These tests
pin that arithmetic, the waiting line on the receipt the trip summary shows, the rider's `waiting`
field, and the "waiting charge has started" push. Fake people only.
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.utils import timezone

from servers.ride import invoice_lines
from servers.ride import waiting as waiting_mod
from servers.ride.waiting import apply_waiting, send_started_notice, waiting_view
from tests.test_money_minor_units_parity import HYD, _people, _quote, market  # noqa: F401

pytestmark = pytest.mark.django_db
D = Decimal
TERMS = {'item_code': 'waiting-charge', 'free_minutes': 3, 'per_minute_minor': 200,
         'words': 'First 3 min of waiting free, then ₹2/min', 'sample': True}


def _trip(market, status='reached', started_after=None, terms=TERMS, people=None):  # noqa: F811
    from servers.ride.models import FarePricing, Trip, TripStatus

    rider, driver = people or _people()
    q = _quote('IN', '12.0', '30', '1.00', False)
    t0 = timezone.now() - timedelta(minutes=10)
    trip = Trip.objects.create(
        user_id=rider, driver_id=driver, zone=market['IN'], pickup_lat=HYD[0], pickup_long=HYD[1],
        destination_lat=HYD[0], destination_long=HYD[1], estimated_fare=D(q['total_fare']),
        estimated_distance_km=D('12.0'), estimated_duration_min=D('30'), surge_multiplier=q['surge_multiplier'],
        requested_vehicle_type=market['vt'], payment_method='cash', reached_at=t0,
        started_at=(t0 + started_after) if started_after else None,
        status_id=TripStatus.objects.get_or_create(status_code=status)[0])
    FarePricing.objects.create(trip_id=trip, base_fare=q['base_fare'], distance_fare=q['distance_fare'],
                               time_fare=q['time_fare'], surge_multiplier=q['surge_multiplier'],
                               total_fare=D(q['total_fare']), waiting_terms=terms)
    return trip


def test_trip_1525_four_minutes_47_seconds_is_one_paid_minute_of_two_rupees(market):  # noqa: F811
    from servers.ride.models import TripStatus
    from servers.ride.receipts import issue_receipt, receipt_invoice

    trip = _trip(market, started_after=timedelta(minutes=4, seconds=47))
    quoted = trip.estimated_fare
    assert apply_waiting(trip) == 200
    trip.status_id = TripStatus.objects.get_or_create(status_code='completed')[0]
    trip.completed_at = timezone.now()
    trip.save()
    assert trip.final_fare == quoted + D('2.00') and trip.waiting_minutes == 1

    # The trip summary and receipt: Waiting is its own line and the lines add up to the charged total.
    receipt = issue_receipt(trip)
    assert receipt.total_fare == trip.final_fare
    inv = receipt_invoice(trip, total=receipt.total_fare, gst_amount=receipt.gst_amount, currency='INR')
    assert invoice_lines.adds_up(inv)
    assert any(x['code'] == 'waiting' and x['label'] == 'Waiting (1 min after 3 free)' for x in inv['lines'])

    view = waiting_view(trip)
    assert view['minutes'] == 1 and view['amount'] == '2.00' and view['amount_words'] == '₹2'


def test_before_the_start_the_rider_sees_when_charging_begins(market):  # noqa: F811
    trip = _trip(market)
    view = waiting_view(trip)
    assert view['free_minutes'] == 3 and view['per_minute'] == '2.00' and view['per_minute_words'] == '₹2'
    assert view['charging_from'] == (trip.reached_at + timedelta(minutes=3)).isoformat()
    assert view['minutes'] is None and view['amount'] is None


def test_no_terms_or_free_waiting_means_no_waiting_field(market):  # noqa: F811
    first = _trip(market, terms=None)
    assert waiting_view(first) is None
    people = (first.user_id, first.driver_id)
    assert waiting_view(_trip(market, terms={**TERMS, 'per_minute_minor': 0}, people=people)) is None


def test_only_the_trips_rider_and_driver_get_the_field(market, rf):  # noqa: F811
    from django.contrib.auth import get_user_model
    User = get_user_model()  # noqa: N806
    from servers.ride.serializers import TripDetailSerializer

    trip = _trip(market)
    req = rf.get('/')
    req.user = trip.user_id
    assert TripDetailSerializer(trip, context={'request': req}).data['waiting']['free_minutes'] == 3
    req.user = User.objects.create(phone_number='+919888000777', username='stranger-r20')
    assert TripDetailSerializer(trip, context={'request': req}).data['waiting'] is None


def test_the_started_push_goes_while_the_rider_still_keeps_the_driver_waiting(market):  # noqa: F811
    trip = _trip(market)
    with mock.patch('servers.notifications.direct.push.send_push_notification') as push:
        assert send_started_notice(trip.id, trip.reached_at.isoformat()) is True
    (user, title, body, data), _ = push.call_args
    assert title == 'Waiting charge has started'
    assert body == 'Your driver has waited 3 min. Waiting now costs ₹2/min until your ride starts.'
    assert data['type'] == 'waiting_charge_started' and data['trip_id'] == str(trip.id)


def test_no_push_once_the_ride_started_or_for_an_older_arrival(market):  # noqa: F811
    started = _trip(market, status='in_progress', started_after=timedelta(minutes=2))
    waiting = _trip(market, people=(started.user_id, started.driver_id))
    with mock.patch('servers.notifications.direct.push.send_push_notification') as push:
        assert send_started_notice(started.id, started.reached_at.isoformat()) is False
        assert send_started_notice(waiting.id, (waiting.reached_at - timedelta(minutes=1)).isoformat()) is False
    push.assert_not_called()


def test_the_push_is_queued_for_the_end_of_the_free_minutes(market):  # noqa: F811
    trip = _trip(market)
    with mock.patch('servers.ride.tasks.notify_waiting_charge_started.apply_async') as queue:
        waiting_mod.schedule_started_notice(trip)
    (args,), kwargs = queue.call_args
    assert args == (trip.pk, trip.reached_at.isoformat()) and kwargs['countdown'] == 185
