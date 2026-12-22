"""Round 5 device feedback (22 Dec): REST cash fallback, chat client_id echo, chat unread count.

- "Cash collected" did nothing after rating: the trip socket can be closed after completion, so the
  driver app now falls back to POST /ride/trip/<id>/confirm-cash/. Same money rule as the socket
  (servers/ride/cash_confirm.py), assigned driver only, idempotent (no double GMV / settlement).
- Chat messages showed twice for the sender: the broadcast now echoes the sender's client_id.
- The chat button's badge reads /ride/trip/<id>/chat/unread/, which marks nothing read.
"""
import json

import pytest
from asgiref.sync import async_to_sync

from promotions_support import client_for, geo, hyd_driver, make_rider, world  # noqa: F401
from finance_world import make_trip
from servers.payments.models import Payment, TripSettlement
from servers.rider.models import Wallet

pytestmark = [pytest.mark.django_db]


@pytest.fixture
def people(world):  # noqa: F811
    return make_rider('C', '91'), hyd_driver(world, 'C')


def cash_trip(world, rider, driver, completed=True):  # noqa: F811
    from servers.consumers import TripStatusConsumer

    trip = make_trip(world.hyd, rider, driver, fare='200.00', method='cash', completed=completed)
    trip.payment_status = 'pending'
    trip.save(update_fields=['payment_status'])
    if completed:
        TripStatusConsumer()._create_payment_on_complete(trip)
    trip.refresh_from_db()
    return trip


def url(trip):
    return f'/api/v1/ride/trip/{trip.id}/confirm-cash/'


class TestConfirmCashRest:
    def test_the_assigned_driver_confirms_once_and_a_retry_changes_nothing(self, world, people):  # noqa: F811
        rider, driver = people
        trip = cash_trip(world, rider, driver)
        wallet = Wallet.objects.get(user_id=driver.user_id, scope=Wallet.SCOPE_DRIVER)
        before = (wallet.balance_minor, TripSettlement.objects.filter(trip=trip).count())

        r = client_for(driver.user_id).post(url(trip), format='json')
        assert r.status_code == 200, r.content
        trip.refresh_from_db()
        assert trip.payment_status == 'completed'
        assert Payment.objects.get(trip_id=trip, method='cash').status == 'completed'

        again = client_for(driver.user_id).post(url(trip), format='json')
        assert again.status_code == 200
        wallet.refresh_from_db()
        # Settlement happened at completion; confirming (twice) moves no money a second time.
        assert (wallet.balance_minor, TripSettlement.objects.filter(trip=trip).count()) == before

    def test_the_rider_and_strangers_get_not_found(self, world, people):  # noqa: F811
        rider, driver = people
        trip = cash_trip(world, rider, driver)
        other = hyd_driver(world, 'X')
        assert client_for(rider).post(url(trip), format='json').status_code == 404
        assert client_for(other.user_id).post(url(trip), format='json').status_code == 404
        trip.refresh_from_db()
        assert trip.payment_status == 'pending'

    def test_an_unfinished_trip_is_refused_with_a_plain_message(self, world, people):  # noqa: F811
        rider, driver = people
        trip = cash_trip(world, rider, driver, completed=False)
        r = client_for(driver.user_id).post(url(trip), format='json')
        assert r.status_code == 409
        body = r.json()
        assert body['error']['code'] == 'CASH_NOT_CONFIRMED'
        assert 'completed trip' in body['error']['message']

    def test_the_socket_path_uses_the_same_rule(self, world, people):  # noqa: F811
        from servers.consumers import TripStatusConsumer

        rider, driver = people
        trip = cash_trip(world, rider, driver)
        consumer = TripStatusConsumer()
        consumer.trip_id = trip.id
        assert consumer._confirm_cash_payment.__wrapped__(consumer)['success'] is True
        r = client_for(driver.user_id).post(url(trip), format='json')
        assert r.status_code == 200 and r.json()['data']['confirmed'] is True


class TestChat:
    def _consumer(self, trip, user, role):
        from servers.ride.chat_consumer import TripChatConsumer

        c = TripChatConsumer()
        c.trip_id, c.user, c.role, c.chat_group = trip.id, user, role, f'trip_chat_{trip.id}'
        sent, grouped = [], []

        async def send(text_data=None, **_):
            sent.append(json.loads(text_data))

        class Layer:
            async def group_send(self, group, event):
                grouped.append(event['payload'])

        c.send, c.channel_layer = send, Layer()
        return c, sent, grouped

    def test_the_broadcast_echoes_the_senders_client_id(self, world, people):  # noqa: F811
        rider, driver = people
        trip = cash_trip(world, rider, driver, completed=False)
        c, _, grouped = self._consumer(trip, rider, 'rider')
        async_to_sync(c.receive)(json.dumps({'action': 'send', 'body': 'Hi', 'client_id': 'r-1'}))
        assert grouped[0]['client_id'] == 'r-1' and grouped[0]['body'] == 'Hi'

    def test_a_send_after_the_trip_ended_is_refused_out_loud(self, world, people):  # noqa: F811
        rider, driver = people
        trip = cash_trip(world, rider, driver)
        c, sent, grouped = self._consumer(trip, rider, 'rider')
        async_to_sync(c.receive)(json.dumps({'action': 'send', 'body': 'Hi', 'client_id': 'r-2'}))
        assert grouped == []
        assert sent == [{'type': 'error', 'reason': 'CHAT_CLOSED', 'client_id': 'r-2'}]

    def test_unread_counts_the_other_sides_messages_and_marks_nothing(self, world, people):  # noqa: F811
        from servers.ride.models import ChatMessage

        rider, driver = people
        trip = cash_trip(world, rider, driver, completed=False)
        ChatMessage.objects.create(trip=trip, sender=driver.user_id, sender_role='driver', body='Here')
        ChatMessage.objects.create(trip=trip, sender=driver.user_id, sender_role='driver', body='Gate 2')
        ChatMessage.objects.create(trip=trip, sender=rider, sender_role='rider', body='OK')
        u = f'/api/v1/ride/trip/{trip.id}/chat/unread/'
        assert client_for(rider).get(u).json()['data']['unread'] == 2
        assert client_for(rider).get(u).json()['data']['unread'] == 2   # reading the count reads nothing
        assert client_for(driver.user_id).get(u).json()['data']['unread'] == 1
        assert client_for(hyd_driver(world, 'Y').user_id).get(u).status_code == 404


class TestRingingOfferPush:
    """A ride offer is a high-priority DATA-ONLY push (the driver app rings full-screen itself),
    expiring with the offer; every other push keeps its notification block and channel."""

    def test_an_offer_has_no_notification_block_and_expires_with_the_offer(self, settings):
        from datetime import timedelta
        from unittest import mock

        from django.utils import timezone
        from integrations.push import fcm_direct

        settings.RINGING_OFFER_PUSH = True
        expires = (timezone.now() + timedelta(seconds=60)).isoformat()
        with mock.patch('firebase_admin.messaging.send', return_value='m-1') as send:
            fcm_direct.send('device-token', 'New Ride Request', 'You have a new ride request.',
                            {'type': 'ride_request', 'trip_id': 7, 'expires_at': expires})
        msg = send.call_args.args[0]
        assert msg.notification is None
        assert msg.android.priority == 'high' and 55 <= msg.android.ttl <= 60
        assert msg.data['trip_id'] == '7' and msg.data['title'] == 'New Ride Request'

    def test_other_pushes_are_unchanged(self):
        from unittest import mock

        from integrations.push import fcm_direct

        with mock.patch('firebase_admin.messaging.send', return_value='m-1') as send:
            fcm_direct.send('device-token', 'T', 'B', {'type': 'ride_accepted'})
        msg = send.call_args.args[0]
        assert msg.notification.title == 'T' and msg.android.notification.channel_id == 'rides'

    def test_an_expired_offer_is_not_sent_and_the_setting_off_keeps_the_old_push(self, settings):
        from datetime import timedelta
        from unittest import mock

        from django.utils import timezone
        from integrations.push import fcm_direct

        gone = (timezone.now() - timedelta(seconds=5)).isoformat()
        settings.RINGING_OFFER_PUSH = True
        with mock.patch('firebase_admin.messaging.send', return_value='m-1') as send:
            assert fcm_direct.send('t', 'T', 'B', {'type': 'ride_request', 'expires_at': gone}) is None
        send.assert_not_called()
        settings.RINGING_OFFER_PUSH = False   # production until v7 is the minimum driver build
        with mock.patch('firebase_admin.messaging.send', return_value='m-1') as send:
            fcm_direct.send('t', 'New Ride Request', 'B', {'type': 'ride_request', 'trip_id': 7})
        assert send.call_args.args[0].notification.title == 'New Ride Request'
