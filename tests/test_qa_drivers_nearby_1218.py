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
    db_type = {'mini': 'hatchback'}.get(vehicle_type, vehicle_type)  # the rider's Mini product
    vt, _ = VehicleType.objects.get_or_create(type=db_type)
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
    assert 'placed auto=1, mini=1, sedan=0' in out
    assert '@' not in out and '+91' not in out
    assert pickup_eta(LAT, LNG, 'auto')[1] is True
    assert pickup_eta(LAT, LNG, 'hatchback')[1] is True
    ttl = redis_client.ttl(f'{HEARTBEAT_PREFIX}{auto.id}')
    assert 0 < ttl <= 300
    # Round 19: the console live map sees them too (its own position key, same expiry).
    from servers.live_ops.positions import read_live_positions
    assert {auto.id, mini.id} <= {p.driver_id for p in read_live_positions()}
    assert 0 < redis_client.ttl(f'driver:livepos:{auto.id}') <= 300
    call_command('qa_drivers_nearby', clear=True)
    assert pickup_eta(LAT, LNG, 'auto') == (None, False)
    assert redis_client.exists(f'{HEARTBEAT_PREFIX}{mini.id}') == 0
    assert redis_client.exists(f'driver:livepos:{mini.id}') == 0


def test_minutes_are_capped_at_30(qa):
    d = _driver(1, 'auto')
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=999)
    assert redis_client.ttl(f'{HEARTBEAT_PREFIX}{d.id}') <= 30 * 60


def test_only_approved_qa_test_drivers_are_used(qa, capsys):
    _driver(1, 'auto', email='someone@example.com')
    _driver(2, 'auto', approved=False)
    _driver(3, 'suv')  # a class the tool never places
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG)
    out = capsys.readouterr().out
    assert 'placed auto=0, mini=0, sedan=0' in out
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


# --ensure-vehicles ---------------------------------------------------------------------------

def _bare_driver(n, email=None, approved=True, staff=False):
    user = User.objects.create_user(
        phone_number=f'+91900100{n:04d}', username=f'+91900100{n:04d}', role='driver',
        email=email or f'qa.spare{n}@saaradhigo.test', is_staff=staff)
    return Driver.objects.create(user_id=user, approved=approved, doc_status='approved')


def _active(driver):
    driver.refresh_from_db()
    v = driver.active_vehicle
    return v if v is not None and v.status == 'active' else None


@pytest.mark.parametrize('production,environment', [(True, 'production'), (False, 'staging'), (True, 'qa')])
def test_ensure_vehicles_fails_closed_outside_qa(settings, production, environment):
    settings.IS_PRODUCTION = production
    settings.ENVIRONMENT = environment
    spare = _bare_driver(1)
    with pytest.raises(CommandError, match='QA only'):
        call_command('qa_drivers_nearby', ensure_vehicles=True)
    assert Vehicle.objects.filter(driver_id=spare).count() == 0


def test_ensure_vehicles_creates_two_per_class_when_missing(qa, capsys):
    spares = [_bare_driver(n) for n in range(1, 6)]
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    out = capsys.readouterr().out
    assert 'ensure auto: ready=2 created=2' in out and 'ensure mini: ready=2 created=2' in out
    assert '@' not in out and '+91' not in out
    kinds = [(_active(d).vehicle_type_id.type if _active(d) else None) for d in spares]
    assert kinds == ['auto', 'auto', 'hatchback', 'hatchback', 'sedan']
    auto, mini = _active(spares[0]), _active(spares[2])
    assert (auto.brand, auto.model, auto.color) == ('Bajaj', 'RE', 'Yellow')
    assert (mini.brand, mini.model) == ('Maruti Suzuki', 'Celerio')
    assert auto.vehicle_number.startswith('TS09') and auto.approval_status == 'approved'
    # They are now what the presence step finds.
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5)
    assert 'placed auto=2, mini=2, sedan=2' in capsys.readouterr().out


def test_ensure_vehicles_is_idempotent(qa, capsys):
    spares = [_bare_driver(n) for n in range(1, 8)]
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    capsys.readouterr()
    before = (Vehicle.objects.count(), sorted(Vehicle.objects.values_list('id', 'status', 'approval_status')))
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    out = capsys.readouterr().out
    assert 'ensure auto: ready=2 created=0 activated=0' in out
    assert before == (Vehicle.objects.count(), sorted(Vehicle.objects.values_list('id', 'status', 'approval_status')))
    assert _active(spares[6]) is None


def test_ensure_vehicles_reuses_and_approves_existing_ones(qa, capsys):
    mine = _driver(1, 'auto', email='qa.driver9@saaradhigo.test')
    Vehicle.objects.filter(pk=mine.active_vehicle_id).update(approval_status='pending')
    spare = _bare_driver(1)
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    mine.active_vehicle.refresh_from_db()
    assert mine.active_vehicle.approval_status == 'approved'
    assert Vehicle.objects.filter(driver_id=mine).count() == 1
    assert _active(spare).vehicle_type_id.type == 'auto'


def test_ensure_vehicles_never_touches_qa_driver1_or_non_test_drivers(qa, capsys):
    reserved = _bare_driver(1, email='QA.Driver1@saaradhigo.test')
    outsider = _bare_driver(2, email='someone@example.com')
    staff = _bare_driver(3, staff=True)
    pending = _bare_driver(4, approved=False)
    blocked = _bare_driver(5)
    Driver.objects.filter(pk=blocked.pk).update(status='blocked')
    on_other_class = _driver(6, 'suv', email='qa.driver6@saaradhigo.test')
    ok = [_bare_driver(n) for n in range(7, 11)]
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    for d in (reserved, outsider, staff, pending, blocked):
        assert Vehicle.objects.filter(driver_id=d).count() == 0
        assert _active(d) is None
    # a driver that already has an active car of another class keeps it
    assert _active(on_other_class).vehicle_type_id.type == 'suv'
    assert Vehicle.objects.filter(driver_id=on_other_class).count() == 1
    assert all(_active(d) for d in ok)


def test_ensure_vehicles_reactivates_an_inactive_one_instead_of_adding(qa, capsys):
    d = _driver(1, 'auto', email='qa.driver9@saaradhigo.test')
    Vehicle.objects.filter(pk=d.active_vehicle_id).update(status='inactive')
    Driver.objects.filter(pk=d.pk).update(active_vehicle=None)
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    assert Vehicle.objects.filter(driver_id=d).count() == 1
    assert _active(d).vehicle_type_id.type == 'auto'


# dedicated drivers ---------------------------------------------------------------------------

def test_ensure_vehicles_creates_the_four_dedicated_drivers_when_short(qa, capsys):
    _hyderabad()
    shared = _driver(1, 'suv', email='qa.driver6@saaradhigo.test')
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    out = capsys.readouterr().out
    assert 'ensure auto: ready=2 created=2' in out and 'ensure mini: ready=2 created=2' in out
    assert '@' not in out and '+91' not in out
    made = Driver.objects.filter(user_id__email__regex=r'^qa\.(auto|mini)[12]@saaradhigo\.test$')
    assert made.count() == 4
    for d in made:
        assert d.approved and d.doc_status == 'approved' and d.status != 'blocked'
        assert not d.user_id.has_usable_password() and d.user_id.role == 'driver'
        assert d.active_vehicle.status == 'active' and d.active_vehicle.approval_status == 'approved'
        assert d.active_vehicle.vehicle_type_id.type in ('auto', 'hatchback')
    assert all(d.home_city.code == 'IN-TG-HYD' for d in made)
    assert all(d.user_id.phone_number.startswith('inv-qa-') for d in made)
    # shared driver untouched
    assert _active(shared).vehicle_type_id.type == 'suv'
    assert Vehicle.objects.filter(driver_id=shared).count() == 1


def test_dedicated_drivers_are_idempotent_and_counted_nearby(qa, capsys):
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    capsys.readouterr()
    before = (User.objects.count(), Driver.objects.count(), Vehicle.objects.count())
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    out = capsys.readouterr().out
    assert 'created=0 activated=0' in out
    assert before == (User.objects.count(), Driver.objects.count(), Vehicle.objects.count())
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5)
    assert 'placed auto=2, mini=2, sedan=2' in capsys.readouterr().out
    assert pickup_eta(LAT, LNG, 'auto')[1] is True and pickup_eta(LAT, LNG, 'hatchback')[1] is True
    assert pickup_eta(LAT, LNG, 'sedan')[1] is True


def test_dedicated_drivers_not_created_outside_qa(settings):
    settings.IS_PRODUCTION = True
    settings.ENVIRONMENT = 'qa'
    with pytest.raises(CommandError, match='QA only'):
        call_command('qa_drivers_nearby', ensure_vehicles=True)
    assert not User.objects.filter(email__iendswith='@saaradhigo.test').exists()


def _hyderabad():
    from servers.admin_access.models import CITY, COUNTRY, GLOBAL, STATE, GeoNode
    parent = None
    for kind, code, name in ((GLOBAL, 'GLOBAL', 'Global'), (COUNTRY, 'IN', 'India'),
                             (STATE, 'IN-TG', 'Telangana'), (CITY, 'IN-TG-HYD', 'Hyderabad')):
        parent, _ = GeoNode.objects.get_or_create(code=code, defaults={'kind': kind, 'name': name, 'parent': parent})
    return parent


def test_unusable_existing_dedicated_user_is_reported_not_skipped_silently(qa, capsys):
    _hyderabad()
    bare = _bare_driver(1, email='qa.auto1@saaradhigo.test', approved=False)
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    out = capsys.readouterr().out
    assert f'user {bare.user_id_id} (auto1) exists but not usable (not approved)' in out
    assert 'qa.auto1' not in out and '@' not in out


def test_placeholder_phone_drivers_are_safe_for_sms_and_dispatch(qa, settings):
    from unittest import mock
    from servers.auth_user.phone_identity import is_placeholder_phone
    from servers.notifications import recipients
    from servers.notifications.direct import sms
    from base.countries import country_of_phone
    from base import sms_templates
    from servers.ride.pickup_eta import pickup_eta
    call_command('qa_drivers_nearby', ensure_vehicles=True)
    d = Driver.objects.get(user_id__email='qa.auto1@saaradhigo.test')
    phone = d.user_id.phone_number
    assert is_placeholder_phone(phone)
    assert country_of_phone(phone) is None and sms_templates.country_of_phone(phone) == ''
    assert recipients.address_for(d.user_id, 'sms') == '' and recipients.address_for(d.user_id, 'whatsapp') == ''
    assert recipients.country_of(d.user_id) is None or isinstance(recipients.country_of(d.user_id), str)
    assert recipients.masked_for(d.user_id, 'sms') is not None
    assert recipients.address_for(d.user_id, 'push') == ''  # no device token: skipped, not crashed
    with mock.patch.object(sms, 'send_sms_task') as task:
        assert sms.send_sms(phone, 'hi') is None
        task.delay.assert_not_called()
    assert sms.send_sms_task.run(phone, 'ref')['success'] is False
    call_command('qa_drivers_nearby', lat=LAT, lng=LNG, minutes=5)
    assert pickup_eta(LAT, LNG, 'auto')[1] is True


def test_a_stray_mini_type_test_vehicle_is_moved_to_the_riders_mini(qa, capsys):
    """18 Dec: Mini drivers sat under type 'mini', which no rider product reads ("No drivers nearby")."""
    d = _driver(7, 'auto', email='qa.mini1@saaradhigo.test')
    stray, _ = VehicleType.objects.get_or_create(type='mini')
    Vehicle.objects.filter(pk=d.active_vehicle_id).update(vehicle_type_id=stray, is_seed=True)
    call_command('qa_drivers_nearby', ensure_vehicles=True, per_class=1, lat=LAT, lng=LNG, minutes=5)
    assert '1 test vehicle(s) moved to Mini' in capsys.readouterr().out
    assert _active(d).vehicle_type_id.type == 'hatchback'
    assert pickup_eta(LAT, LNG, 'hatchback')[1] is True


def test_us_classes_go_online_only_when_asked(qa, capsys):
    """Round 17: --classes puts the Treasure Valley's XL online near Boise, and nothing else."""
    from django.core.management.base import CommandError

    boise = (43.6150, -116.2023)
    _driver(1, 'standard')
    _driver(2, 'xl')
    _driver(3, 'auto')
    call_command('qa_drivers_nearby', lat=boise[0], lng=boise[1], minutes=5, classes='xl')
    assert 'placed xl=1;' in capsys.readouterr().out
    assert pickup_eta(*boise, 'xl')[1] is True
    assert pickup_eta(*boise, 'standard') == (None, False)
    assert pickup_eta(*boise, 'auto') == (None, False)
    with pytest.raises(CommandError):
        call_command('qa_drivers_nearby', lat=boise[0], lng=boise[1], classes='rocket')
