"""qa_drivers_nearby: QA-only presence for Auto and Mini test drivers, fail-closed elsewhere."""
import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from servers.driver.models import Driver, Vehicle, VehicleType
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


@pytest.mark.skipif(redis_client is None, reason='needs Redis')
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


@pytest.mark.skipif(redis_client is None, reason='needs Redis')
def test_minutes_are_capped_at_30(qa):
    d = _driver(1, 'auto')
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=999)
    assert redis_client.ttl(f'{HEARTBEAT_PREFIX}{d.id}') <= 30 * 60


@pytest.mark.skipif(redis_client is None, reason='needs Redis')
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
