"""qa_drivers_nearby: QA-only presence for Auto and Mini test drivers, fail-closed elsewhere."""
import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from servers.driver.models import Driver, Vehicle, VehicleType
from servers import redis_client as rc
from servers.redis_client import HEARTBEAT_PREFIX, redis_client
from servers.ride.pickup_eta import pickup_eta

User = get_user_model()
pytestmark = pytest.mark.django_db
LAT, LNG = 17.4435, 78.3772  # Hyderabad


def _driver(n, vehicle_type, email=None, approved=True):
    user = User.objects.create_user(
        phone_number=f'+91900000{n:04d}', username=f'+91900000{n:04d}', role='driver',
        email=email or f'qa.driver{n}@saaradhigo.test')
    driver = Driver.objects.create(user_id=user, approved=approved, doc_status='approved')
    vt, _ = VehicleType.objects.get_or_create(type=vehicle_type)
    vehicle = Vehicle.objects.create(driver_id=driver, vehicle_type_id=vt, vehicle_number=f'TS09QA{n:04d}',
                                     brand='Bajaj', model='RE', color='yellow', year=2022, capacity=3)
    driver.active_vehicle = vehicle
    driver.save(update_fields=['active_vehicle'])
    return driver


@pytest.fixture
def qa(settings):
    settings.IS_PRODUCTION = False
    settings.ENVIRONMENT = 'qa'
    # CI runs a real Redis; start from a known state, never skip.
    assert redis_client is not None and redis_client.ping()
    for key in list(redis_client.scan_iter(match='drivers:geo:*')) + [
            'qa:drivers_nearby:placed']:
        redis_client.delete(key)


def test_puts_auto_and_mini_drivers_nearby_then_they_expire(qa, capsys):
    auto = _driver(1, 'auto')
    mini = _driver(2, 'mini')
    assert pickup_eta(LAT, LNG, 'auto') == (None, False)
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5)
    out = capsys.readouterr().out
    assert 'placed auto=1, mini=1' in out
    assert '@' not in out and '+91' not in out
    assert pickup_eta(LAT, LNG, 'auto')[1] is True
    assert pickup_eta(LAT, LNG, 'mini')[1] is True
    ttl = redis_client.ttl(f'{HEARTBEAT_PREFIX}{auto.id}')
    assert 0 < ttl <= 300
    call_command('qa_drivers_nearby', clear=True)
    assert pickup_eta(LAT, LNG, 'auto') == (None, False)
    assert redis_client.exists(f'{HEARTBEAT_PREFIX}{mini.id}') == 0


def test_minutes_are_capped_at_30(qa):
    d = _driver(1, 'auto')
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=999)
    assert redis_client.ttl(f'{HEARTBEAT_PREFIX}{d.id}') <= 30 * 60


def test_only_approved_qa_test_drivers_are_used(qa, capsys):
    _driver(1, 'auto', email='someone@example.com')
    _driver(2, 'auto', approved=False)
    _driver(3, 'sedan')
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG)
    out = capsys.readouterr().out
    assert 'placed auto=0, mini=0' in out
    assert pickup_eta(LAT, LNG, 'auto') == (None, False)


@pytest.mark.parametrize('production,environment', [
    (True, 'production'), (False, 'production'), (False, 'staging'), (False, ''), (True, 'qa')])
def test_fails_closed_outside_qa(settings, production, environment):
    settings.IS_PRODUCTION = production
    settings.ENVIRONMENT = environment
    with pytest.raises(CommandError, match='QA only'):
        call_command('qa_drivers_nearby', lat=LAT, lng=LNG)


def test_needs_a_point(qa):
    with pytest.raises(CommandError):
        call_command('qa_drivers_nearby')


def test_a_driver_already_online_is_left_alone(qa, capsys):
    tester = _driver(1, 'auto')
    other = _driver(2, 'auto')
    redis_client.setex(f'{HEARTBEAT_PREFIX}{tester.id}', 900, '1')
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5)
    out = capsys.readouterr().out
    assert f'driver {tester.id} class=auto skipped (already online)' in out
    assert 0 < redis_client.ttl(f'{HEARTBEAT_PREFIX}{tester.id}') <= 900
    assert redis_client.zscore('drivers:geo:auto', f'driver:{tester.id}:auto') is None
    assert redis_client.zscore('drivers:geo:auto', f'driver:{other.id}:auto') is not None


def test_a_driver_on_a_trip_is_skipped(qa, capsys):
    busy = _driver(1, 'mini')
    free = _driver(2, 'mini')
    rc.set_driver_active_trip(busy.id, 4242)
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5)
    out = capsys.readouterr().out
    assert f'driver {busy.id} class=mini skipped (on a trip)' in out
    assert redis_client.exists(f'{HEARTBEAT_PREFIX}{busy.id}') == 0
    assert redis_client.exists(f'{HEARTBEAT_PREFIX}{free.id}') == 1


def test_unknown_trip_state_counts_as_busy(qa, capsys, monkeypatch):
    d = _driver(1, 'auto')

    def unavailable(driver_id):
        raise rc.DriverTripStateUnavailable('redis down')
    monkeypatch.setattr(rc, 'get_driver_active_trip', unavailable)
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5)
    assert f'driver {d.id} class=auto skipped (on a trip)' in capsys.readouterr().out
    assert redis_client.exists(f'{HEARTBEAT_PREFIX}{d.id}') == 0


def test_clear_takes_every_placed_driver_offline_but_not_others(qa, capsys):
    placed = [_driver(n, 'auto') for n in range(1, 5)]
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5, per_class=2)
    capsys.readouterr()
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5, per_class=4)
    capsys.readouterr()
    # per_class=4 re-places our own two and adds two more: four in the set.
    assert redis_client.scard('qa:drivers_nearby:placed') == 4
    tester = _driver(5, 'auto')
    redis_client.setex(f'{HEARTBEAT_PREFIX}{tester.id}', 900, '1')
    call_command('qa_drivers_nearby', clear=True)
    assert 'cleared 4 driver(s)' in capsys.readouterr().out
    assert all(redis_client.exists(f'{HEARTBEAT_PREFIX}{d.id}') == 0 for d in placed)
    assert redis_client.exists(f'{HEARTBEAT_PREFIX}{tester.id}') == 1
