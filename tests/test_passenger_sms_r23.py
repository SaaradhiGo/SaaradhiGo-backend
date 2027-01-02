"""Round 23 (owner): a ride booked for someone else -- the person riding is texted who is coming."""
from types import SimpleNamespace

import pytest

from base import sms_templates
from servers.ride import passenger as passenger_mod
from servers.ride.models import Trip
from servers.ride.passenger import clean_passenger, notify_passenger_assigned

from test_inr_whole_rupees_1123 import india  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def fake_send(phone, text, *, kind='', values=None, ttl=0, safety=False):
        calls.append({'phone': phone, 'text': text, 'kind': kind, 'values': values})
        return object()

    monkeypatch.setattr('servers.notifications.direct.sms.send_sms', fake_send)
    return calls


def _trip(india, name='Amma K', phone='+919000000001'):  # noqa: F811
    from finance_world import make_trip
    trip = make_trip(india.hyd, india.rider, india.driver, fare=100, completed=False)
    Trip.objects.filter(pk=trip.pk).update(passenger_name=name, passenger_phone=phone)
    trip.refresh_from_db()
    return trip


CAR = SimpleNamespace(color='White', brand='Maruti', model='Dzire', vehicle_number='TS09AB1234')


def test_india_passenger_gets_the_dlt_text_with_driver_car_and_plate(india, sent):  # noqa: F811
    trip = _trip(india)
    notify_passenger_assigned(trip, india.driver, CAR)
    assert len(sent) == 1
    msg = sent[0]
    assert msg['phone'] == '+919000000001' and msg['kind'] == 'passenger_ride_in'
    assert sms_templates.matches('passenger_ride_in', msg['text'])
    assert 'White Dzire TS09AB1234' in msg['text']
    assert all(len(v) <= 30 for v in msg['values'].values())


def test_us_passenger_gets_the_us_text(india, sent):  # noqa: F811
    trip = _trip(india, phone='+12085550123')
    notify_passenger_assigned(trip, india.driver, CAR)
    assert sent[0]['kind'] == 'passenger_ride'
    assert sms_templates.matches('passenger_ride', sent[0]['text'])


def test_no_text_when_the_rider_rides(india, sent):  # noqa: F811
    trip = _trip(india, name='', phone='')
    assert notify_passenger_assigned(trip, india.driver, CAR) is None
    assert sent == []


def test_long_values_are_cut_to_the_dlt_limit_and_a_missing_car_never_breaks(india, sent):  # noqa: F811
    trip = _trip(india)
    notify_passenger_assigned(trip, india.driver, SimpleNamespace(
        color='Metallic Midnight Blue Pearl', brand='Mahindra', model='Scorpio N Z8L Diesel AT',
        vehicle_number=''))
    notify_passenger_assigned(trip, india.driver, None)
    assert len(sent) == 2
    assert all(len(v) <= 30 for m in sent for v in m['values'].values())
    assert sent[1]['values']['vehicle'] == 'a car'
    assert passenger_mod.vehicle_words(SimpleNamespace(
        color='Metallic Midnight Blue Pearl', model='Scorpio N', vehicle_number='TS09AB1234')).endswith(' TS09AB1234')


def test_a_send_failure_never_breaks_the_accept(india, monkeypatch):  # noqa: F811
    trip = _trip(india)

    def boom(*a, **k):
        raise RuntimeError('broker down')

    monkeypatch.setattr('servers.notifications.direct.sms.send_sms', boom)
    assert notify_passenger_assigned(trip, india.driver, CAR) is None


def test_the_riders_own_number_is_me_not_an_error(india):  # noqa: F811
    user = india.rider
    user.country = 'IN'
    own = user.phone_number
    assert clean_passenger(user, 'Me Myself', own[3:] if own.startswith('+91') else own) == (None, None)


def test_templates_fit_dlt_rules():
    for kind in ('passenger_ride', 'passenger_ride_in'):
        t = sms_templates.TEMPLATES[kind]
        assert t.category == 'service'
        assert sms_templates.matches(kind, sms_templates.render(kind, **t.sample))
    assert '{#var#}' in sms_templates.dlt_text('passenger_ride_in')
    assert passenger_mod.VAR_MAX == 30


def test_accepting_a_trip_booked_for_someone_else_texts_them_once(db, django_capture_on_commit_callbacks):
    """Through the real `_accept_trip`: the passenger text is sent after the accept commits."""
    from unittest import mock

    import test_driver_active_trip_invariant as inv
    from django.contrib.auth import get_user_model

    from servers.driver.models import Driver, Vehicle, VehicleType
    User = get_user_model()

    vt, _ = VehicleType.objects.get_or_create(type='sedan')
    rider = User.objects.create_user(phone_number='+919300000231', role='rider')
    user = User.objects.create_user(phone_number='+919400000231', role='driver', full_name='Suresh Kumar')
    driver = Driver.objects.create(user_id=user, approved=True, status='online')
    car = Vehicle.objects.create(driver_id=driver, vehicle_type_id=vt, vehicle_number='TS09AB4321',
                                 color='White', model='Dzire')
    driver.active_vehicle = car
    driver.save(update_fields=['active_vehicle'])
    trip = inv._make_trip(rider, vt)
    Trip.objects.filter(pk=trip.pk).update(passenger_name='Amma K', passenger_phone='+919000000231')
    with mock.patch('servers.ride.passenger.notify_passenger_assigned') as notify, \
            django_capture_on_commit_callbacks(execute=True):
        result = inv.accept(trip, user)
    assert 'error' not in result
    notify.assert_called_once()
    assert notify.call_args.args[0].pk == trip.pk and notify.call_args.args[2].pk == car.pk


def test_a_driver_with_no_name_reads_a_driver_never_your(india, sent):  # noqa: F811
    trip = _trip(india)
    user = india.driver.user_id
    user.full_name = ''
    user.save(update_fields=['full_name'])
    notify_passenger_assigned(trip, india.driver, CAR)
    assert sent[0]['values']['driver'] == 'a driver'
    assert 'Your driver a driver' in sent[0]['text'] and 'Your is' not in sent[0]['text']


def test_vehicle_words_cut_at_a_word():
    words = passenger_mod.vehicle_words(SimpleNamespace(
        color='Metallic Midnight Blue Pearl', model='Scorpio N', vehicle_number='TS09AB1234'))
    assert len(words) <= 30 and words.endswith(' TS09AB1234')
    assert words.split(' TS09AB1234')[0] in ('Metallic Midnight', 'Metallic Midnight Blue')


def test_a_refused_accept_texts_nobody(db, django_capture_on_commit_callbacks):
    """Already on a trip: the accept is refused inside its transaction and nobody is texted."""
    from unittest import mock

    import test_driver_active_trip_invariant as inv
    from django.contrib.auth import get_user_model

    from servers.driver.models import Driver, Vehicle, VehicleType
    User = get_user_model()
    vt, _ = VehicleType.objects.get_or_create(type='sedan')
    rider = User.objects.create_user(phone_number='+919300000232', role='rider')
    user = User.objects.create_user(phone_number='+919400000232', role='driver', full_name='Suresh')
    driver = Driver.objects.create(user_id=user, approved=True, status='online')
    driver.active_vehicle = Vehicle.objects.create(driver_id=driver, vehicle_type_id=vt, vehicle_number='TS09AB4322')
    driver.save(update_fields=['active_vehicle'])
    inv._make_trip(rider, vt, status='in_progress', driver=driver)
    second = inv._make_trip(rider, vt)
    Trip.objects.filter(pk=second.pk).update(passenger_name='Amma K', passenger_phone='+919000000232')
    with mock.patch('servers.ride.passenger.notify_passenger_assigned') as notify, \
            django_capture_on_commit_callbacks(execute=True):
        result = inv.accept(second, user)
    assert 'error' in result
    notify.assert_not_called()
