"""18 Dec (owner), two payment rules.

1. Gateway unreachable: only a trip known unpaid (no payment attempt) blocks booking. A payment
   attempted whose status cannot be confirmed lets the booking through and is re-checked; when the
   gateway answers, an unpaid trip blocks at the next booking and a paid one is settled.
2. US: a trip not charged at trip end is charged on the saved card for the accepted fare, retried
   once, receipted when paid, and otherwise left to the unpaid-ride flow. Never charged twice."""
from datetime import timedelta
from unittest import mock

import pytest
import requests
from django.core.cache import cache
from django.utils import timezone

from integrations.payments.fake_card import FakeCardGateway
from servers.payments import unpaid
from servers.payments.card_hold import capture_for_trip
from servers.payments.models import CardHold, Payment
from servers.ride.models import Trip
from test_driver_earnings_period import driver  # noqa: F401
from test_payment_gateway_contract import paid_trip, rzp  # noqa: F401
from test_unpaid_blocks_booking_1217 import _booking_refusal, _india, _ordered, _us_trip
from test_unpaid_trips_1115 import _rider
from tests.test_usa_payments_1114 import FAKE, _trip, world  # noqa: F401

pytestmark = pytest.mark.django_db

DOWN = requests.exceptions.ConnectTimeout('gateway down')
DECLINED = {'error': 'card_error card_declined', 'decline_code': 'insufficient_funds'}
NO_ANSWER = {'error': 'ReadTimeout', 'transport': True}


def _paid(n=1):
    return {'id': f'pi_charge_{n}', 'status': 'succeeded', 'latest_charge': f'ch_{n}'}


@pytest.fixture
def queued():
    """The re-check task as queued after commit: (trip_id, try) and its countdown."""
    with mock.patch('servers.payments.tasks.recheck_unpaid_trip.apply_async') as apply:
        yield apply


def _clear_recheck(trip):
    cache.delete(unpaid._recheck_key(trip.id))


# --- Rule 1, India (Razorpay) ----------------------------------------------------------------------

def test_india_no_attempt_blocks_while_razorpay_is_down_without_asking_it(rzp, driver, queued):  # noqa: F811
    rider = _rider()
    trip = _india(driver, rider, status='failed', minutes_ago=40, paid_at=35)  # no order ever issued
    rzp.server.fail('GET', r'.*', DOWN)
    before = len(rzp.server.calls)
    refusal = _booking_refusal(rider)
    assert refusal['code'] == 'UNPAID_LAST_TRIP' and refusal['trip_id'] == trip.id
    assert refusal['message'] == 'Pay for your last trip' and 'confirming' not in refusal
    assert len(rzp.server.calls) == before
    queued.assert_not_called()


def test_india_attempted_but_unconfirmable_books_and_queues_one_recheck(
        rzp, paid_trip, queued, django_capture_on_commit_callbacks):  # noqa: F811
    _ordered(paid_trip, 30)
    _clear_recheck(paid_trip.trip)
    rzp.server.fail('GET', r'^/orders', DOWN)
    with django_capture_on_commit_callbacks(execute=True):
        assert _booking_refusal(paid_trip.rider) is None
        assert _booking_refusal(paid_trip.rider) is None  # booking again: still one re-check chain
    queued.assert_called_once_with((paid_trip.trip.id, 1), countdown=unpaid.RECHECK_EVERY_SECONDS)


def test_india_the_recheck_then_blocks_an_unpaid_trip(rzp, paid_trip, queued):  # noqa: F811
    _ordered(paid_trip, 30)
    rzp.server.fail('GET', r'^/orders', DOWN)
    assert unpaid.recheck(paid_trip.trip.id, 1) == 'error'
    queued.assert_called_once_with((paid_trip.trip.id, 2), countdown=unpaid.RECHECK_EVERY_SECONDS)
    assert unpaid.recheck(paid_trip.trip.id, unpaid.RECHECK_TRIES) == 'error'
    assert queued.call_count == 1  # bounded: the last try queues nothing more
    rzp.server.faults.clear()  # Razorpay answers: no payment was made
    assert unpaid.recheck(paid_trip.trip.id, 1) == 'unpaid'
    assert _booking_refusal(paid_trip.rider)['trip_id'] == paid_trip.trip.id


def test_india_the_recheck_settles_a_paid_trip(rzp, paid_trip, queued):  # noqa: F811
    payment = _ordered(paid_trip, 30)
    rzp.server.fail('GET', r'^/orders', DOWN)
    assert _booking_refusal(paid_trip.rider) is None
    rzp.server.faults.clear()
    rzp.server.add_payment(payment.gateway_order_id, 'captured')
    assert unpaid.recheck(paid_trip.trip.id, 1) == 'paid'
    paid_trip.trip.refresh_from_db()
    assert paid_trip.trip.payment_status == 'completed'
    assert Payment.objects.get(pk=payment.pk).status == 'completed'
    assert _booking_refusal(paid_trip.rider) is None


# --- Rule 1, US (Stripe) ------------------------------------------------------------------------------

def _stripe_down():
    return mock.patch.multiple(FakeCardGateway, get_intent=mock.DEFAULT, capture_hold=mock.DEFAULT,
                               charge_saved=mock.DEFAULT)


@FAKE
def test_us_a_declined_trip_blocks_while_stripe_is_down_without_asking_it(world, queued):  # noqa: F811
    trip = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    with _stripe_down() as stripe:
        for call in stripe.values():
            call.side_effect = DOWN
        assert unpaid.refusal_for(world['rider'])['trip_id'] == trip.id
    assert not any(call.called for call in stripe.values())
    queued.assert_not_called()


@FAKE
def test_us_attempted_but_unconfirmable_books_then_the_recheck_settles(
        world, queued, django_capture_on_commit_callbacks):  # noqa: F811
    trip = _us_trip(world, minutes_ago=30)  # a hold to capture, past the grace
    _clear_recheck(trip)
    with mock.patch.object(FakeCardGateway, 'get_intent', side_effect=DOWN), \
            django_capture_on_commit_callbacks(execute=True):
        assert unpaid.refusal_for(world['rider']) is None
    queued.assert_called_once_with((trip.id, 1), countdown=unpaid.RECHECK_EVERY_SECONDS)
    assert unpaid.recheck(trip.id, 1) == 'paid'  # Stripe answers: captured and settled
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1


@FAKE
def test_us_the_recheck_then_blocks_a_trip_stripe_declines(world, queued):  # noqa: F811
    trip = _us_trip(world, minutes_ago=30)
    with mock.patch.object(FakeCardGateway, 'get_intent', side_effect=DOWN):
        assert unpaid.refusal_for(world['rider']) is None
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value={'error': 'x', 'decline_code': 'x'}), \
            mock.patch.object(FakeCardGateway, 'charge_saved', return_value=DECLINED):
        assert unpaid.recheck(trip.id, 1) == 'unpaid'
        assert unpaid.refusal_for(world['rider'])['trip_id'] == trip.id


@FAKE
def test_us_a_charge_stripe_never_answered_books_and_is_resent_with_the_same_key(world, queued):  # noqa: F811
    trip = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=NO_ANSWER) as charge:
        assert unpaid.retry_card(trip) == 'in_progress'
        assert unpaid.refusal_for(world['rider']) is None  # attempted, unconfirmable: books
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as answered:
        assert unpaid.recheck(trip.id, 1) == 'paid'
    keys = {c.kwargs['reference'] for c in charge.call_args_list + answered.call_args_list}
    assert keys == {f'trip_charge_{trip.id}_1'}  # one charge, one key, however often it is sent
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1


# --- Rule 2, US: charge the saved card when the trip end did not ---------------------------------------

def _no_hold_trip(world, *, final_minor=2500, accepted_minor=1840):  # noqa: F811
    """A US card trip that just ended with no hold; the rider's card is saved from an earlier hold."""
    trip = _trip(world)
    Trip.objects.filter(pk=trip.pk).update(currency='USD', payment_status='pending',
                                           final_fare_minor=final_minor, estimated_fare_minor=accepted_minor)
    CardHold.objects.create(user=world['rider'], provider='fake_card', intent_id=f'pi_old_{trip.id}',
                            customer_id='cus_1', payment_method_id='pm_1', amount_minor=900, currency='USD',
                            status=CardHold.CAPTURED)
    trip.refresh_from_db()
    return trip


@FAKE
def test_us_an_uncharged_trip_is_charged_the_accepted_fare_and_receipted(
        world, django_capture_on_commit_callbacks):  # noqa: F811
    from servers.ride.receipts import payment_status_words

    trip = _no_hold_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge, \
            mock.patch('servers.ride.tasks.issue_receipt_for_trip.delay') as receipt, \
            django_capture_on_commit_callbacks(execute=True):
        assert capture_for_trip(trip.id) == 'charged'
    customer, method, amount = charge.call_args.args
    assert (customer, method, amount) == ('cus_1', 'pm_1', 1840)  # the accepted fare, not the 25.00 final
    assert charge.call_args.kwargs['reference'] == f'trip_charge_{trip.id}_1'
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    receipt.assert_called_once_with(trip.id)
    assert payment_status_words(trip.payment_method, trip.payment_status) == 'Paid by card'


@FAKE
def test_us_an_expired_hold_is_charged_on_the_saved_card(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=0, hold_status=CardHold.RELEASED)
    expired = {'error': 'invalid_request_error charge_expired_for_capture', 'decline_code': 'charge_expired_for_capture'}
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value=expired), \
            mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        assert capture_for_trip(trip.id) == 'charged'
    assert charge.call_args.args[2] == 1840
    assert Trip.objects.get(pk=trip.pk).payment_status == 'completed'


@FAKE
def test_us_a_hard_decline_at_capture_is_not_charged_again(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=0)
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value={'error': 'x', 'decline_code': 'stolen_card'}), \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge:
        assert capture_for_trip(trip.id) == 'failed'
    charge.assert_not_called()


@FAKE
def test_us_one_retry_then_the_unpaid_ride_flow(world, settings):  # noqa: F811
    from rest_framework.test import APIClient

    trip = _no_hold_trip(world)
    now = timezone.now()
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=DECLINED) as charge:
        assert capture_for_trip(trip.id) == 'failed'  # the trip-end charge
        assert unpaid.charge_due_cards(now=now) == {}  # the retry waits RETRY_AFTER_MINUTES
        later = now + timedelta(minutes=unpaid.RETRY_AFTER_MINUTES + 1)
        assert unpaid.charge_due_cards(now=later) == {'declined': 1}
        assert unpaid.charge_due_cards(now=later + timedelta(hours=1)) == {}
        assert unpaid.sweep(now=later + timedelta(hours=7))['declined'] == 0
    assert charge.call_count == 2
    assert [c.kwargs['reference'] for c in charge.call_args_list] == [
        f'trip_charge_{trip.id}_1', f'trip_charge_{trip.id}_2']
    # Then the unpaid-ride flow: booking blocked with "Pay $X now" on the saved card.
    Trip.objects.filter(pk=trip.pk).update(completed_at=now - timedelta(minutes=30))
    refusal = unpaid.refusal_for(world['rider'])
    assert refusal['trip_id'] == trip.id and refusal['pay_by'] == 'card' and refusal['can_retry_card'] is True
    api = APIClient()
    api.force_authenticate(user=world['rider'])
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid(3)):
        paid = api.post('/api/v1/payments/unpaid/pay/', {'trip_id': trip.id}, format='json')
    assert paid.json()['data']['result'] == 'paid'
    assert unpaid.refusal_for(world['rider']) is None


@FAKE
def test_us_never_charged_twice(world):  # noqa: F811
    trip = _no_hold_trip(world)
    later = timezone.now() + timedelta(hours=2)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        assert capture_for_trip(trip.id) == 'charged'
        assert capture_for_trip(trip.id) == 'nothing to do'   # the capture task again
        assert unpaid.charge_due_cards(now=later) == {}       # the beat
        assert unpaid.retry_card(trip, now=later) == 'paid'   # the hourly sweep
        assert unpaid.retry_card(trip, by_rider=True) == 'paid'  # the rider pressing Pay now
    assert charge.call_count == 1
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1
