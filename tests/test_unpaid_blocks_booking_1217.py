"""17 Dec (owner): an unpaid online ride blocks new bookings until paid, in India and the US.

Pending, processing or failed all count, after a 15-minute grace from the trip's end or its latest
payment attempt (a setting); the gateway is asked first; SOS, Help, receipts and a trip in progress
are never blocked; booking is allowed again the moment the payment succeeds."""
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from servers.payments import unpaid
from servers.payments.models import CardHold, Payment, PaymentOrder
from servers.ride.models import Trip, TripStatus
from test_driver_earnings_period import driver  # noqa: F401
from test_payment_gateway_contract import _client as _bearer, paid_trip, rzp  # noqa: F401
from test_unpaid_trips_1115 import _failed_trip, _rider
from tests.test_usa_payments_1114 import FAKE, _quote, _trip, world  # noqa: F401

pytestmark = pytest.mark.django_db


def _ago(minutes):
    return timezone.now() - timedelta(minutes=minutes)


def _india(driver, rider, *, status='pending', minutes_ago=30, method='upi', fare='343', paid_at=None):  # noqa: F811
    """A completed India trip still to pay by checkout; with `paid_at`, a payment attempt then."""
    t = _failed_trip(driver, rider, method=method, fare=fare, card=False, payment_failed=False)
    Trip.objects.filter(pk=t.pk).update(currency='INR', payment_status=status, completed_at=_ago(minutes_ago))
    if paid_at is not None:
        p = Payment.objects.create(trip_id=t, user_id=rider, amount=Decimal(fare), method='online',
                                   status='failed' if status == 'failed' else 'processing')
        Payment.objects.filter(pk=p.pk).update(created_at=_ago(paid_at))
    t.refresh_from_db()
    return t


def _booking_refusal(rider):
    """What the booking socket answers before creating a trip (servers/consumers.py)."""
    from servers.consumers import RideRequestConsumer

    consumer = RideRequestConsumer()
    consumer.user = rider
    with mock.patch('servers.ride.rider_booking.phone_required', return_value=False):
        return RideRequestConsumer._rider_booking_refusal.__wrapped__(consumer, None, None, 'upi')


def _api(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


# --- India -----------------------------------------------------------------------------------

@pytest.mark.parametrize('status', ['pending', 'processing', 'failed'])
def test_india_an_unpaid_trip_past_the_grace_blocks_booking_with_the_amount(driver, status):  # noqa: F811
    rider = _rider()
    trip = _india(driver, rider, status=status, minutes_ago=40, paid_at=35 if status != 'pending' else None)
    refusal = _booking_refusal(rider)
    assert refusal['code'] == 'UNPAID_LAST_TRIP' and refusal['message'] == 'Pay for your last trip'
    assert refusal['trip_id'] == trip.id and refusal['amount'] == '343.00' and refusal['currency'] == 'INR'
    assert refusal['trip_ids'] == [trip.id] and refusal['pay_by'] == 'checkout'
    assert refusal['can_retry_card'] is False


def test_india_the_block_and_the_unpaid_list_always_agree(driver):  # noqa: F811
    rider = _rider()
    older = _india(driver, rider, minutes_ago=600)
    newer = _india(driver, rider, status='failed', fare='120', minutes_ago=90, paid_at=80)
    _india(driver, rider, method='cash', minutes_ago=600)
    _india(driver, rider, method='deferred', minutes_ago=600)
    funded = _india(driver, rider, minutes_ago=600)
    Trip.objects.filter(pk=funded.pk).update(end_rule='platform_funded')
    listed = _api(rider).get('/api/v1/payments/unpaid/trips/').json()['data']['trips']
    refusal = _booking_refusal(rider)
    assert [t['trip_id'] for t in listed] == refusal['trip_ids'] == [newer.id, older.id]
    assert refusal['trip_id'] == newer.id and refusal['total_amount'] == '463.00'


def test_india_a_promo_covered_trip_never_blocks(driver):  # noqa: F811
    rider = _rider()
    _india(driver, rider, minutes_ago=600)
    with mock.patch('servers.promotions.rider_promos.payable', return_value=Decimal('0')):
        assert _booking_refusal(rider) is None


@pytest.mark.parametrize('minutes_ago, paid_at, blocked', [
    (5, None, False),    # the trip ended 5 minutes ago
    (120, 10, False),    # a payment attempt 10 minutes ago
    (120, 20, True),     # the latest attempt is past the grace too
])
def test_india_the_grace_runs_from_the_trip_end_or_the_latest_attempt(driver, minutes_ago, paid_at, blocked):  # noqa: F811
    rider = _rider()
    _india(driver, rider, status='processing', minutes_ago=minutes_ago, paid_at=paid_at)
    assert (_booking_refusal(rider) is not None) is blocked


def test_india_a_new_order_restarts_the_grace_and_the_grace_is_a_setting(driver, settings):  # noqa: F811
    rider = _rider()
    trip = _india(driver, rider, status='processing', minutes_ago=120, paid_at=100)
    PaymentOrder.objects.create(payment=Payment.objects.get(trip_id=trip), order_id='order_new')
    assert _booking_refusal(rider) is None
    PaymentOrder.objects.update(created_at=_ago(20))
    assert _booking_refusal(rider) is not None
    settings.UNPAID_BOOKING_GRACE_MINUTES = 30
    assert _booking_refusal(rider) is None


def _ordered(paid_trip, minutes):  # noqa: F811
    """The rider opened checkout `minutes` ago: a processing payment with a Razorpay order."""
    created = _bearer(paid_trip.rider).post('/api/v1/payments/create-order/', {'trip_id': paid_trip.trip.id},
                                            format='json')
    assert created.status_code == 201, created.content
    Trip.objects.filter(pk=paid_trip.trip.pk).update(currency='INR', completed_at=_ago(minutes + 5))
    Payment.objects.filter(trip_id=paid_trip.trip).update(created_at=_ago(minutes))
    PaymentOrder.objects.update(created_at=_ago(minutes))
    return Payment.objects.get(trip_id=paid_trip.trip)


def test_india_paid_at_razorpay_but_the_webhook_is_late_books(rzp, paid_trip):  # noqa: F811
    payment = _ordered(paid_trip, 30)
    assert _booking_refusal(paid_trip.rider)['trip_id'] == paid_trip.trip.id
    rzp.server.add_payment(payment.gateway_order_id, 'captured')
    assert _booking_refusal(paid_trip.rider) is None
    paid_trip.trip.refresh_from_db()
    assert paid_trip.trip.payment_status == 'completed'
    assert Payment.objects.get(pk=payment.pk).status == 'completed'


def test_india_a_gateway_error_on_the_check_leaves_the_block(rzp, paid_trip):  # noqa: F811
    _ordered(paid_trip, 30)
    rzp.server.fail('GET', r'/orders/[^/]+$', 500)
    assert _booking_refusal(paid_trip.rider)['code'] == 'UNPAID_LAST_TRIP'


def test_india_booking_is_allowed_the_moment_the_payment_succeeds(driver):  # noqa: F811
    rider = _rider()
    trip = _india(driver, rider, status='failed', minutes_ago=90, paid_at=60)
    assert _booking_refusal(rider) is not None
    # What verify / the webhook writes when the checkout succeeds: no grace to wait out.
    Payment.objects.filter(trip_id=trip).update(status='completed')
    Trip.objects.filter(pk=trip.pk).update(payment_status='completed')
    assert _booking_refusal(rider) is None
    assert _api(rider).get('/api/v1/payments/unpaid/').json()['data']['unpaid'] is None


# --- Never blocked: SOS, Help, receipts, a trip in progress ----------------------------------------

def test_sos_help_and_receipts_are_never_blocked(driver):  # noqa: F811
    rider = _rider()
    trip = _india(driver, rider, minutes_ago=600)
    assert _booking_refusal(rider) is not None
    api = _api(rider)
    sos = api.post('/api/v1/sos/', {'event_type': 'panic'}, format='json')
    assert sos.status_code in (200, 201), sos.content
    ticket = api.post('/api/v1/support/tickets/create/',
                      {'issue_type': 'other', 'trip_id': trip.id, 'description': 'Help with my payment.'},
                      format='json')
    assert ticket.status_code == 201, ticket.content
    receipt = SimpleNamespace(id=1, receipt_number='R-1', sent_to_email='', last_sent_at=None,
                              send_failure_reason='')
    with mock.patch('servers.ride.receipts.issue_receipt', return_value=receipt):
        resent = api.post(f'/api/v1/ride/trip/{trip.id}/receipt/resend/', {}, format='json')
    assert resent.status_code == 200, resent.content


def test_a_trip_in_progress_is_unaffected(driver):  # noqa: F811
    rider = _rider()
    _india(driver, rider, minutes_ago=600)
    live = _failed_trip(driver, rider, method='upi', card=False, payment_failed=False)
    Trip.objects.filter(pk=live.pk).update(
        status_id=TripStatus.objects.get_or_create(status_code='in_progress')[0], completed_at=None,
        currency='INR', payment_status='pending')
    assert live.id not in unpaid.refusal_for(rider)['trip_ids']
    api = _api(rider)
    active = api.get('/api/v1/ride/active/')
    assert active.status_code == 200 and str(live.id) in active.content.decode()
    sos = api.post('/api/v1/sos/', {'trip_id': live.id, 'event_type': 'panic'}, format='json')
    assert sos.status_code in (200, 201), sos.content
    assert api.get(f'/api/v1/ride/trip/{live.id}/cancel-preview/').status_code == 200


# --- US: a Stripe card whose capture failed, or is still not captured past the grace --------------

def _us_trip(world, *, status='pending', minutes_ago=30, hold_status=CardHold.AUTHORISED):  # noqa: F811
    trip = _trip(world)
    Trip.objects.filter(pk=trip.pk).update(currency='USD', payment_status=status, completed_at=_ago(minutes_ago))
    if hold_status:
        CardHold.objects.create(user=world['rider'], trip=trip, provider='fake_card', intent_id=f'pi_{trip.id}',
                                customer_id='cus_1', payment_method_id='pm_1', amount_minor=1840,
                                currency='USD', status=hold_status)
    trip.refresh_from_db()
    return trip


def _hold(world):  # noqa: F811
    return _api(world['rider']).post('/api/v1/payments/card/hold/', {'quote_id': _quote(world['rider'])},
                                     format='json')


@FAKE
def test_us_a_failed_capture_blocks_the_card_hold_with_the_amount(world):  # noqa: F811
    trip = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    res = _hold(world)
    assert res.status_code == 409 and res.json()['error']['code'] == 'UNPAID_LAST_TRIP'
    details = res.json()['error']['unpaid']
    assert details['trip_id'] == trip.id and details['amount'] == '18.40' and details['currency'] == 'USD'
    assert details['pay_by'] == 'card' and details['can_retry_card'] is True
    assert _booking_refusal(world['rider'])['trip_ids'] == [trip.id]


@FAKE
def test_us_a_capture_still_pending_in_the_grace_does_not_block(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=5)
    assert _booking_refusal(world['rider']) is None
    assert CardHold.objects.get(trip=trip).status == CardHold.AUTHORISED  # nothing captured early


@FAKE
def test_us_a_capture_pending_past_the_grace_is_captured_before_refusing(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=30)
    assert _booking_refusal(world['rider']) is None
    trip.refresh_from_db()
    assert trip.payment_status == 'completed' and CardHold.objects.get(trip=trip).status == CardHold.CAPTURED
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1


@FAKE
def test_us_already_captured_at_stripe_is_not_refused_nor_captured_twice(world):  # noqa: F811
    from integrations.payments.fake_card import FakeCardGateway

    trip = _us_trip(world, minutes_ago=30)
    with mock.patch.object(FakeCardGateway, 'get_intent', return_value={'id': 'x', 'status': 'succeeded'}), \
            mock.patch.object(FakeCardGateway, 'capture_hold') as capture:
        assert _booking_refusal(world['rider']) is None
    capture.assert_not_called()
    assert CardHold.objects.get(trip=trip).status == CardHold.CAPTURED


@FAKE
def test_us_a_capture_that_fails_on_the_check_blocks(world):  # noqa: F811
    from integrations.payments.fake_card import FakeCardGateway

    trip = _us_trip(world, minutes_ago=30)
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value=None):
        assert _booking_refusal(world['rider'])['trip_id'] == trip.id
    trip.refresh_from_db()
    assert trip.payment_status == 'failed'


@FAKE
def test_us_paying_now_allows_the_hold_and_booking_at_once(world):  # noqa: F811
    _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    assert _hold(world).status_code == 409
    paid = _api(world['rider']).post('/api/v1/payments/unpaid/pay/')
    assert paid.status_code == 200 and paid.json()['data']['result'] == 'paid'
    assert _booking_refusal(world['rider']) is None
    assert _hold(world).status_code == 201


@FAKE
def test_us_sos_help_and_receipts_are_never_blocked(world):  # noqa: F811
    trip = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    api = _api(world['rider'])
    assert api.post('/api/v1/sos/', {'event_type': 'panic'}, format='json').status_code in (200, 201)
    ticket = api.post('/api/v1/support/tickets/create/',
                      {'issue_type': 'other', 'trip_id': trip.id, 'description': 'My card was declined.'},
                      format='json')
    assert ticket.status_code == 201, ticket.content
    receipt = SimpleNamespace(id=1, receipt_number='R-1', sent_to_email='', last_sent_at=None,
                              send_failure_reason='')
    with mock.patch('servers.ride.receipts.issue_receipt', return_value=receipt):
        assert api.post(f'/api/v1/ride/trip/{trip.id}/receipt/resend/', {}, format='json').status_code == 200
