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
    (5, None, False),    # the trip ended 5 minutes ago: the grace
    (120, 10, True),     # an attempt 10 minutes ago no longer restarts the grace
])
def test_india_the_grace_runs_from_the_trip_end_only(driver, minutes_ago, paid_at, blocked):  # noqa: F811
    rider = _rider()
    _india(driver, rider, status='processing', minutes_ago=minutes_ago, paid_at=paid_at)
    assert (_booking_refusal(rider) is not None) is blocked


def test_the_grace_is_a_setting(driver, settings):  # noqa: F811
    rider = _rider()
    _india(driver, rider, minutes_ago=20)
    assert _booking_refusal(rider) is not None
    settings.UNPAID_BOOKING_GRACE_MINUTES = 30
    assert _booking_refusal(rider) is None


def _ordered(paid_trip, order_minutes, completed_minutes=60):  # noqa: F811
    """The trip ended `completed_minutes` ago; the rider opened checkout `order_minutes` ago."""
    created = _bearer(paid_trip.rider).post('/api/v1/payments/create-order/', {'trip_id': paid_trip.trip.id},
                                            format='json')
    assert created.status_code == 201, created.content
    Trip.objects.filter(pk=paid_trip.trip.pk).update(currency='INR', completed_at=_ago(completed_minutes))
    Payment.objects.filter(trip_id=paid_trip.trip).update(created_at=_ago(order_minutes))
    PaymentOrder.objects.update(created_at=_ago(order_minutes))
    return Payment.objects.get(trip_id=paid_trip.trip)


def test_india_tap_pay_close_book_is_closed(rzp, paid_trip):  # noqa: F811
    """A fresh order alone never lifts the block: only Razorpay saying a payment is being made."""
    payment = _ordered(paid_trip, order_minutes=1)
    assert _booking_refusal(paid_trip.rider)['trip_id'] == paid_trip.trip.id
    payment = _ordered(paid_trip, order_minutes=0)  # and again: still blocked
    assert _booking_refusal(paid_trip.rider) is not None
    # The rider is actually paying (UPI app open, payment created at Razorpay): not counted.
    pay = rzp.server.add_payment(payment.gateway_order_id, 'created')
    pay['created_at'] = int(timezone.now().timestamp())
    assert _booking_refusal(paid_trip.rider) is None
    # ... but an abandoned attempt older than the grace is not "being paid".
    pay['created_at'] = int(_ago(20).timestamp())
    assert _booking_refusal(paid_trip.rider) is not None


def test_india_paid_at_razorpay_but_the_webhook_is_late_books(rzp, paid_trip):  # noqa: F811
    payment = _ordered(paid_trip, 30)
    assert _booking_refusal(paid_trip.rider)['trip_id'] == paid_trip.trip.id
    rzp.server.add_payment(payment.gateway_order_id, 'captured')
    assert _booking_refusal(paid_trip.rider) is None
    paid_trip.trip.refresh_from_db()
    assert paid_trip.trip.payment_status == 'completed'
    assert Payment.objects.get(pk=payment.pk).status == 'completed'


def test_india_the_check_is_brief_and_a_gateway_error_lets_the_booking_through(rzp, paid_trip):  # noqa: F811
    """18 Dec (owner): an attempted payment the gateway cannot confirm never blocks (see 1218 tests)."""
    _ordered(paid_trip, 30)
    rzp.server.fail('GET', r'/orders/[^/]+$', 500)
    with mock.patch.object(unpaid, 'queue_recheck') as recheck:
        assert _booking_refusal(paid_trip.rider) is None
    recheck.assert_called_once_with(paid_trip.trip.id)
    assert rzp.server.calls_to('GET', '/orders/')[-1]['timeout'] == unpaid.CHECK_TIMEOUT


def test_india_the_check_stops_at_the_first_trip_confirmed_unpaid(rzp, paid_trip, driver):  # noqa: F811
    older = _india(driver, paid_trip.rider, minutes_ago=600)
    _ordered(paid_trip, 30)
    before = len(rzp.server.calls)
    refusal = _booking_refusal(paid_trip.rider)
    assert refusal['trip_id'] == paid_trip.trip.id and refusal['trip_ids'] == [paid_trip.trip.id, older.id]
    # The newest trip's order and its payments only; the older trip is listed, not asked.
    assert len(rzp.server.calls) - before == 2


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
    assert unpaid.refusal_for(world['rider'])['trip_ids'] == [trip.id]
    # The booking socket blocks it too, from local data only (review of #418).
    assert _booking_refusal(world['rider'])['trip_id'] == trip.id


@FAKE
def test_us_a_capture_still_pending_in_the_grace_does_not_block(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=5)
    assert unpaid.refusal_for(world['rider']) is None
    assert CardHold.objects.get(trip=trip).status == CardHold.AUTHORISED  # nothing captured early


@FAKE
def test_us_a_capture_pending_past_the_grace_is_captured_before_refusing(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=30)
    assert unpaid.refusal_for(world['rider']) is None
    trip.refresh_from_db()
    assert trip.payment_status == 'completed' and CardHold.objects.get(trip=trip).status == CardHold.CAPTURED
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1


@FAKE
def test_us_already_captured_at_stripe_is_not_refused_nor_captured_twice(world):  # noqa: F811
    from integrations.payments.fake_card import FakeCardGateway

    trip = _us_trip(world, minutes_ago=30)
    with mock.patch.object(FakeCardGateway, 'get_intent', return_value={'id': 'x', 'status': 'succeeded'}), \
            mock.patch.object(FakeCardGateway, 'capture_hold') as capture:
        assert unpaid.refusal_for(world['rider']) is None
    capture.assert_not_called()
    assert CardHold.objects.get(trip=trip).status == CardHold.CAPTURED


@FAKE
def test_us_a_capture_that_fails_on_the_check_blocks(world):  # noqa: F811
    from integrations.payments.fake_card import FakeCardGateway

    trip = _us_trip(world, minutes_ago=30)
    # 18 Dec: the saved card is charged next; declined there too, the trip is unpaid.
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value=None), \
            mock.patch.object(FakeCardGateway, 'get_intent', return_value={'id': 'x', 'status': 'canceled'}), \
            mock.patch.object(FakeCardGateway, 'charge_saved', return_value={'error': 'x', 'decline_code': 'x'}):
        assert unpaid.refusal_for(world['rider'])['trip_id'] == trip.id
    trip.refresh_from_db()
    assert trip.payment_status == 'failed'


@FAKE
def test_us_paying_now_allows_the_hold_and_booking_at_once(world):  # noqa: F811
    _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    assert _hold(world).status_code == 409
    paid = _api(world['rider']).post('/api/v1/payments/unpaid/pay/')
    assert paid.status_code == 200 and paid.json()['data']['result'] == 'paid'
    assert unpaid.refusal_for(world['rider']) is None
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


@FAKE
def test_us_captured_at_stripe_but_unpaid_here_is_settled_and_drops_off_every_view(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=30, hold_status=CardHold.CAPTURED)
    assert unpaid.blocking_trip_for(world['rider']) == trip
    assert unpaid.refusal_for(world['rider']) is None
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1
    assert unpaid.blocking_trip_for(world['rider']) is None
    assert _api(world['rider']).get('/api/v1/payments/unpaid/').json()['data']['unpaid'] is None


@FAKE
def test_us_overdue_holds_are_captured_by_the_sweep_once_with_the_same_key_and_amount(world):  # noqa: F811
    from integrations.payments.fake_card import FakeCardGateway
    from servers.payments.card_hold import capture_overdue_holds
    from servers.payments.tasks import capture_overdue_holds as task

    overdue = _us_trip(world, minutes_ago=30)
    fresh = _us_trip(world, minutes_ago=5)
    real = FakeCardGateway.capture_hold
    with mock.patch.object(FakeCardGateway, 'capture_hold', autospec=True, side_effect=real) as capture:
        assert capture_overdue_holds() == {'captured': 1}
        assert task() == {}  # a second run: nothing left, nothing charged twice
    assert capture.call_count == 1
    _, intent, amount = capture.call_args.args
    assert intent == f'pi_{overdue.id}' and amount == 1840
    assert capture.call_args.kwargs['reference'] == f'capture_trip_{overdue.id}'
    assert CardHold.objects.get(trip=fresh).status == CardHold.AUTHORISED


@FAKE
def test_us_a_concurrent_capture_in_flight_never_marks_the_trip_failed(world):  # noqa: F811
    from integrations.payments.fake_card import FakeCardGateway
    from servers.payments.card_hold import capture_for_trip

    trip = _us_trip(world, minutes_ago=30)
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value={'error': 'in use', 'conflict': True}), \
            mock.patch('servers.payments.unpaid.on_payment_failed') as failed:
        assert capture_for_trip(trip.id) == 'in_progress'
        with mock.patch.object(FakeCardGateway, 'capture_hold', return_value={'error': 'x', 'transport': True}):
            assert capture_for_trip(trip.id) == 'in_progress'
    failed.assert_not_called()
    trip.refresh_from_db()
    assert trip.payment_status == 'pending' and CardHold.objects.get(trip=trip).status == CardHold.AUTHORISED


@FAKE
def test_us_the_losing_capture_after_the_winner_committed_keeps_the_trip_paid(world):  # noqa: F811
    from integrations.payments.fake_card import FakeCardGateway
    from servers.payments.card_hold import capture_for_trip

    trip = _us_trip(world, minutes_ago=30)
    assert capture_for_trip(trip.id) == 'captured'          # the winner
    CardHold.objects.filter(trip=trip).update(status=CardHold.AUTHORISED)  # the loser read it before
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value={'error': 'declined'}), \
            mock.patch('servers.payments.unpaid.on_payment_failed') as failed:
        assert capture_for_trip(trip.id) == 'captured'
    failed.assert_not_called()
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1


@FAKE
def test_us_a_trip_in_progress_is_never_blocked(world):  # noqa: F811
    past = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    live = _trip(world, status='in_progress')
    Trip.objects.filter(pk=live.pk).update(currency='USD', payment_status='pending')
    refusal = unpaid.refusal_for(world['rider'])
    assert refusal['trip_ids'] == [past.id] and live.id not in refusal['trip_ids']
    api = _api(world['rider'])
    assert api.get('/api/v1/ride/active/').status_code == 200
    assert api.post('/api/v1/sos/', {'trip_id': live.id, 'event_type': 'panic'}, format='json').status_code in (200, 201)


@FAKE
def test_us_pay_now_charges_only_the_named_trip_of_the_caller(world):  # noqa: F811
    from django.contrib.auth import get_user_model

    mine = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    other = get_user_model().objects.create_user(phone_number='+12085550499', role='rider')
    theirs = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    Trip.objects.filter(pk=theirs.pk).update(user_id=other)
    CardHold.objects.filter(trip=theirs).update(user=other)
    api = _api(world['rider'])
    r = api.post('/api/v1/payments/unpaid/pay/', {'trip_id': theirs.id}, format='json')
    assert r.status_code == 200 and r.json()['data']['result'] == 'nothing_to_pay'
    r = api.post('/api/v1/payments/unpaid/pay/', {'trip_id': mine.id}, format='json')
    assert r.json()['data'] == {'unpaid': None, 'result': 'paid', 'trip_id': mine.id}
    assert Trip.objects.get(pk=theirs.pk).payment_status == 'failed'



@FAKE
def test_us_the_sweep_takes_the_oldest_hold_first(world):  # noqa: F811
    from servers.payments.card_hold import capture_overdue_holds

    newer = _us_trip(world, minutes_ago=30)
    older = _us_trip(world, minutes_ago=300)
    assert capture_overdue_holds(limit=1) == {'captured': 1}
    assert CardHold.objects.get(trip=older).status == CardHold.CAPTURED
    assert CardHold.objects.get(trip=newer).status == CardHold.AUTHORISED


@FAKE
def test_us_a_hold_stuck_for_six_sweeps_raises_one_alert(world, caplog):  # noqa: F811
    from django.core.cache import cache

    from integrations.payments.fake_card import FakeCardGateway
    from servers.payments.card_hold import CAPTURE_STUCK_AFTER, capture_overdue_holds

    trip = _us_trip(world, minutes_ago=30)
    cache.delete(f'card_capture_stuck:{trip.id}')
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value={'error': 'x', 'transport': True}), \
            mock.patch('servers.command_centre.services.raise_alert') as alert:
        for sweep in range(1, CAPTURE_STUCK_AFTER + 2):
            capture_overdue_holds()
            assert alert.call_count == (1 if sweep >= CAPTURE_STUCK_AFTER else 0)
    kind = alert.call_args.args[0]
    assert kind == 'finance.card_capture_stuck' and alert.call_args.kwargs['source_id'] == trip.id
    assert [r for r in caplog.records if r.levelname == 'ERROR' and 'card capture stuck' in r.getMessage()]
