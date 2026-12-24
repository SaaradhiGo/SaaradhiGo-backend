"""L6 partner fleet login and the cash receipt control (12 Dec). A partner's fleet_manager sees and
acts on its own fleet only; cash counts as received only when the receiver confirms it."""
import json
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from finance_world import client_for, make_rider, operator
from servers.admin_access.access import has_permission_at, scope_paths
from servers.admin_access.bridge import is_migrated
from servers.admin_access.models import AdminAssignment, AdminRole
from servers.admin_audit.models import AdminAuditLog
from finance_world import User
from servers.fleet import shifts as svc
from servers.fleet.models import CashShortfall, FleetOwner, HandoverPhoto, HandoverRecord
from servers.fleet.tasks import raise_cash_shortfalls
from servers.ride.models import Trip
from test_driver_active_trip_invariant import _make_trip, _status, accept
from test_fleet_model_1211 import GOOD, engaged, fleet, fleet_car, owner, planned, refused  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401

pytestmark = [pytest.mark.django_db]

BACK = {'odometer_km': 1100, 'fuel_percent': 50}
RIDER_NAME, RIDER_EMAIL = 'Rider Secretname', 'rider.secret'


def _cash_trip(driver, world, fare, tag):  # noqa: F811
    rider = make_rider(tag, '91')
    User.objects.filter(pk=rider.pk).update(full_name=RIDER_NAME, email=f'{RIDER_EMAIL}.{tag}@example.test')
    trip = _make_trip(rider, world.auto)
    accept(trip, driver.user_id)
    Trip.objects.filter(pk=trip.pk).update(payment_method='cash', final_fare_minor=fare,
                                           status_id=_status('completed'))
    return trip


def _returned(world, fleet_owner, tag, *, fare=80000, handed=80000):  # noqa: F811
    """A shift checked out, one cash trip, checked in with the driver's declared amount."""
    d, e = engaged(world, fleet_owner, tag)
    car = fleet_car(world, fleet_owner, vt=world.auto)
    shift = svc.check_out(d, GOOD, shift_id=planned(e, car).id)
    if fare:
        _cash_trip(d, world, fare, f'R{tag}')
    svc.check_in(d, {**BACK, 'cash_handed_minor': handed})
    return d, e, car, shift


def _partner(world, fleet_owner, n=1):  # noqa: F811
    user = User.objects.create_user(phone_number=f'+9198200{n:05d}', username=f'partner{n}',
                                    email=f'partner{n}@fleet.test', full_name=f'Partner {n}',
                                    role='admin', is_staff=True)
    AdminAssignment.objects.create(admin=user, role=AdminRole.objects.get(code='fleet_manager'),
                                   scope=world.geo['IN'], fleet_owner=fleet_owner)
    return client_for(user), user


# --- cash receipt control -----------------------------------------------------------------

def test_check_in_records_expected_and_declared_but_not_received(world, fleet):  # noqa: F811
    _d, _e, _car, shift = _returned(world, fleet, 'C1', fare=80000, handed=80000)
    rec = HandoverRecord.objects.get(shift=shift, kind='check_in')
    assert rec.cash_expected_minor == 80000 and rec.cash_handed_minor == 80000
    cash = svc.cash_state(rec)
    assert cash['state'] == 'not_received' and cash['received_minor'] is None
    assert cash['pending_shortfall_minor'] == 80000 and cash['received_by'] is None


def test_client_cannot_set_expected_cash(world, fleet):  # noqa: F811
    d, e = engaged(world, fleet, 'C2')
    svc.check_out(d, GOOD, shift_id=planned(e, fleet_car(world, fleet)).id)
    svc.check_in(d, {**BACK, 'cash_expected_minor': 1, 'cash_handed_minor': 0})
    assert HandoverRecord.objects.get(kind='check_in').cash_expected_minor == 0


def test_staff_confirms_in_full_and_it_is_audited(world, fleet):  # noqa: F811
    _d, _e, _car, shift = _returned(world, fleet, 'C3')
    client, staff = operator('super_admin', world.geo)
    r = client.post(f'/api/v1/fleet/admin/shifts/{shift.id}/cash/', {'received_minor': 80000}, format='json')
    assert r.status_code == 200, r.content[:300]
    cash = r.json()['data']['handovers'][-1]['cash']
    assert cash['state'] == 'received' and cash['received_by'] == staff.full_name
    assert cash['pending_shortfall_minor'] == 0 and not CashShortfall.objects.exists()
    log = AdminAuditLog.objects.get(action='fleet_cash_confirmed')
    assert log.actor_id == staff.id and log.after['cash_received_minor'] == 80000


def test_short_confirmation_becomes_a_pending_shortfall(world, fleet):  # noqa: F811
    d, _e, _car, shift = _returned(world, fleet, 'C4', fare=80000, handed=80000)
    _client, staff = operator('super_admin', world.geo)
    svc.confirm_cash(staff, shift, 50000)
    row = CashShortfall.objects.get(shift=shift)
    assert (row.amount_minor, row.status, row.driver_id) == (30000, 'pending', d.id)
    assert svc.cash_state(HandoverRecord.objects.get(shift=shift, kind='check_in'))['state'] == 'short'


def test_confirm_only_once_and_never_by_the_driver(world, fleet):  # noqa: F811
    d, _e, _car, shift = _returned(world, fleet, 'C5')
    refused('CASH_SELF_CONFIRM', svc.confirm_cash, d.user_id, shift, 80000)
    assert client_for(d.user_id).post(f'/api/v1/fleet/admin/shifts/{shift.id}/cash/',
                                      {'received_minor': 80000}, format='json').status_code == 403
    _client, staff = operator('super_admin', world.geo)
    svc.confirm_cash(staff, shift, 80000)
    refused('CASH_ALREADY_CONFIRMED', svc.confirm_cash, staff, shift, 80000)


def test_negative_or_missing_amount_refused(world, fleet):  # noqa: F811
    _d, _e, _car, shift = _returned(world, fleet, 'C6')
    client, _staff = operator('super_admin', world.geo)
    for body in ({'received_minor': -1}, {}, {'received_minor': 'ten'}, {'received_minor': 80000.9},
                 {'received_minor': '800.5'}, {'received_minor': True}):
        r = client.post(f'/api/v1/fleet/admin/shifts/{shift.id}/cash/', body, format='json')
        assert r.status_code == 400 and r.json()['error']['code'] == 'INVALID_AMOUNT'


def test_unconfirmed_cash_after_the_window_is_all_pending(world, fleet):  # noqa: F811
    _d, _e, _car, shift = _returned(world, fleet, 'C7', fare=60000, handed=60000)
    assert raise_cash_shortfalls(now=timezone.now() + timedelta(hours=fleet.cash_window_hours + 1)) == 1
    assert CashShortfall.objects.get(shift=shift).amount_minor == 60000   # the driver's word is not receipt
    _client, staff = operator('super_admin', world.geo)
    svc.confirm_cash(staff, shift, 60000)                                 # received late, in full
    row = CashShortfall.objects.get(shift=shift)
    assert (row.status, row.amount_minor) == ('cleared', 0)


def test_window_job_raises_nothing_once_confirmed(world, fleet):  # noqa: F811
    _d, _e, _car, shift = _returned(world, fleet, 'C9', fare=60000, handed=60000)
    _client, staff = operator('super_admin', world.geo)
    svc.confirm_cash(staff, shift, 60000)
    assert raise_cash_shortfalls(now=timezone.now() + timedelta(hours=fleet.cash_window_hours + 1)) == 0
    assert not CashShortfall.objects.exists()


def test_a_rejected_request_does_not_block_a_later_confirmation(world, fleet):  # noqa: F811
    from servers.approvals.models import REJECTED, ApprovalRequest

    _d, _e, _car, shift = _returned(world, fleet, 'CA', fare=60000, handed=0)
    raise_cash_shortfalls(now=timezone.now() + timedelta(hours=fleet.cash_window_hours + 1))
    _client, staff = operator('super_admin', world.geo)
    req = _propose(staff, shift)
    ApprovalRequest.objects.filter(pk=req.pk).update(status=REJECTED)
    svc.confirm_cash(staff, shift, 20000)
    row = CashShortfall.objects.get(shift=shift)
    assert (row.status, row.amount_minor, row.approval_request_id) == ('pending', 40000, None)


def _propose(maker, shift):
    from servers.approvals.models import REQUESTED
    from servers.fleet.workflows import propose_shortfall_decision

    row = CashShortfall.objects.get(shift=shift)
    out = propose_shortfall_decision(maker, row, decision='waive', reason='driver says paid at the depot')
    assert out.request.status == REQUESTED
    assert CashShortfall.objects.get(pk=row.pk).approval_request_id == out.request.pk
    return out.request


def test_confirmation_refused_while_a_checker_has_the_shortfall(world, fleet):  # noqa: F811
    _d, _e, _car, shift = _returned(world, fleet, 'C8', fare=60000, handed=0)
    raise_cash_shortfalls(now=timezone.now() + timedelta(hours=fleet.cash_window_hours + 1))
    _client, staff = operator('super_admin', world.geo)
    _propose(staff, shift)
    refused('CASH_SHORTFALL_IN_REVIEW', svc.confirm_cash, staff, shift, 60000)


# --- partner login: assignment rules ---------------------------------------------------------

def test_partner_role_needs_one_fleet_and_only_partner_roles_take_one(world, fleet):  # noqa: F811
    user = User.objects.create_user(phone_number='+919820099999', username='p9', role='admin', is_staff=True)
    fm, ops = AdminRole.objects.get(code='fleet_manager'), AdminRole.objects.get(code='city_ops_manager')
    with pytest.raises(ValidationError):
        AdminAssignment.objects.create(admin=user, role=fm, scope=world.geo['IN'])
    with pytest.raises(ValidationError):
        AdminAssignment.objects.create(admin=user, role=ops, scope=world.geo['IN'], fleet_owner=fleet)
    if 'US' in world.geo:
        with pytest.raises(ValidationError):
            AdminAssignment.objects.create(admin=user, role=fm, scope=world.geo['US'], fleet_owner=fleet)
    ok = AdminAssignment.objects.create(admin=user, role=ops, scope=world.geo['IN'])
    with pytest.raises(ValidationError):
        AdminAssignment.objects.filter(pk=ok.pk).update(fleet_owner=fleet)


def test_partner_holds_nothing_at_any_place(world, fleet):  # noqa: F811
    _client, user = _partner(world, fleet)
    assert not has_permission_at(user, 'fleet.read', world.geo['IN'])
    assert not has_permission_at(user, 'trip.read')
    assert scope_paths(user) == [] and is_migrated(user)       # never falls back to legacy grants


def test_a_revoked_partner_gets_nothing_not_legacy_access(world, fleet, settings):  # noqa: F811
    settings.ADMIN_ACCESS_STRICT = False
    client, user = _partner(world, fleet)
    AdminAssignment.objects.filter(admin=user).update(is_active=False)
    assert is_migrated(user)
    assert client.get('/api/v1/admin-access/me/').json()['data']['permissions'] == []
    for path in ('/api/v1/ride/admin/trips/', '/api/v1/rider/admin/', '/api/v1/fleet/admin/shifts/'):
        assert client.get(path).status_code == 403, path
    AdminAssignment.objects.filter(admin=user).update(is_active=True)
    AdminRole.objects.filter(code='fleet_manager').update(is_active=False)
    assert client.get('/api/v1/ride/admin/trips/').status_code == 403


def test_a_suspended_fleets_partner_loses_access(world, fleet):  # noqa: F811
    client, _user = _partner(world, fleet)
    type(fleet).objects.filter(pk=fleet.pk).update(status='suspended')
    assert client.get('/api/v1/fleet/admin/owners/').status_code == 403


def test_partner_whoami_shows_only_fleet(world, fleet):  # noqa: F811
    client, _user = _partner(world, fleet)
    body = client.get('/api/v1/admin-access/me/').json()['data']
    assert body['permissions'] == ['fleet.cash_confirm', 'fleet.read']
    assert body['fleet_owners'] == [{'id': fleet.id, 'name': 'Ace Cabs'}]


def test_partner_role_is_capped_even_if_its_row_is_widened(world, fleet):  # noqa: F811
    AdminRole.objects.filter(code='fleet_manager').update(permissions=['fleet.read', 'fleet.cash_confirm',
                                                                        'fleet.manage', 'trip.read', 'pii.view'])
    client, user = _partner(world, fleet)
    assert client.get('/api/v1/admin-access/me/').json()['data']['permissions'] == ['fleet.cash_confirm',
                                                                                      'fleet.read']
    assert client.post('/api/v1/fleet/admin/vehicles/', {'fleet_owner_id': fleet.id}, format='json').status_code == 403


def test_staff_grant_takes_a_fleet_owner(world, fleet, monkeypatch):  # noqa: F811
    from base import ops_mfa

    monkeypatch.setattr(ops_mfa, 'console_access_allowed', lambda request: True)
    client, _admin = operator('super_admin', world.geo)
    user = User.objects.create_user(phone_number='+919820088888', username='p8', email='p8@fleet.test',
                                    role='admin', is_staff=True)
    r = client.post(f'/api/v1/admin-access/staff/{user.id}/assignments/',
                    {'role': 'fleet_manager', 'scope': 'IN', 'fleet_owner_id': fleet.id,
                     'reason': 'Ace Cabs dispatcher'}, format='json')
    assert r.status_code == 201, r.content[:300]
    assert r.json()['data']['fleet_owner'] == {'id': fleet.id, 'name': 'Ace Cabs'}
    AdminAssignment.objects.filter(admin=user).update(is_active=False)
    other = owner(name='Bolt Fleet')
    again = client.post(f'/api/v1/admin-access/staff/{user.id}/assignments/',
                        {'role': 'fleet_manager', 'scope': 'IN', 'fleet_owner_id': other.id,
                         'reason': 'move to Bolt'}, format='json')
    assert again.status_code != 201 and AdminAssignment.objects.get(admin=user).fleet_owner_id == fleet.id


# --- partner login: never another fleet, never a rider ---------------------------------------

@pytest.fixture
def two_fleets(world, fleet, tmp_path, monkeypatch):  # noqa: F811
    from django.core.files.base import ContentFile
    from django.core.files.storage import FileSystemStorage

    from test_fleet_model_1211 import PNG

    monkeypatch.setattr(HandoverPhoto._meta.get_field('file'), 'storage', FileSystemStorage(location=str(tmp_path)))
    other = owner(name='Bolt Fleet')
    mine = _returned(world, fleet, 'PA')
    theirs = _returned(world, other, 'PB', fare=40000, handed=0)
    raise_cash_shortfalls(now=timezone.now() + timedelta(hours=30))
    for _d, _e, _car, shift in (mine, theirs):
        rec = HandoverRecord.objects.get(shift=shift, kind='check_in')
        HandoverPhoto.objects.create(handover=rec, kind='front', file=ContentFile(PNG, name='f.png'))
    client, user = _partner(world, fleet)
    return {'client': client, 'user': user, 'mine': mine, 'theirs': theirs, 'other': other}


LISTS = {'owners': 'id', 'vehicles': 'id', 'engagements': 'id', 'shifts': 'id', 'shortfalls': 'shift_id',
         'drivers': 'id'}


@pytest.mark.parametrize('name', sorted(LISTS))
def test_partner_lists_only_its_own_fleet(two_fleets, fleet, name):  # noqa: F811
    r = two_fleets['client'].get(f'/api/v1/fleet/admin/{name}/')
    assert r.status_code == 200, r.content[:300]
    rows = r.json()['data']
    assert rows, f'{name}: the partner should see its own rows'
    d_mine, e_mine, car_mine, s_mine = two_fleets['mine']
    d_theirs, e_theirs, car_theirs, s_theirs = two_fleets['theirs']
    theirs = {'owners': two_fleets['other'].id, 'vehicles': car_theirs.id, 'engagements': e_theirs.id,
              'shifts': s_theirs.id, 'shortfalls': s_theirs.id, 'drivers': d_theirs.id}[name]
    assert theirs not in {row[LISTS[name]] for row in rows}
    for row in rows:
        owner_id = row.get('fleet_owner_id', row.get('id') if name == 'owners' else None)
        if owner_id is None and name == 'shifts':
            owner_id = row['fleet_owner']['id']
        assert owner_id == fleet.id, (name, row)
    text = json.dumps(rows)
    assert RIDER_NAME not in text and RIDER_EMAIL not in text


def test_partner_details_of_another_fleet_are_not_found(two_fleets):
    client = two_fleets['client']
    s_theirs = two_fleets['theirs'][3]
    photo = HandoverPhoto.objects.get(handover__shift=s_theirs)
    assert client.get(f'/api/v1/fleet/admin/shifts/{s_theirs.id}/').status_code == 404
    assert client.get(f'/api/v1/fleet/photos/{photo.id}/file/').status_code == 404
    assert client.post(f'/api/v1/fleet/admin/shifts/{s_theirs.id}/cash/', {'received_minor': 1},
                       format='json').status_code == 404


def test_partner_shift_detail_has_trips_without_rider_data(two_fleets):
    client = two_fleets['client']
    s_mine = two_fleets['mine'][3]
    body = client.get(f'/api/v1/fleet/admin/shifts/{s_mine.id}/').json()['data']
    assert [set(t) for t in body['trips']] == [{'ref', 'status', 'payment_method', 'fare_minor', 'completed_at'}]
    assert body['trips'][0]['fare_minor'] == 80000
    text = json.dumps(body)
    assert RIDER_NAME not in text and RIDER_EMAIL not in text and 'rider' not in text.lower()


def test_partner_confirms_its_own_fleets_cash(two_fleets):
    client, user = two_fleets['client'], two_fleets['user']
    s_mine = two_fleets['mine'][3]
    r = client.post(f'/api/v1/fleet/admin/shifts/{s_mine.id}/cash/', {'received_minor': 80000}, format='json')
    assert r.status_code == 200, r.content[:300]
    assert r.json()['data']['handovers'][-1]['cash']['received_by'] == user.full_name
    assert AdminAuditLog.objects.get(action='fleet_cash_confirmed').actor_id == user.id


WRITES = [
    ('owners/', {'kind': 'partner', 'country': 'IN', 'legal_name': 'X'}),
    ('vehicles/', {'vehicle_type': 'auto', 'fuel_type': 'petrol', 'plate': 'TS00ZZ0000'}),
    ('engagements/', {'type': 'renter', 'terms': {'daily_rent_minor': 1}}),
    ('shifts/', {}),
    ('markets/IN/fleet-toggle/', {'enabled': False, 'reason': 'partner should not'}),
]


@pytest.mark.parametrize('path,body', WRITES)
def test_partner_cannot_write_even_for_its_own_fleet(two_fleets, fleet, path, body):  # noqa: F811
    r = two_fleets['client'].post(f'/api/v1/fleet/admin/{path}', {'fleet_owner_id': fleet.id, **body},
                                  format='json')
    assert r.status_code == 403, (path, r.status_code)


def test_partner_cannot_close_approve_or_decide(two_fleets):
    client = two_fleets['client']
    _d, e, car, shift = two_fleets['mine']
    short = CashShortfall.objects.filter(fleet_owner=e.fleet_owner).first()
    for path, body in ((f'shifts/{shift.id}/close/', {'reason': 'partner close'}),
                       (f'vehicles/{car.id}/approval/', {'approval_status': 'approved', 'reason': 'mine now'}),
                       (f'engagements/{e.id}/end/', {'reason': 'partner end'}),
                       (f'shortfalls/{short.id if short else 1}/decide/', {'decision': 'waive', 'reason': 'x'})):
        assert client.post(f'/api/v1/fleet/admin/{path}', body, format='json').status_code == 403, path


def test_partner_cannot_open_other_console_sections(two_fleets):
    client = two_fleets['client']
    trip = Trip.objects.filter(shift=two_fleets['mine'][3]).first()
    for path in ('/api/v1/ride/admin/trips/', '/api/v1/rider/admin/', '/api/v1/driver/admin/',
                 '/api/v1/admin-access/staff/'):
        assert client.get(path).status_code == 403, path
    assert client.get(f'/api/v1/ride/admin/trips/{trip.id}/').status_code in (403, 404)


def test_read_only_fleet_role_reads_but_cannot_write(world, fleet):  # noqa: F811
    role = AdminRole.objects.create(code='fleet_viewer', name='Fleet viewer', permissions=['fleet.read'])
    user = User.objects.create_user(phone_number='+919820077777', username='fv', role='admin', is_staff=True)
    AdminAssignment.objects.create(admin=user, role=role, scope=world.geo['IN'])
    client = client_for(user)
    r = client.get('/api/v1/fleet/admin/owners/')
    assert r.status_code == 200 and [o['id'] for o in r.json()['data']] == [fleet.id]
    assert client.post('/api/v1/fleet/admin/owners/', {'kind': 'partner', 'country': 'IN', 'legal_name': 'Y'},
                       format='json').status_code == 403


# --- cash confirmation by City Ops (their cities) and Finance (owner, 12 Dec) ----------------

def _in_city(fleet_owner, geo, code='IN-TG-HYD'):
    FleetOwner.objects.filter(pk=fleet_owner.pk).update(home_node=geo[code])
    fleet_owner.refresh_from_db()
    return fleet_owner


@pytest.mark.parametrize('role', ['city_ops_manager', 'finance'])
def test_city_ops_and_finance_confirm_cash_in_their_city(world, fleet, role):  # noqa: F811
    _in_city(fleet, world.geo)
    _d, _e, _car, shift = _returned(world, fleet, f'K{role[:2]}', fare=80000, handed=80000)
    client, staff = operator(role, world.geo, 'IN-TG-HYD')
    assert client.get(f'/api/v1/fleet/admin/shifts/{shift.id}/').status_code == 200
    r = client.post(f'/api/v1/fleet/admin/shifts/{shift.id}/cash/', {'received_minor': 50000}, format='json')
    assert r.status_code == 200, r.content[:300]
    assert r.json()['data']['handovers'][-1]['cash']['received_by'] == staff.full_name
    assert CashShortfall.objects.get(shift=shift).amount_minor == 30000
    assert AdminAuditLog.objects.get(action='fleet_cash_confirmed').actor_id == staff.id


@pytest.mark.parametrize('role', ['city_ops_manager', 'finance'])
def test_another_citys_staff_cannot_see_or_confirm(world, fleet, role):  # noqa: F811
    _in_city(fleet, world.geo)
    _d, _e, _car, shift = _returned(world, fleet, f'O{role[:2]}')
    client, _staff = operator(role, world.geo, 'IN-TG-WGL')
    assert client.get(f'/api/v1/fleet/admin/shifts/{shift.id}/').status_code == 404
    assert client.post(f'/api/v1/fleet/admin/shifts/{shift.id}/cash/', {'received_minor': 80000},
                       format='json').status_code == 404
    assert not HandoverRecord.objects.filter(shift=shift, cash_received_at__isnull=False).exists()


def test_city_ops_cannot_manage_fleets(world, fleet):  # noqa: F811
    _in_city(fleet, world.geo)
    client, _staff = operator('city_ops_manager', world.geo, 'IN-TG-HYD')
    assert client.post('/api/v1/fleet/admin/owners/', {'kind': 'partner', 'country': 'IN', 'legal_name': 'Z'},
                       format='json').status_code == 403


def test_only_the_agreed_roles_hold_cash_confirmation():
    from servers.admin_access.roles import ROLE_TEMPLATES
    holders = {t['code'] for t in ROLE_TEMPLATES if 'fleet.cash_confirm' in t['permissions']}
    assert holders - {'super_admin'} == {'city_ops_manager', 'finance', 'fleet_manager'}


def test_a_fleet_without_a_home_city_is_country_level(world, fleet):  # noqa: F811
    _d, _e, _car, shift = _returned(world, fleet, 'HN')
    city, _ = operator('city_ops_manager', world.geo, 'IN-TG-HYD')
    country, _ = operator('finance', world.geo, 'IN')
    assert city.get(f'/api/v1/fleet/admin/shifts/{shift.id}/').status_code == 404
    assert country.get(f'/api/v1/fleet/admin/shifts/{shift.id}/').status_code == 200


def test_no_place_for_the_fleet_means_no_place_access(world, fleet, monkeypatch):  # noqa: F811
    from servers.fleet import access
    _client, staff = operator('city_ops_manager', world.geo, 'IN-TG-HYD')
    monkeypatch.setattr(access, 'owner_node', lambda owner: None)
    assert not access.may(staff, 'fleet.cash_confirm', fleet)


def test_expected_cash_is_the_quote_when_no_promo_applied(world, fleet):  # noqa: F811
    """Ordinary trips keep final_fare NULL and charge the quote (found on QA, trip 1413)."""
    d, e = engaged(world, fleet, 'Q1')
    shift = svc.check_out(d, GOOD, shift_id=planned(e, fleet_car(world, fleet, vt=world.auto)).id)
    trip = _cash_trip(d, world, 42300, 'RQ1')
    Trip.objects.filter(pk=trip.pk).update(final_fare_minor=None, estimated_fare_minor=42300)
    assert svc.cash_collected_minor(shift) == 42300
    client, _ = operator('super_admin', world.geo)
    assert client.get(f'/api/v1/fleet/admin/shifts/{shift.id}/').json()['data']['trips'][0]['fare_minor'] == 42300
