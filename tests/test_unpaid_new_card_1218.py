"""18 Dec (owner, follow-up to #418): a US rider whose saved card was refused outright is not blocked
for good. "Use another card" pays the amount owed with a new card in Stripe's sheet (a one-off
PaymentIntent, never saved for off-session use); a hard decline stops "Pay now" on the old card."""
from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from integrations.payments.fake_card import FakeCardGateway
from servers.payments import unpaid
from servers.payments.card_hold import capture_for_trip
from servers.payments.models import CardHold, Payment
from servers.ride.models import Trip
from test_unpaid_blocks_booking_1217 import _us_trip
from test_unpaid_gateway_down_autocharge_1218 import _no_hold_trip, _paid
from tests.test_usa_payments_1114 import FAKE, _trip, world  # noqa: F401

pytestmark = pytest.mark.django_db

STOLEN = {'error': 'card_error card_declined', 'decline_code': 'stolen_card'}


class _Sheet:
    """Stripe as create-order and verify see it: one PaymentIntent the rider confirms in the sheet."""

    def __init__(self, paid=True):
        self.paid, self.orders = paid, []

    def get_name(self):
        return 'stripe'

    def supported_currencies(self):
        return ('USD',)

    def create_order(self, amount_minor, trip_id=None, currency='USD', customer_id=None, **_):
        self.orders.append({'amount_minor': amount_minor, 'trip_id': trip_id, 'customer_id': customer_id})
        pi = f'pi_sheet_{len(self.orders)}'
        return {'gateway': 'stripe', 'order_id': pi, 'gateway_order_id': pi, 'id': pi,
                'client_secret': f'{pi}_secret', 'publishable_key': 'pk_test', 'currency': 'USD'}

    def verify_payment_signature(self, order_id, payment_id=None, signature=None):
        return self.paid

    def get_order_status(self, order_id):
        return {'order_status': 'PAID' if self.paid else 'REQUIRES_PAYMENT_METHOD', 'payment_id': order_id,
                'order_amount_minor': 1840, 'amount_paid_minor': 1840 if self.paid else 0}


def _api(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _hard_declined_trip(world):  # noqa: F811
    trip = _no_hold_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=STOLEN):
        assert capture_for_trip(trip.id) == 'failed'
    Trip.objects.filter(pk=trip.pk).update(completed_at=timezone.now() - timedelta(minutes=30))
    trip.refresh_from_db()
    return trip


@FAKE
def test_after_a_hard_decline_the_refusal_asks_for_another_card(world):  # noqa: F811
    trip = _hard_declined_trip(world)
    refusal = unpaid.refusal_for(world['rider'])
    assert refusal['trip_id'] == trip.id and refusal['pay_by'] == 'card'
    assert refusal['new_card_needed'] is True and refusal['can_retry_card'] is False


@FAKE
def test_after_a_hard_decline_pay_now_never_charges_the_old_card(world):  # noqa: F811
    trip = _hard_declined_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved') as charge:
        r = _api(world['rider']).post('/api/v1/payments/unpaid/pay/', {'trip_id': trip.id}, format='json')
    assert r.status_code == 402 and r.json()['error']['code'] == 'UNPAID_NEW_CARD_NEEDED'
    charge.assert_not_called()


@FAKE
def test_another_card_pays_the_amount_owed_and_clears_the_block(world):  # noqa: F811
    trip = _hard_declined_trip(world)
    sheet = _Sheet()
    api = _api(world['rider'])
    with mock.patch('servers.payments.views.get_payment_gateway', return_value=sheet):
        order = api.post('/api/v1/payments/create-order/', {'trip_id': trip.id}, format='json')
        assert order.status_code == 201, order.content
        data = order.json()['data']
        assert data['client_secret'] == 'pi_sheet_1_secret' and data['publishable_key'] == 'pk_test'
        assert sheet.orders == [{'amount_minor': 2500, 'trip_id': trip.id, 'customer_id': str(world['rider'].id)}]
        verified = api.post('/api/v1/payments/verify/', {'gateway_order_id': data['order_id']}, format='json')
    assert verified.status_code == 200, verified.content
    assert Trip.objects.get(pk=trip.pk).payment_status == 'completed'
    assert unpaid.refusal_for(world['rider']) is None
    # The failed saved-card attempt is kept as it was; the new card is a separate payment.
    assert unpaid._charges(trip).get().status == 'failed'
    assert Payment.objects.get(gateway_order_id='pi_sheet_1').status == 'completed'


@FAKE
def test_a_new_card_is_never_charged_automatically(world):  # noqa: F811
    trip = _no_hold_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value={'error': 'x', 'decline_code': 'x'}):
        assert capture_for_trip(trip.id) == 'failed'
    sheet = _Sheet(paid=False)
    with mock.patch('servers.payments.views.get_payment_gateway', return_value=sheet):
        assert _api(world['rider']).post('/api/v1/payments/create-order/', {'trip_id': trip.id},
                                         format='json').status_code == 201
    later = timezone.now() + timedelta(minutes=10)
    # The sheet is open: no automatic charge races it, and none ever uses the new card.
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        assert unpaid.charge_due_cards(now=later) == {}
    charge.assert_not_called()
    assert CardHold.objects.filter(user=world['rider']).exclude(payment_method_id='pm_1').count() == 0


@FAKE
def test_another_card_waits_while_a_saved_card_charge_is_unanswered(world):  # noqa: F811
    trip = _no_hold_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value={'error': 'x', 'unknown': True}):
        assert capture_for_trip(trip.id) == 'in_progress'
    with mock.patch('servers.payments.views.get_payment_gateway', return_value=_Sheet()) as gw:
        r = _api(world['rider']).post('/api/v1/payments/create-order/', {'trip_id': trip.id}, format='json')
    assert r.status_code == 409 and r.json()['error']['code'] == 'PAYMENT_IN_PROGRESS'
    assert not gw.return_value.orders


@FAKE
def test_a_held_trip_with_a_soft_decline_still_offers_the_saved_card(world):  # noqa: F811
    _us_trip(world, status='failed', hold_status=CardHold.FAILED)
    refusal = unpaid.refusal_for(world['rider'])
    assert refusal['new_card_needed'] is False and refusal['can_retry_card'] is True


# --- Final review of #420 ---------------------------------------------------------------------------------

@FAKE
def test_final_2_create_order_rechecks_a_saved_card_charge_under_the_trip_lock(world):  # noqa: F811
    trip = _no_hold_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value={'error': 'x', 'decline_code': 'x'}):
        assert capture_for_trip(trip.id) == 'failed'
    sheet = _Sheet()
    real = sheet.create_order

    def _claimed_meanwhile(*a, **k):  # the beat claims a saved-card charge while Stripe makes the order
        Payment.objects.create(trip_id=trip, user_id=world['rider'], amount_minor=1840, method='online',
                               status='pending', payment_gateway='fake_card',
                               gateway_metadata={'kind': unpaid.CHARGE_KIND, 'attempt': 2, 'by': 'auto'})
        return real(*a, **k)

    sheet.create_order = _claimed_meanwhile
    with mock.patch('servers.payments.views.get_payment_gateway', return_value=sheet):
        r = _api(world['rider']).post('/api/v1/payments/create-order/', {'trip_id': trip.id}, format='json')
    assert r.status_code == 409 and r.json()['error']['code'] == 'PAYMENT_IN_PROGRESS'
    assert not Payment.objects.filter(trip_id=trip, gateway_order_id='pi_sheet_1').exists()


def _pending_on_paid_trip(world, hours):  # noqa: F811
    from test_unpaid_gateway_down_autocharge_1218 import _stale_pending

    trip = _stale_pending(world, hours=hours)
    Trip.objects.filter(pk=trip.pk).update(payment_status='completed')  # paid another way meanwhile
    return trip


@FAKE
def test_final_2_sweep_refunds_a_charge_that_landed_on_a_paid_trip(world, django_capture_on_commit_callbacks):  # noqa: F811
    trip = _pending_on_paid_trip(world, hours=1)
    refunder = mock.Mock()
    refunder.create_refund.return_value = {'refund_id': 'rf_1'}
    with mock.patch.object(FakeCardGateway, 'find_charge', return_value={}), \
            mock.patch.object(FakeCardGateway, 'list_charge', return_value=_paid()), \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge, \
            mock.patch('servers.payments.late_paid._gateway', return_value=refunder), \
            mock.patch('servers.command_centre.services.raise_alert') as alert, \
            django_capture_on_commit_callbacks(execute=True):
        unpaid.charge_due_cards()
    charge.assert_not_called()
    refunder.create_refund.assert_called_once()
    assert refunder.create_refund.call_args.kwargs['amount_minor'] == 1840
    assert 'finance.card_charged_after_paid' in [c.args[0] for c in alert.call_args_list]
    assert unpaid._charges(trip).get().status == 'refunded'


@FAKE
@pytest.mark.parametrize('hours, alerted', [(1, False), (24, True)])
def test_final_2_sweep_leaves_an_unanswered_charge_on_a_paid_trip(world, hours, alerted):  # noqa: F811
    trip = _pending_on_paid_trip(world, hours=hours)
    with mock.patch.object(FakeCardGateway, 'find_charge', return_value=None), \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge, \
            mock.patch('servers.command_centre.services.raise_alert') as alert:
        unpaid.charge_due_cards()
    charge.assert_not_called()
    assert unpaid._charges(trip).get().status == 'pending'
    kinds = [c.args[0] for c in alert.call_args_list]
    assert ('finance.card_charge_unconfirmed' in kinds) is alerted
