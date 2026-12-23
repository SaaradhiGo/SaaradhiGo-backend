"""Ride notifications: sentence case, US or Indian English by account country."""
from decimal import Decimal as D
from unittest import mock

import pytest

from servers.notifications.ride_copy import ride_copy
from servers.ride.models import Trip, TripStatus
from servers.rider.models import Notification

pytestmark = pytest.mark.django_db

US_PHONE = '+14155550123'


def _trip(rider, driver, code):
    st, _ = TripStatus.objects.get_or_create(status_code=code)
    return Trip.objects.create(
        user_id=rider, driver_id=driver.driver if driver else None,
        pickup_lat=D('17.4'), pickup_long=D('78.4'),
        destination_lat=D('17.45'), destination_long=D('78.36'),
        estimated_fare=D('150.00'), status_id=st,
    )


def _us(user):
    user.phone_number = US_PHONE
    user.save(update_fields=['phone_number'])
    return user


class _U:
    def __init__(self, phone):
        self.phone_number = phone


US, IN = _U(US_PHONE), _U('+919999999999')


@pytest.mark.parametrize('key,us_title,us_msg,in_title,in_msg', [
    ('rider_canceled', 'Ride canceled', 'Your ride has been canceled.',
     'Ride cancelled', 'Your ride has been cancelled.'),
    ('auto_canceled', 'Ride canceled',
     'Your ride request was automatically canceled because no driver accepted in time. '
     'Please try again.',
     'Ride cancelled',
     'Your ride request was automatically cancelled because no driver accepted in time. '
     'Please try again.'),
    ('driver_notified_in_app', 'Ride canceled by rider', 'Rider canceled T1.',
     'Ride cancelled by rider', 'Rider cancelled T1.'),
    ('operator_canceled', 'Ride canceled', 'T1 was canceled by support.',
     'Ride cancelled', 'T1 was cancelled by support.'),
    ('accepted', 'Ride accepted', None, 'Ride accepted', None),
    ('completed', 'Ride completed', 'Your ride has been completed. Final fare: $9.00',
     'Ride completed', 'Your ride has been completed. Final fare: $9.00'),
])
def test_copy_by_account_country(key, us_title, us_msg, in_title, in_msg):
    assert ride_copy(key, US, ref='T1', fare='$9.00') == (us_title, us_msg)
    assert ride_copy(key, IN, ref='T1', fare='$9.00') == (in_title, in_msg)


def test_rider_cancel_us_and_india(auth_client_rider, django_capture_on_commit_callbacks):
    client, rider = auth_client_rider
    trip = _trip(rider, None, 'accepted')
    with mock.patch('servers.auth_user.services.send_push_notification') as push, \
            django_capture_on_commit_callbacks(execute=True):
        assert client.post(f'/api/v1/ride/trip/{trip.id}/cancel/', {}, format='json').status_code == 200
    n = Notification.objects.get(user_id=rider)
    assert (n.title, n.message) == ('Ride cancelled', 'Your ride has been cancelled.')
    assert push.call_args.args[1:3] == ('Ride cancelled', 'Your ride has been cancelled.')


def test_rider_cancel_us(auth_client_rider, django_capture_on_commit_callbacks):
    client, rider = auth_client_rider
    _us(rider)
    trip = _trip(rider, None, 'accepted')
    with mock.patch('servers.auth_user.services.send_push_notification') as push, \
            django_capture_on_commit_callbacks(execute=True):
        assert client.post(f'/api/v1/ride/trip/{trip.id}/cancel/', {}, format='json').status_code == 200
    n = Notification.objects.get(user_id=rider)
    assert (n.title, n.message) == ('Ride canceled', 'Your ride has been canceled.')
    assert push.call_args.args[1:3] == ('Ride canceled', 'Your ride has been canceled.')


@pytest.mark.parametrize('us,word', [(True, 'canceled'), (False, 'cancelled')])
def test_no_driver_auto_cancel(auth_client_rider, us, word):
    from servers.ride.tasks import auto_cancel_trip
    _, rider = auth_client_rider
    if us:
        _us(rider)
    trip = _trip(rider, None, 'searching')
    with mock.patch('servers.redis_client.peek_offered_drivers', return_value=None):
        auto_cancel_trip.run(trip.id)
    n = Notification.objects.get(user_id=rider)
    assert n.title == f'Ride {word}'
    assert n.message == (f'Your ride request was automatically {word} because no driver '
                         'accepted in time. Please try again.')


@pytest.mark.parametrize('us,word', [(True, 'canceled'), (False, 'cancelled')])
def test_driver_cancel_tells_rider(auth_client_driver, auth_client_rider, us, word,
                                   django_capture_on_commit_callbacks):
    driver_client, driver = auth_client_driver
    _, rider = auth_client_rider
    if us:
        _us(rider)
    trip = _trip(rider, driver, 'accepted')
    with mock.patch('servers.auth_user.services.send_push_notification'), \
            django_capture_on_commit_callbacks(execute=True):
        r = driver_client.post(f'/api/v1/ride/trip/{trip.id}/driver-cancel/',
                               {'reason': 'no_show'}, format='json')
    assert r.status_code == 200, r.content
    n = Notification.objects.filter(user_id=rider).first()
    assert n is not None
    assert n.title == f'Driver {word} your trip'
    assert f'Your assigned driver {word} ' in n.message
