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
from servers.payments.card_hold import capture_for_trip, capture_overdue_holds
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
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=NO_ANSWER) as charge, \
            mock.patch.object(FakeCardGateway, 'get_intent', return_value={'id': 'x', 'status': 'canceled'}):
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


# --- Review of #418 -----------------------------------------------------------------------------------

AUTHORISED = {'id': 'pi_x', 'status': 'requires_capture', 'payment_method': 'pm_1'}
CANCELED = {'id': 'pi_x', 'status': 'canceled', 'payment_method': 'pm_1'}


@FAKE
def test_review_1_a_hard_decline_stops_every_automatic_charge(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=0)
    later = timezone.now() + timedelta(hours=2)
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value={'error': 'x', 'decline_code': 'stolen_card'}), \
            mock.patch.object(FakeCardGateway, 'get_intent', return_value=CANCELED), \
            mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        assert capture_for_trip(trip.id) == 'failed'
        assert unpaid.charge_due_cards(now=later) == {}          # the 5-minute beat
        assert unpaid.sweep(now=later)['paid'] == 0              # the hourly sweep
    charge.assert_not_called()
    assert Trip.objects.get(pk=trip.pk).payment_status == 'failed'


@pytest.mark.parametrize('code, body', [
    (500, {'error': {'type': 'api_error', 'message': 'x'}}),
    (429, {'error': {'type': 'rate_limit_error', 'message': 'x'}}),
    (400, {'error': {'type': 'idempotency_error', 'message': 'x'}}),
])
def test_review_2_an_unclear_stripe_answer_is_never_read_as_a_refusal(code, body):
    from integrations.payments.stripe import StripeGateway

    with mock.patch('integrations.payments.stripe.stripe.request', return_value=(code, body)), \
            mock.patch.object(StripeGateway, '__bool__', return_value=True):
        charged = StripeGateway().charge_saved('cus_1', 'pm_1', 1840, reference='r')
        captured = StripeGateway().capture_hold('pi_1', 1840, reference='r')
    assert charged.get('unknown') and captured.get('unknown')
    with mock.patch('integrations.payments.stripe.stripe.request',
                    return_value=(402, {'error': {'type': 'card_error', 'decline_code': 'insufficient_funds'}})), \
            mock.patch.object(StripeGateway, '__bool__', return_value=True):
        assert StripeGateway().charge_saved('cus_1', 'pm_1', 1840, reference='r') == {
            'error': 'card_error', 'decline_code': 'insufficient_funds'}


@FAKE
def test_review_2_an_unclear_charge_is_resent_with_the_same_key_and_card(world):  # noqa: F811
    trip = _no_hold_trip(world)
    unknown = {'error': 'api_error', 'unknown': True}
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=unknown) as first:
        assert capture_for_trip(trip.id) == 'in_progress'
    # A newer card is saved meanwhile: the resend still names the first card, key and amount.
    CardHold.objects.create(user=world['rider'], provider='fake_card', intent_id='pi_newer', customer_id='cus_2',
                            payment_method_id='pm_2', amount_minor=900, currency='USD', status=CardHold.CAPTURED)
    # 22 Dec (review of #436): no answer is not a decline, so the trip stays pending and the overdue
    # sweep (not the failed-trip beat) sends the same charge again.
    assert Trip.objects.get(pk=trip.pk).payment_status == 'pending'
    Trip.objects.filter(pk=trip.pk).update(completed_at=timezone.now() - timedelta(minutes=30))
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as resend:
        assert capture_overdue_holds() == {'charged': 1}
    assert first.call_args == resend.call_args
    assert resend.call_args.args == ('cus_1', 'pm_1', 1840)
    assert resend.call_args.kwargs['reference'] == f'trip_charge_{trip.id}_1'


@FAKE
def test_review_3_a_charge_without_an_answer_lets_the_rider_book(world, queued):  # noqa: F811
    trip = _no_hold_trip(world)
    Trip.objects.filter(pk=trip.pk).update(completed_at=timezone.now() - timedelta(minutes=30))
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=NO_ANSWER):
        assert unpaid.refusal_for(world['rider']) is None
    assert Trip.objects.get(pk=trip.pk).payment_status == 'pending'  # not known unpaid (review of #436)
    assert unpaid._charges(trip).get().status == 'pending'


@FAKE
def test_review_4_a_hold_still_authorised_is_captured_not_charged_again(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=0)
    captured = {'id': f'pi_{trip.id}', 'status': 'succeeded', 'latest_charge': 'ch_1', 'payment_method': 'pm_1'}
    with mock.patch.object(FakeCardGateway, 'capture_hold', side_effect=[{'error': 'x', 'decline_code': ''}, captured]), \
            mock.patch.object(FakeCardGateway, 'get_intent', return_value=AUTHORISED), \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge:
        assert capture_for_trip(trip.id) == 'charged'
    charge.assert_not_called()
    assert Trip.objects.get(pk=trip.pk).payment_status == 'completed'
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1


@FAKE
def test_review_4_a_hold_stripe_cannot_read_is_not_charged_yet(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=0)
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value={'error': 'x', 'decline_code': ''}), \
            mock.patch.object(FakeCardGateway, 'get_intent', side_effect=[AUTHORISED, None]), \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge:
        assert capture_for_trip(trip.id) == 'in_progress'
    charge.assert_not_called()


@FAKE
def test_review_4_an_authorised_hold_is_released_before_the_card_is_charged(world):  # noqa: F811
    trip = _us_trip(world, minutes_ago=0)
    calls = mock.Mock()
    calls.capture_hold.return_value = {'error': 'x', 'decline_code': ''}
    calls.get_intent.return_value = AUTHORISED
    calls.release_hold.return_value = True
    calls.charge_saved.return_value = _paid()
    with mock.patch.multiple(FakeCardGateway, capture_hold=calls.capture_hold, get_intent=calls.get_intent,
                             release_hold=calls.release_hold, charge_saved=calls.charge_saved):
        assert capture_for_trip(trip.id) == 'charged'
    names = [c[0] for c in calls.mock_calls]
    assert names.index('release_hold') < names.index('charge_saved')
    assert CardHold.objects.get(trip=trip).status == CardHold.RELEASED


@FAKE
def test_review_5_a_wallet_trip_is_never_charged_to_a_card(world):  # noqa: F811
    trip = _no_hold_trip(world)
    Trip.objects.filter(pk=trip.pk).update(payment_method='wallet', payment_status='failed')
    later = timezone.now() + timedelta(hours=1)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        assert unpaid.charge_due_cards(now=later) == {}
        unpaid.sweep(now=later)
    charge.assert_not_called()


@FAKE
def test_review_6_stripe_is_called_outside_the_trip_lock(world):  # noqa: F811
    from django.db import connection

    trip = _no_hold_trip(world)
    outside = list(connection.savepoint_ids)  # the test's own transaction
    inside = []
    with mock.patch.object(FakeCardGateway, 'charge_saved',
                           side_effect=lambda *a, **k: inside.append(list(connection.savepoint_ids)) or _paid()):
        assert unpaid.retry_card(trip) == 'paid'
    assert inside == [outside]  # no atomic block (and so no row lock) open around the Stripe call


@FAKE
def test_review_7_a_known_unpaid_card_trip_blocks_the_socket_without_stripe(world):  # noqa: F811
    trip = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    with _stripe_down() as stripe:
        refusal = _booking_refusal(world['rider'])
    assert refusal['trip_id'] == trip.id and refusal['pay_by'] == 'card'
    assert not any(call.called for call in stripe.values())


# --- Re-review of #418 ----------------------------------------------------------------------------------

UNKNOWN = {'error': 'api_error', 'unknown': True}


def _stale_pending(world, *, hours=24):  # noqa: F811
    """A no-hold trip whose first charge got no clear answer `hours` ago."""
    trip = _no_hold_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=UNKNOWN):
        assert capture_for_trip(trip.id) == 'in_progress'
    Payment.objects.filter(pk=unpaid._charges(trip).get().pk).update(
        created_at=timezone.now() - timedelta(hours=hours))
    return trip


@FAKE
def test_rereview_1_a_stale_charge_found_paid_at_stripe_is_recorded_not_resent(world):  # noqa: F811
    trip = _stale_pending(world)
    with mock.patch.object(FakeCardGateway, 'find_charge', create=True, return_value=_paid()) as find, \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge:
        assert unpaid.retry_card(trip) == 'paid'
    find.assert_called_once_with(f'trip_charge_{trip.id}_1')
    charge.assert_not_called()
    assert Trip.objects.get(pk=trip.pk).payment_status == 'completed'


@FAKE
def test_rereview_1_a_stale_charge_stripe_never_made_allows_the_one_retry(world):  # noqa: F811
    trip = _stale_pending(world)
    with mock.patch.object(FakeCardGateway, 'find_charge', create=True, return_value={}), \
            mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        assert unpaid.retry_card(trip) == 'declined'          # the lost attempt is closed
        assert unpaid.retry_card(trip) == 'paid'              # the one retry, under a new key
    assert [c.kwargs['reference'] for c in charge.call_args_list] == [f'trip_charge_{trip.id}_2']
    assert unpaid._charges(trip).filter(status='failed').count() == 1


@FAKE
def test_rereview_1_a_stale_charge_stripe_cannot_look_up_alerts_finance_and_waits(world):  # noqa: F811
    trip = _stale_pending(world)
    with mock.patch.object(FakeCardGateway, 'find_charge', create=True, return_value=None), \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge, \
            mock.patch('servers.command_centre.services.raise_alert') as alert:
        assert unpaid.retry_card(trip) == 'in_progress'
    charge.assert_not_called()
    assert alert.call_args.args[0] == 'finance.card_charge_unconfirmed'
    assert alert.call_args.kwargs['severity'] == 'critical' and alert.call_args.kwargs['source_id'] == trip.id
    assert unpaid._charges(trip).get().status == 'pending'


@pytest.mark.parametrize('answer, found', [
    ((200, {'data': [{'id': 'pi_1', 'status': 'succeeded'}]}), {'id': 'pi_1', 'status': 'succeeded'}),
    ((200, {'data': []}), {}),
    ((500, {'error': {'type': 'api_error'}}), None),
])
def test_rereview_1_stripe_looks_a_charge_up_by_its_reference(answer, found):
    from integrations.payments.stripe import StripeGateway

    with mock.patch('integrations.payments.stripe.stripe.request', return_value=answer) as rq, \
            mock.patch.object(StripeGateway, '__bool__', return_value=True):
        assert StripeGateway().find_charge('trip_charge_7_1') == found
    assert rq.call_args.args[:2] == ('GET', '/payment_intents/search')
    assert rq.call_args.kwargs['params'] == {'query': "metadata['charge_ref']:'trip_charge_7_1'"}


@FAKE
def test_rereview_2_a_charge_on_a_trip_already_paid_raises_a_critical_alert(world):  # noqa: F811
    trip = _no_hold_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=UNKNOWN):
        assert capture_for_trip(trip.id) == 'in_progress'
    Trip.objects.filter(pk=trip.pk).update(payment_status='completed')  # paid another way meanwhile
    row = unpaid._charges(trip).get()
    with mock.patch('servers.command_centre.services.raise_alert') as alert:
        assert unpaid._record_answer(trip, row.pk, _paid()) == 'paid'
    assert alert.call_args.args[0] == 'finance.card_charged_after_paid'
    assert alert.call_args.kwargs['severity'] == 'critical'
    assert alert.call_args.kwargs['payload']['amount_minor'] == 1840
    assert alert.call_args.kwargs['payload']['trip_id'] == trip.id


@FAKE
def test_rereview_3_an_india_trip_is_never_charged_to_a_card(world):  # noqa: F811
    trip = _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    Trip.objects.filter(pk=trip.pk).update(currency='INR')
    trip.refresh_from_db()
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        assert unpaid.retry_card(trip) == 'no_card'
        assert unpaid.retry_card(trip, by_rider=True) == 'no_card'
    charge.assert_not_called()


# --- Final review of #418: an empty search is not proof --------------------------------------------------

@FAKE
def test_final_1_search_empty_but_list_has_it_paid_is_recorded_not_resent(world):  # noqa: F811
    trip = _stale_pending(world)
    row = unpaid._charges(trip).get()
    with mock.patch.object(FakeCardGateway, 'find_charge', return_value={}), \
            mock.patch.object(FakeCardGateway, 'list_charge', create=True, return_value=_paid()) as lst, \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge:
        assert unpaid.retry_card(trip) == 'paid'
    charge.assert_not_called()
    customer, since, ref = lst.call_args.args
    assert customer == row.gateway_metadata['customer_id'] and ref == f'trip_charge_{trip.id}_1'
    assert since == int((row.created_at - timedelta(minutes=5)).timestamp())
    assert Trip.objects.get(pk=trip.pk).payment_status == 'completed'


@FAKE
@pytest.mark.parametrize('listed', [None, {'id': 'pi_9', 'status': 'processing'}])
def test_final_1_search_empty_and_list_unsure_leaves_the_row_pending(world, listed):  # noqa: F811
    trip = _stale_pending(world)
    with mock.patch.object(FakeCardGateway, 'find_charge', return_value={}), \
            mock.patch.object(FakeCardGateway, 'list_charge', create=True, return_value=listed), \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge, \
            mock.patch('servers.command_centre.services.raise_alert') as alert:
        assert unpaid.retry_card(trip) == 'in_progress'
    charge.assert_not_called()
    assert unpaid._charges(trip).get().status == 'pending'
    assert (alert.call_args.args[0] if alert.called else None) == (
        'finance.card_charge_unconfirmed' if listed is None else None)


def test_final_1_stripe_lists_a_customers_charges_page_by_page():
    from integrations.payments.stripe import StripeGateway

    pages = [(200, {'data': [{'id': 'pi_1', 'metadata': {'charge_ref': 'other'}}], 'has_more': True}),
             (200, {'data': [{'id': 'pi_2', 'status': 'succeeded', 'metadata': {'charge_ref': 'trip_charge_7_1'}}],
                    'has_more': False})]
    with mock.patch('integrations.payments.stripe.stripe.request', side_effect=pages) as rq, \
            mock.patch.object(StripeGateway, '__bool__', return_value=True):
        assert StripeGateway().list_charge('cus_1', 1700000000, 'trip_charge_7_1')['id'] == 'pi_2'
    first, second = rq.call_args_list
    assert first.args[:2] == ('GET', '/payment_intents')
    assert first.kwargs['params'] == {'customer': 'cus_1', 'created[gte]': 1700000000, 'limit': 100}
    assert second.kwargs['params']['starting_after'] == 'pi_1'


@pytest.mark.parametrize('answers, found', [
    ([(200, {'data': [], 'has_more': False})], {}),
    ([(200, {'data': [{'id': 'pi_1', 'metadata': {}}], 'has_more': True}), (500, {})], None),
])
def test_final_1_stripe_list_says_none_or_cannot_say(answers, found):
    from integrations.payments.stripe import StripeGateway

    with mock.patch('integrations.payments.stripe.stripe.request', side_effect=answers), \
            mock.patch.object(StripeGateway, '__bool__', return_value=True):
        assert StripeGateway().list_charge('cus_1', 1700000000, 'trip_charge_7_1') == found
