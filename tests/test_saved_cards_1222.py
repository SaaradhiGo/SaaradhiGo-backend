"""22 Dec (owner), US payment flow: nothing is paid before a driver accepts. The card is saved once
with a SetupIntent (no charge); the accepted fare is charged to the saved card at trip end; a decline
gets one automatic retry, then the unpaid flow. Riders add, set default and remove cards."""
from unittest import mock

import pytest
from django.utils import timezone

from integrations.payments.fake_card import FakeCardGateway
from servers.auth_user.models import customUser as User
from servers.payments.card_hold import capture_for_trip, capture_overdue_holds
from servers.payments.models import CardHold, Payment, SavedCard
from servers.ride.models import Trip
from tests.test_usa_payments_1114 import FAKE, _client, _trip, world  # noqa: F401

pytestmark = pytest.mark.django_db

DECLINED = {'error': 'card_error card_declined', 'decline_code': 'insufficient_funds'}


def _paid(n=1):
    return {'id': f'pi_charge_{n}', 'status': 'succeeded', 'latest_charge': f'ch_{n}'}


def _save_card(rider):
    api = _client(rider)
    setup = api.post('/api/v1/payments/card/setup/', {}, format='json')
    assert setup.status_code == 201, setup.content
    body = setup.json()['data'] if 'data' in setup.json() else setup.json()
    res = api.post('/api/v1/payments/card/setup/confirm/', {'setup_intent_id': body['setup_intent_id']},
                   format='json')
    assert res.status_code == 200, res.content
    return body, (res.json().get('data') or res.json())


def _cards(rider):
    res = _client(rider).get('/api/v1/payments/card/methods/')
    assert res.status_code == 200
    return (res.json().get('data') or res.json())['cards']


def _card(rider, pm, *, default=False):
    return SavedCard.objects.create(user=rider, provider='fake_card', customer_id='cus_1', payment_method_id=pm,
                                    brand='visa', last4=pm[-4:], is_default=default)


@FAKE
def test_saving_a_card_charges_nothing_and_makes_it_the_default(world):  # noqa: F811
    with mock.patch.object(FakeCardGateway, 'create_hold') as hold, \
            mock.patch.object(FakeCardGateway, 'charge_saved') as charge:
        setup, card = _save_card(world['rider'])
    hold.assert_not_called()
    charge.assert_not_called()
    assert setup['test_mode'] is True and setup['setup_intent_id'].startswith('seti_fake_')
    assert card['brand'] == 'visa' and card['last4'] == '4242' and card['is_default'] is True
    assert CardHold.objects.filter(user=world['rider']).count() == 0
    assert _cards(world['rider']) == [card]
    _save_card(world['rider'])  # saving the same card again keeps one row
    assert SavedCard.objects.filter(user=world['rider']).count() == 1


@FAKE
def test_another_riders_setup_is_refused(world):  # noqa: F811
    setup, _ = _save_card(world['rider'])
    other = User.objects.create_user(phone_number='+12085550499', role='rider')
    res = _client(other).post('/api/v1/payments/card/setup/confirm/',
                              {'setup_intent_id': setup['setup_intent_id']}, format='json')
    assert res.status_code == 404
    assert not SavedCard.objects.filter(user=other).exists()


@FAKE
def test_an_india_rider_cannot_start_a_card_setup(world):  # noqa: F811
    rider = User.objects.create_user(phone_number='+919000000401', role='rider')
    res = _client(rider).post('/api/v1/payments/card/setup/', {}, format='json')
    assert res.status_code == 409 and res.json()['error']['code'] == 'CARD_UNAVAILABLE'


@FAKE
def test_set_default_and_remove_promote_the_other_card(world):  # noqa: F811
    first = _card(world['rider'], 'pm_1111', default=True)
    second = _card(world['rider'], 'pm_2222')
    api = _client(world['rider'])
    assert api.post(f'/api/v1/payments/card/methods/{second.id}/default/').status_code == 200
    assert [c['last4'] for c in _cards(world['rider']) if c['is_default']] == ['2222']
    with mock.patch.object(FakeCardGateway, 'detach_payment_method', return_value=True) as detach:
        assert api.delete(f'/api/v1/payments/card/methods/{second.id}/').status_code == 200
    detach.assert_called_once_with('pm_2222')
    first.refresh_from_db()
    assert first.is_default is True
    assert [c['id'] for c in _cards(world['rider'])] == [first.id]
    other = User.objects.create_user(phone_number='+12085550498', role='rider')
    assert _client(other).delete(f'/api/v1/payments/card/methods/{first.id}/').status_code == 404


@FAKE
def test_the_last_card_stays_while_a_card_trip_is_unpaid(world):  # noqa: F811
    card = _card(world['rider'], 'pm_1111', default=True)
    trip = _trip(world)
    Trip.objects.filter(pk=trip.pk).update(currency='USD', payment_status='failed')
    res = _client(world['rider']).delete(f'/api/v1/payments/card/methods/{card.id}/')
    assert res.status_code == 409 and res.json()['error']['code'] == 'CARD_IN_USE'
    Trip.objects.filter(pk=trip.pk).update(payment_status='completed')
    assert _client(world['rider']).delete(f'/api/v1/payments/card/methods/{card.id}/').status_code == 200


def _ended_trip(world, *, final_minor=2500, accepted_minor=1840):  # noqa: F811
    """A US card trip that just ended with no hold (booked with a saved card)."""
    trip = _trip(world)
    Trip.objects.filter(pk=trip.pk).update(currency='USD', payment_status='pending',
                                           final_fare_minor=final_minor, estimated_fare_minor=accepted_minor)
    Payment.objects.create(trip_id=trip, user_id=world['rider'], amount=25, method='online', status='pending',
                           payment_gateway='stripe')
    trip.refresh_from_db()
    return trip


@FAKE
def test_trip_end_charges_the_accepted_fare_to_the_default_card(world):  # noqa: F811
    _card(world['rider'], 'pm_1111')
    _card(world['rider'], 'pm_2222', default=True)
    trip = _ended_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge, \
            mock.patch('servers.payments.unpaid.on_payment_failed') as failed:
        assert capture_for_trip(trip.id) == 'charged'
    assert charge.call_args.args == ('cus_1', 'pm_2222', 1840)  # the accepted fare, not the 25.00 final
    failed.assert_not_called()  # paid first time: no unpaid flow, no pair flag
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    assert Payment.objects.filter(trip_id=trip, status='completed').count() == 1
    assert capture_for_trip(trip.id) == 'nothing to do'  # never charged twice


@FAKE
def test_a_declined_trip_end_charge_enters_the_unpaid_flow_with_one_retry(
        world, django_capture_on_commit_callbacks):  # noqa: F811
    from servers.payments import unpaid

    _card(world['rider'], 'pm_1111', default=True)
    trip = _ended_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=DECLINED), \
            mock.patch('servers.payments.unpaid.on_payment_failed') as failed, \
            django_capture_on_commit_callbacks(execute=True):
        assert capture_for_trip(trip.id) == 'failed'
    failed.assert_called_once()
    trip.refresh_from_db()
    assert trip.payment_status == 'failed'
    later = timezone.now() + timezone.timedelta(hours=2)
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid(2)) as retry:
        unpaid.charge_due_cards(now=later)
    assert retry.call_count == 1
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'


@FAKE
def test_the_sweep_charges_a_no_hold_trip_whose_task_was_lost(world):  # noqa: F811
    _card(world['rider'], 'pm_1111', default=True)
    trip = _ended_trip(world)
    Trip.objects.filter(pk=trip.pk).update(completed_at=timezone.now() - timezone.timedelta(hours=1))
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        out = capture_overdue_holds()
    assert out.get('charged') == 1 and charge.call_count == 1


@FAKE
def test_no_answer_at_trip_end_leaves_the_trip_pending_and_unflagged(world):  # noqa: F811
    _card(world['rider'], 'pm_1111', default=True)
    trip = _ended_trip(world)
    unknown = {'error': 'api_error', 'unknown': True}
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=unknown), \
            mock.patch.object(FakeCardGateway, 'find_charge', return_value=None, create=True), \
            mock.patch('servers.payments.unpaid.on_payment_failed') as failed:
        assert capture_for_trip(trip.id) == 'in_progress'
    failed.assert_not_called()
    trip.refresh_from_db()
    assert trip.payment_status == 'pending'
    # The card a pending charge names cannot be removed, even with another card saved.
    _card(world['rider'], 'pm_2222')
    card = SavedCard.objects.get(payment_method_id='pm_1111')
    res = _client(world['rider']).delete(f'/api/v1/payments/card/methods/{card.id}/')
    assert res.status_code == 409 and res.json()['error']['code'] == 'CARD_IN_USE'
    # The sweep sends the same charge again; paid now, the placeholder is closed as a switch.
    Trip.objects.filter(pk=trip.pk).update(completed_at=timezone.now() - timezone.timedelta(hours=1))
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as again:
        capture_overdue_holds()
    assert again.call_args.kwargs['reference'] == f'trip_charge_{trip.id}_1'
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    rows = sorted(Payment.objects.filter(trip_id=trip).values_list('status', 'switch_reason'))
    assert rows == [('completed', None), ('failed', 'system_error')]


@FAKE
def test_the_sweep_leaves_old_and_platform_funded_no_hold_trips_alone(world):  # noqa: F811
    _card(world['rider'], 'pm_1111', default=True)
    old = _ended_trip(world)
    Trip.objects.filter(pk=old.pk).update(completed_at=timezone.now() - timezone.timedelta(days=3))
    funded = _ended_trip(world)
    Trip.objects.filter(pk=funded.pk).update(completed_at=timezone.now() - timezone.timedelta(hours=1),
                                             end_rule='platform_funded')
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=_paid()) as charge:
        capture_overdue_holds()
    charge.assert_not_called()


@FAKE
def test_a_forged_fake_setup_for_another_customer_is_refused(world):  # noqa: F811
    res = _client(world['rider']).post('/api/v1/payments/card/setup/confirm/',
                                       {'setup_intent_id': f'seti_fake_cus_victim__{world["rider"].id}__x'},
                                       format='json')
    assert res.status_code == 404
