"""iOS round 1: a ride offer reaches an iPhone as a visible, time-sensitive alert (iOS does not wake
a closed app for data-only pushes); Android still gets the data-only ringing message."""
from unittest import mock

from integrations.push import fcm_direct


def _sent(data, settings):
    settings.RINGING_OFFER_PUSH = True
    with mock.patch('firebase_admin.messaging.send', return_value='m-1') as send:
        fcm_direct.send('device-token', 'New ride request', 'Pickup 2 km away', data)
    return send.call_args.args[0]


def test_ride_offer_is_a_time_sensitive_alert_on_ios(settings):
    msg = _sent({'type': 'ride_request', 'trip_id': 9}, settings)
    assert msg.notification is None            # Android: still data-only, the app rings itself
    assert msg.android.priority == 'high'
    aps = msg.apns.payload.aps
    assert aps.alert.title == 'New ride request' and aps.alert.body == 'Pickup 2 km away'
    assert aps.custom_data == {'interruption-level': 'time-sensitive'}
    assert aps.category == 'ride_offer'
    assert msg.apns.headers['apns-priority'] == '10'
    assert msg.apns.headers['apns-push-type'] == 'alert'


def test_ios_alert_expires_with_the_offer(settings):
    with mock.patch('integrations.push.fcm_direct.time.time', return_value=1_000_000):
        msg = _sent({'type': 'ride_request', 'trip_id': 9}, settings)
    assert msg.apns.headers['apns-expiration'] == str(1_000_000 + 90)


def test_offer_closed_is_a_background_push_on_ios(settings):
    msg = _sent({'type': 'offer_closed', 'trip_id': 9}, settings)
    assert msg.notification is None
    assert msg.apns.headers == {'apns-priority': '5', 'apns-push-type': 'background'}
    assert msg.apns.payload.aps.content_available is True
