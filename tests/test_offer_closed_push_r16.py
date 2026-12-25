"""Round 16: an offer another driver took (or the rider cancelled) stops ringing on the other phones,
also when their app is in the background: a silent, data-only `offer_closed` push."""
from unittest import mock

import pytest
from django.contrib.auth import get_user_model

from servers.driver.models import Driver
from servers.ride import dispatch

User = get_user_model()


def test_offer_closed_is_silent_and_data_only():
    from integrations.push import fcm_direct

    with mock.patch('firebase_admin.messaging.send', return_value='m-1') as send:
        fcm_direct.send('device-token', '', '', {'type': 'offer_closed', 'trip_id': 7})
    msg = send.call_args.args[0]
    assert msg.notification is None
    assert msg.data == {'type': 'offer_closed', 'trip_id': '7'}
    assert msg.android.priority == 'high'


def _driver(phone, token):
    user = User.objects.create_user(phone_number=phone, role='driver')
    user.fcm_token = token
    user.save(update_fields=['fcm_token'])
    return Driver.objects.create(user_id=user)


@pytest.mark.django_db
def test_the_drivers_who_lost_the_offer_get_the_silent_push(settings):
    settings.RINGING_OFFER_PUSH = True
    winner, loser, no_token = (_driver('+919566100001', 'tok-a'), _driver('+919566100002', 'tok-b'),
                               _driver('+919566100003', ''))
    offered = [str(winner.id), str(loser.id), str(no_token.id)]
    with mock.patch('servers.redis_client.pop_offered_drivers', return_value=offered), \
            mock.patch.object(dispatch, 'get_channel_layer', return_value=None), \
            mock.patch('servers.notifications.direct.push.send_push_notification_task.delay') as delay:
        dispatch.dismiss_outstanding_offers(55, exclude_driver_id=winner.id, reason="accepted")
    assert [c.args for c in delay.call_args_list] == [
        (loser.user_id_id, '', '', {'type': 'offer_closed', 'trip_id': '55'})]


@pytest.mark.django_db
def test_without_ringing_pushes_nothing_is_sent(settings):
    settings.RINGING_OFFER_PUSH = False
    loser = _driver('+919566100004', 'tok-c')
    with mock.patch('servers.redis_client.pop_offered_drivers', return_value=[str(loser.id)]), \
            mock.patch.object(dispatch, 'get_channel_layer', return_value=None), \
            mock.patch('servers.notifications.direct.push.send_push_notification_task.delay') as delay:
        dispatch.dismiss_outstanding_offers(56, reason="cancelled")
    delay.assert_not_called()
