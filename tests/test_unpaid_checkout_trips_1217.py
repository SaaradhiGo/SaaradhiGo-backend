"""17 Dec: GET /payments/unpaid/trips/ lists every completed trip the rider still pays by checkout,
at any age (QA trip 1426: pending, no order, the app had closed). US card trips (charged on the card
held at booking) are never listed. The booking block reads the same list (test_unpaid_blocks_booking_1217)."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from servers.payments import unpaid
from servers.payments.models import Payment
from servers.ride.models import Trip
from test_driver_earnings_period import driver  # noqa: F401
from test_unpaid_trips_1115 import _failed_trip, _rider

pytestmark = pytest.mark.django_db


def _india_trip(driver, rider, *, method='card', status='pending', fare='343', days_ago=2):  # noqa: F811
    t = _failed_trip(driver, rider, method=method, fare=fare, card=False, payment_failed=False)
    t.currency, t.payment_status = 'INR', status
    t.completed_at = timezone.now() - timedelta(days=days_ago)
    t.save(update_fields=['currency', 'payment_status', 'completed_at'])
    Payment.objects.create(trip_id=t, user_id=rider, amount=Decimal(fare), method='online', status='pending')
    return t


def _listed(rider):
    client = APIClient()
    client.force_authenticate(user=rider)
    body = client.get('/api/v1/payments/unpaid/trips/').json()
    return body.get('data', body)['trips']


def test_an_old_pending_india_card_trip_is_listed_with_its_amount(driver):  # noqa: F811
    rider = _rider()
    older = _india_trip(driver, rider, days_ago=3)
    newer = _india_trip(driver, rider, fare='356', days_ago=1)
    trips = _listed(rider)
    assert [t['trip_id'] for t in trips] == [newer.id, older.id]
    assert trips[1]['amount'] == '343.00' and trips[1]['currency'] == 'INR'
    assert trips[1]['payment_method'] == 'card' and trips[1]['completed_at']


def test_paid_cash_us_card_and_other_riders_trips_are_not_listed(driver):  # noqa: F811
    rider, other = _rider(1), _rider(2)
    _india_trip(driver, rider, status='completed')
    _india_trip(driver, rider, method='cash')
    _failed_trip(driver, rider)  # a US-style card hold that failed: retried on the card
    us = _india_trip(driver, rider)
    us.currency = 'USD'
    us.save(update_fields=['currency'])
    _india_trip(driver, other)
    assert _listed(rider) == []


def test_a_listed_trip_blocks_booking_once_its_grace_is_over(driver):  # noqa: F811
    rider = _rider()
    trip = _india_trip(driver, rider)
    Trip.objects.filter(pk=trip.pk).update(completed_at=timezone.now() - timedelta(minutes=5))
    assert len(_listed(rider)) == 1
    assert unpaid.refusal_for(rider) is None  # the trip ended 5 minutes ago: the grace
    Trip.objects.filter(pk=trip.pk).update(completed_at=timezone.now() - timedelta(minutes=20))
    assert unpaid.refusal_for(rider)['trip_ids'] == [trip.id]


def test_a_rider_must_be_signed_in():
    assert APIClient().get('/api/v1/payments/unpaid/trips/').status_code == 401
