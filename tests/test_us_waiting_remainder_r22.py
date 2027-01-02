"""Round 22 (owner): US waiting above the card hold.

The hold is the quoted fare; the waiting charge is added at the end. After the hold is captured,
the rest is charged to the saved card as a second charge and shown on the receipt. If that charge
is declined, the trip goes through the normal unpaid flow for the remainder only."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.utils import timezone

from integrations.payments.fake_card import FakeCardGateway
from servers.payments import unpaid
from servers.payments.card_hold import capture_for_trip
from servers.payments.models import CardHold, Payment, TransactionHistory
from servers.ride.models import Trip
from servers.ride.receipts import card_charges
from test_unpaid_blocks_booking_1217 import _us_trip
from tests.test_usa_payments_1114 import FAKE, world  # noqa: F401

pytestmark = pytest.mark.django_db

DECLINED = {'error': 'card_error card_declined', 'decline_code': 'insufficient_funds'}


def _with_waiting(trip, waiting_minor=160):
    """The hold is $18.40 (the quote); the trip ended at $18.40 plus waiting."""
    fare = Decimal('18.40') + Decimal(waiting_minor) / 100
    Trip.objects.filter(pk=trip.pk).update(final_fare_minor=int(fare * 100), waiting_minor=waiting_minor, waiting_minutes=4)
    trip.refresh_from_db()
    return trip


def _completed(trip):
    return list(Payment.objects.filter(trip_id=trip, status='completed').order_by('id')
                .values_list('amount_minor', flat=True))


@FAKE
def test_the_waiting_above_the_hold_is_a_second_charge_on_the_receipt(world):  # noqa: F811
    trip = _with_waiting(_us_trip(world))
    charged = []
    real = FakeCardGateway.charge_saved

    def spy(self, *a, **kw):
        charged.append(a[2] if len(a) > 2 else kw.get('amount_minor'))
        return real(self, *a, **kw)

    with mock.patch.object(FakeCardGateway, 'charge_saved', spy):
        assert capture_for_trip(trip.id) == 'charged'
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    assert charged == [160]  # only the remainder went to the saved card
    assert _completed(trip) == [1840, 160]
    assert CardHold.objects.get(trip=trip).captured_minor == 1840
    assert unpaid.amount_due_minor(trip) == 0
    assert card_charges(trip) == [{'label': 'Charged at trip end', 'amount': '18.40'},
                                  {'label': 'Second charge: waiting', 'amount': '1.60'}]
    amounts = list(TransactionHistory.objects.filter(trip_id=trip).values_list('amount_minor', flat=True))
    assert amounts.count(160) == 1 and amounts.count(1840) == 1  # one history row per card charge


@FAKE
def test_running_the_capture_again_charges_nothing_more(world):  # noqa: F811
    trip = _with_waiting(_us_trip(world))
    assert capture_for_trip(trip.id) == 'charged'
    rows = TransactionHistory.objects.filter(trip_id=trip).count()
    with mock.patch.object(FakeCardGateway, 'charge_saved') as charge, \
            mock.patch.object(FakeCardGateway, 'capture_hold') as capture:
        assert capture_for_trip(trip.id) == 'nothing to do'
    charge.assert_not_called()
    capture.assert_not_called()
    assert _completed(trip) == [1840, 160]
    assert TransactionHistory.objects.filter(trip_id=trip).count() == rows


@FAKE
def test_a_declined_remainder_goes_to_the_unpaid_flow_for_the_remainder_only(world):  # noqa: F811
    trip = _with_waiting(_us_trip(world))
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=DECLINED):
        assert capture_for_trip(trip.id) == 'failed'
    trip.refresh_from_db()
    assert trip.payment_status == 'failed'
    assert _completed(trip) == [1840]
    assert unpaid.amount_due_minor(trip) == 160
    assert unpaid.summary(trip)['amount'] == '1.60'
    refusal = unpaid.refusal_for(world['rider'])
    assert refusal['trip_id'] == trip.id and refusal['total_amount'] == '1.60'
    # A second run of the capture does not capture the hold again or double the remainder.
    with mock.patch.object(FakeCardGateway, 'capture_hold') as capture, \
            mock.patch.object(FakeCardGateway, 'charge_saved', return_value=DECLINED):
        capture_for_trip(trip.id)
    capture.assert_not_called()
    # The 5-minute beat retries the remainder once it is due, and it goes through.
    later = timezone.now() + timedelta(minutes=unpaid.RETRY_AFTER_MINUTES + 1)
    seen = []
    with mock.patch.object(FakeCardGateway, 'charge_saved',
                           side_effect=lambda *a, **kw: seen.append(a[2]) or {'id': 'pi_r', 'status': 'succeeded'}):
        unpaid.charge_due_cards(now=later)
    trip.refresh_from_db()
    assert seen == [160]
    assert trip.payment_status == 'completed'
    assert _completed(trip) == [1840, 160]
    assert unpaid.refusal_for(world['rider']) is None


@FAKE
def test_the_rider_pays_the_remainder_from_pay_now(world):  # noqa: F811
    trip = _with_waiting(_us_trip(world))
    with mock.patch.object(FakeCardGateway, 'charge_saved', return_value=DECLINED):
        capture_for_trip(trip.id)
    seen = []
    with mock.patch.object(FakeCardGateway, 'charge_saved',
                           side_effect=lambda *a, **kw: seen.append(a[2]) or {'id': 'pi_p', 'status': 'succeeded'}):
        assert unpaid.retry_card(trip, by_rider=True) == 'paid'
    assert seen == [160]
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'


@FAKE
def test_no_waiting_is_one_charge_as_before(world):  # noqa: F811
    trip = _us_trip(world)
    with mock.patch.object(FakeCardGateway, 'charge_saved') as charge:
        assert capture_for_trip(trip.id) == 'captured'
    charge.assert_not_called()
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    assert _completed(trip) == [1840]
    assert card_charges(trip) == []


@FAKE
def test_a_failed_capture_charges_the_saved_card_the_fare_with_the_waiting(world):  # noqa: F811
    trip = _with_waiting(_us_trip(world))
    seen = []
    with mock.patch.object(FakeCardGateway, 'capture_hold', return_value=DECLINED), \
            mock.patch.object(FakeCardGateway, 'get_intent',
                              return_value={'id': f'pi_{trip.id}', 'status': 'canceled'}), \
            mock.patch.object(FakeCardGateway, 'charge_saved',
                              side_effect=lambda *a, **kw: seen.append(a[2]) or {'id': 'pi_s', 'status': 'succeeded'}):
        assert capture_for_trip(trip.id) == 'charged'
    assert seen == [2000]  # the accepted fare plus the waiting, in one charge
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'


@FAKE
def test_an_automatic_charge_never_takes_more_than_the_fare_plus_waiting(world):  # noqa: F811
    trip = _with_waiting(_us_trip(world))
    # Something else raised the payable (e.g. a carried fee): the automatic cap still holds.
    with mock.patch('servers.payments.card_hold._payable_minor', return_value=2500):
        assert unpaid.auto_charge_cap_minor(trip) == 2000


# --- Opus review of #472 ----------------------------------------------------------------------------

@FAKE
def test_a_hold_stripe_captured_but_never_recorded_is_recorded_not_charged_again(world):  # noqa: F811
    """The capture reply was lost (trip marked failed); refresh() then saw Stripe's capture. The
    saved-card retry records the capture and charges only the waiting, never the fare twice."""
    trip = _with_waiting(_us_trip(world, status='failed'))
    CardHold.objects.filter(trip=trip).update(status=CardHold.CAPTURED)  # what refresh() writes
    seen = []
    with mock.patch.object(FakeCardGateway, 'get_intent',
                           return_value={'id': f'pi_{trip.id}', 'status': 'succeeded', 'amount_received': 1840}), \
            mock.patch.object(FakeCardGateway, 'charge_saved',
                              side_effect=lambda *a, **kw: seen.append(a[2]) or {'id': 'pi_w', 'status': 'succeeded'}):
        assert unpaid.retry_card(trip) == 'paid'
    assert seen == [160]
    assert _completed(trip) == [1840, 160]


@FAKE
def test_a_refund_above_the_fare_charge_is_split_across_both_charges(world):  # noqa: F811
    from servers.ride import gateway_refunds
    from servers.ride.models import TripMoneyAction

    trip = _with_waiting(_us_trip(world))
    capture_for_trip(trip.id)
    Payment.objects.filter(trip_id=trip).update(payment_gateway='stripe')
    gw = mock.Mock()
    gw.create_refund.side_effect = lambda ref, **kw: {'stripe_refund_id': f're_{kw["amount_minor"]}', 'status': 'succeeded'}
    row = TripMoneyAction.objects.create(trip=trip, kind=TripMoneyAction.REFUND, amount_minor=1900, currency='USD',
                                         method=TripMoneyAction.GATEWAY, status=TripMoneyAction.PENDING_GATEWAY,
                                         reason='Support')
    with mock.patch('servers.payments.payment_gateways.factory.get_payment_gateway', return_value=gw), \
            mock.patch.object(gateway_refunds, '_reissue_on_commit'):
        assert gateway_refunds.send(row.id) == 'sent'
    amounts = [c.kwargs['amount_minor'] for c in gw.create_refund.call_args_list]
    assert amounts == [1840, 60]
    keys = [c.kwargs['refund_reference'] for c in gw.create_refund.call_args_list]
    assert keys == [f'trip_refund_{row.id}', f'trip_refund_{row.id}_2']
    # A later refund starts where the first stopped: on the second charge.
    gw.create_refund.reset_mock()
    later = TripMoneyAction.objects.create(trip=trip, kind=TripMoneyAction.REFUND, amount_minor=100, currency='USD',
                                           method=TripMoneyAction.GATEWAY, status=TripMoneyAction.PENDING_GATEWAY,
                                           reason='Support')
    with mock.patch('servers.payments.payment_gateways.factory.get_payment_gateway', return_value=gw), \
            mock.patch.object(gateway_refunds, '_reissue_on_commit'):
        assert gateway_refunds.send(later.id) == 'sent'
    assert [c.kwargs['amount_minor'] for c in gw.create_refund.call_args_list] == [100]


@FAKE
def test_a_cancellation_fee_carried_to_a_card_trip_is_charged_as_the_second_charge(world):  # noqa: F811
    """Round 22 phone find (TV-270101-MU3A): a $4.75 fee from an earlier cancel rode on the next card trip;
    the card paid only the hold and the trip was marked paid. The fee is now the second charge."""
    from servers.ride.models import CancellationPenalty
    from test_unpaid_blocks_booking_1217 import _trip

    earlier = _trip(world)
    trip = _us_trip(world)
    Trip.objects.filter(pk=trip.pk).update(final_fare_minor=1840)
    CancellationPenalty.objects.create(trip=earlier, party=CancellationPenalty.RIDER, rider=world['rider'],
                                       driver=earlier.driver_id, currency='USD', amount_minor=475,
                                       percent=Decimal('100'), cap_minor=475, fare_minor=1840,
                                       status=CancellationPenalty.DUE, collected_on_trip=trip)
    trip.refresh_from_db()
    assert unpaid.amount_due_minor(trip) == 1840 + 475
    assert capture_for_trip(trip.id) == 'charged'
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    assert _completed(trip) == [1840, 475]
    assert unpaid.amount_due_minor(trip) == 0
    assert card_charges(trip)[1] == {'label': 'Second charge: cancellation fee', 'amount': '4.75'}
    from servers.ride.receipts import receipt_invoice
    inv = receipt_invoice(trip, total=Decimal('18.40'), gst_amount=Decimal('0'), currency='USD')
    assert inv.get('market') == 'US'
    assert [x['amount'] for x in inv['extras'] if x['code'] == 'cancellation_fee'] == ['4.75']
    assert Decimal(inv['total_charged']) == Decimal('23.15')  # the charges listed under it add up to it


@FAKE
def test_the_trip_end_pending_row_is_recorded_at_the_captured_amount(world):  # noqa: F811
    """Round 22 re-run (TV-270101-TN4N): trip end writes a pending row for the FINAL fare under the
    hold's intent id (ride/utils.py). The capture reused that row and kept its amount, so $29.04
    captured was recorded as $30.24 and the waiting was never charged."""
    trip = _with_waiting(_us_trip(world))
    hold = CardHold.objects.get(trip=trip)
    Payment.objects.create(trip_id=trip, user_id=trip.user_id, amount_minor=2000, method='online',
                           status='pending', payment_gateway='fake', gateway_order_id=hold.intent_id)
    assert capture_for_trip(trip.id) == 'charged'
    trip.refresh_from_db()
    assert trip.payment_status == 'completed'
    assert _completed(trip) == [1840, 160]
    assert unpaid.amount_due_minor(trip) == 0
    assert card_charges(trip) == [{'label': 'Charged at trip end', 'amount': '18.40'},
                                  {'label': 'Second charge: waiting', 'amount': '1.60'}]


@FAKE
def test_the_carried_fee_is_named_by_trip_reference_and_sent_to_the_rider_app(world):  # noqa: F811
    """Round 22 re-run: the receipt said "Cancellation fee (trip 1592)" (the row id) and the app said
    "the reason is not available yet" for the $4.75 difference."""
    from servers.ride.cancellation_penalty import due_lines
    from servers.ride.models import CancellationPenalty
    from servers.ride.serializers import TripDetailSerializer
    from test_unpaid_blocks_booking_1217 import _trip

    earlier = _trip(world)
    Trip.objects.filter(pk=earlier.pk).update(public_ref='TV-270101-X776')
    trip = _us_trip(world)
    CancellationPenalty.objects.create(trip=earlier, party=CancellationPenalty.RIDER, rider=world['rider'],
                                       driver=earlier.driver_id, currency='USD', amount_minor=475,
                                       percent=Decimal('100'), cap_minor=475, fare_minor=1840,
                                       status=CancellationPenalty.DUE, collected_on_trip=trip)
    assert [label for label, _ in due_lines(trip)] == ['Cancellation fee (trip TV-270101-X776)']
    assert TripDetailSerializer(trip).data['carried_cancellation_fee'] == '4.75'
    assert TripDetailSerializer(earlier).data['carried_cancellation_fee'] is None
