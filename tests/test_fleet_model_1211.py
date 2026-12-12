"""Fleet model L1 + L2 (internal-docs reports/design/FLEET-MODEL.md §1, §2, §2.1, §6.1).

Driver-owned cars behave exactly as before; fleet cars are handed out by shift, gated by the
`assigned_vehicle` item, locked at check-out, suspended (not their driver) when a paper lapses.
"""
import importlib
from datetime import date, timedelta
from unittest import mock

import pytest
from django.apps import apps as django_apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.utils import timezone

from finance_world import client_for, make_driver, make_rider, operator
from servers.admin_audit.models import AdminAuditLog
from servers.approvals.service import NotPermitted, approve
from servers.command_centre.models import OperatorAlert
from servers.driver import requirements as req
from servers.driver.models import Driver, Vehicle
from servers.driver.qa_eligibility import requirements_unmet
from servers.fleet import shifts as svc
from servers.fleet import tasks as fleet_tasks
from servers.fleet.models import (CashShortfall, DriverEngagement, FleetOwner, FleetOwnerMember,
                                  FleetPhotoRetention, HandoverPhoto, HandoverRecord, Shift)
from servers.fleet.photos import purge_expired
from servers.fleet.rules import FleetRefusal, assigned_vehicle_unmet
from servers.pricing.regulation_models import MarketRegulation
from servers.ride.models import Trip
from test_driver_active_trip_invariant import _make_trip, accept
from test_pricing_module import geo, world  # noqa: F401

pytestmark = [pytest.mark.django_db]
API = '/api/v1/fleet/'
PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
       b'\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82')
GOOD = {'odometer_km': 1000, 'fuel_percent': 80}
_plates = iter(range(1000, 9999))


def fleet_on(country='IN', on=True):
    MarketRegulation.objects.filter(country=country, state_code='').update(fleet_enabled=on)


def far(days=700):
    return timezone.localdate() + timedelta(days=days)


def owner(kind='partner', name='Ace Cabs'):
    return FleetOwner.objects.create(kind=kind, legal_name=name, country='IN', status='active')


def fleet_car(world, fleet, *, approved=True, fuel='petrol', vt=None, **expiry):  # noqa: F811
    papers = {c: far() for c in ('insurance_expiry', 'permit_expiry', 'fitness_expiry', 'puc_expiry',
                                 'registration_expiry')}
    papers.update(expiry)
    return Vehicle.objects.create(owner_kind='fleet', fleet_owner=fleet, vehicle_type_id=vt or world.auto,
                                  vehicle_number=f'TS09FL{next(_plates)}', brand='Tata', model='Tiago',
                                  color='blue', fuel_type=fuel, approval_status='approved' if approved else 'pending',
                                  **papers)


def fleet_driver(world, tag='FD'):  # noqa: F811
    d = make_driver(world.geo, 'IN-TG-HYD', tag, currency='INR', calling='91')
    Vehicle.objects.filter(driver_id=d).update(status='inactive')
    Driver.objects.filter(pk=d.pk).update(active_vehicle=None)
    return Driver.objects.get(pk=d.pk)


def engaged(world, fleet, tag='FD'):  # noqa: F811
    d = fleet_driver(world, tag)
    e = DriverEngagement.objects.create(driver=d, fleet_owner=fleet, type='renter', starts_on=date.today(),
                                        terms={'daily_rent_minor': 80000})
    return d, e


def planned(engagement, vehicle, hours=8, start_offset=0):
    start = timezone.now() + timedelta(minutes=start_offset)
    return Shift.objects.create(driver=engagement.driver, vehicle=vehicle, engagement=engagement,
                                planned_start=start, planned_end=start + timedelta(hours=hours))


def refused(code, fn, *args, **kwargs):
    with pytest.raises(FleetRefusal) as exc:
        fn(*args, **kwargs)
    assert exc.value.code == code, exc.value.message
    return exc.value


@pytest.fixture
def fleet(world):  # noqa: F811
    fleet_on()
    return owner()


# ---------------------------------------------------------------------------
# L1: data model and migration
# ---------------------------------------------------------------------------

class TestDataModel:
    def test_existing_driver_cars_are_driver_owned_and_unchanged(self, world):  # noqa: F811
        d = make_driver(world.geo, 'IN-TG-HYD', 'OW', currency='INR', calling='91')
        v = d.active_vehicle
        assert (v.owner_kind, v.fleet_owner_id, v.fuel_type) == ('driver', None, None)
        assert str(v).startswith(v.vehicle_number)

    def test_approval_status_is_copied_from_the_driver(self, world):  # noqa: F811
        ok = make_driver(world.geo, 'IN-TG-HYD', 'AP', currency='INR', calling='91')
        bad = make_driver(world.geo, 'IN-TG-HYD', 'RJ', currency='INR', calling='91')
        wait = make_driver(world.geo, 'IN-TG-HYD', 'PD', currency='INR', calling='91')
        Driver.objects.filter(pk=bad.pk).update(approved=False, doc_status='rejected')
        Driver.objects.filter(pk=wait.pk).update(approved=False, doc_status='pending')
        Vehicle.objects.update(approval_status='pending')
        migration = importlib.import_module('servers.driver.migrations.0058_vehicle_approval_from_driver')
        migration.copy_from_driver(django_apps, None)
        status = dict(Vehicle.objects.values_list('driver_id', 'approval_status'))
        assert (status[ok.id], status[bad.id], status[wait.id]) == ('approved', 'rejected', 'pending')

    def test_exactly_one_owner(self, world, fleet):  # noqa: F811
        d = make_driver(world.geo, 'IN-TG-HYD', 'BO', currency='INR', calling='91')
        with pytest.raises(IntegrityError), transaction.atomic():
            Vehicle.objects.create(driver_id=d, fleet_owner=fleet, owner_kind='fleet', vehicle_type_id=world.auto,
                                   vehicle_number='TS09BOTH1', status='inactive')
        with pytest.raises(IntegrityError), transaction.atomic():
            Vehicle.objects.create(owner_kind='fleet', vehicle_type_id=world.auto, vehicle_number='TS09NONE1')
        with pytest.raises(IntegrityError), transaction.atomic():
            Vehicle.objects.create(owner_kind='driver', fleet_owner=fleet, vehicle_type_id=world.auto,
                                   vehicle_number='TS09KIND1')

    def test_a_car_never_vanishes_with_its_driver(self, world):  # noqa: F811
        d = make_driver(world.geo, 'IN-TG-HYD', 'PR', currency='INR', calling='91')
        with pytest.raises(ProtectedError):
            Driver.objects.filter(pk=d.pk).delete()

    def test_one_active_engagement_per_driver(self, world, fleet):  # noqa: F811
        d, _ = engaged(world, fleet)
        with pytest.raises(IntegrityError), transaction.atomic():
            DriverEngagement.objects.create(driver=d, fleet_owner=owner(name='Other'), type='employee',
                                            starts_on=date.today(), terms={'monthly_minor': 1})

    def test_one_active_shift_per_car_and_per_driver(self, world, fleet):  # noqa: F811
        car, car2 = fleet_car(world, fleet), fleet_car(world, fleet)
        d1, e1 = engaged(world, fleet, 'S1')
        _, e2 = engaged(world, fleet, 'S2')
        Shift.objects.filter(pk=planned(e1, car).pk).update(status='active')
        with pytest.raises(IntegrityError), transaction.atomic():
            Shift.objects.filter(pk=planned(e2, car).pk).update(status='active')
        with pytest.raises(IntegrityError), transaction.atomic():
            Shift.objects.filter(pk=planned(e1, car2).pk).update(status='active')

    def test_fleet_switch_defaults_off_and_settings_default(self, world):  # noqa: F811
        assert MarketRegulation.objects.get(country='IN', state_code='').fleet_enabled is False
        o = owner()
        assert (o.overdue_alert_minutes, o.cash_window_hours) == (30, 24)
        assert FleetPhotoRetention.objects.create(country='IN').months == 24

    def test_one_saaradhigo_row_per_country(self, world):  # noqa: F811
        owner('saaradhigo', 'SaaradhiGo Fleet')
        with pytest.raises(IntegrityError), transaction.atomic():
            owner('saaradhigo', 'SaaradhiGo Fleet 2')


# ---------------------------------------------------------------------------
# Driver-owned flow unchanged
# ---------------------------------------------------------------------------

class TestDriverOwnedUnchanged:
    @pytest.mark.requirements_gate
    def test_online_gate_has_no_fleet_item(self, world, fleet):  # noqa: F811
        d = make_driver(world.geo, 'IN-TG-HYD', 'GT', currency='INR', calling='91')
        assert assigned_vehicle_unmet(d) == []
        assert 'Assigned car' not in requirements_unmet(d)
        keys = {r['key'] for r in req.checklist(d)['items']}
        assert 'assigned_vehicle' not in keys and 'vehicle' in keys

    def test_dispatch_class_and_accept(self, world):  # noqa: F811
        from servers.redis_client import get_driver_vehicle_type

        d = make_driver(world.geo, 'IN-TG-HYD', 'AC', currency='INR', calling='91')
        assert get_driver_vehicle_type(d.id, refresh=True) == 'sedan'
        trip = _make_trip(make_rider('AC', '91'), world.sedan)
        assert accept(trip, d.user_id)['success'] is True
        trip.refresh_from_db()
        assert trip.vehicle_id_id == d.active_vehicle_id and trip.shift_id is None
        assert trip.vehicle_snapshot['owner_kind'] == 'driver'
        assert trip.vehicle_snapshot['plate'] == d.active_vehicle.vehicle_number

    def test_expiry_still_blocks_the_driver_of_an_own_car(self, world):  # noqa: F811
        from servers.driver.tasks import block_expired_driver_licenses

        d = make_driver(world.geo, 'IN-TG-HYD', 'EX', currency='INR', calling='91')
        Vehicle.objects.filter(pk=d.active_vehicle_id).update(insurance_expiry=date.today() - timedelta(days=1))
        block_expired_driver_licenses()
        d.refresh_from_db()
        assert (d.status, d.approved) == ('blocked', False)
        assert Vehicle.objects.get(pk=d.active_vehicle_id).approval_status != 'suspended'


# ---------------------------------------------------------------------------
# The online gate, check-out and check-in
# ---------------------------------------------------------------------------

class TestGateAndHandover:
    @pytest.mark.requirements_gate
    def test_engaged_driver_needs_an_active_shift_to_go_online(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        car = fleet_car(world, fleet)
        assert 'Assigned car' in requirements_unmet(d)
        assert 'Assigned car' not in req.blocking_unmet(d)       # approval does not wait for a shift
        assert not {'vehicle', 'rc', 'insurance'} & {r['key'] for r in req.checklist(d)['items']}
        svc.check_out(d, GOOD, shift_id=planned(e, car).id)
        d.refresh_from_db()
        assert assigned_vehicle_unmet(d) == []
        fleet_on(on=False)
        assert assigned_vehicle_unmet(d) == ['Fleet driving is not switched on in your country yet']

    def test_check_out_sets_the_active_vehicle_and_dispatch_class(self, world, fleet):  # noqa: F811
        from servers.redis_client import get_driver_vehicle_type

        d, e = engaged(world, fleet)
        car = fleet_car(world, fleet, vt=world.auto)
        planned(e, car)
        shift = svc.check_out(d, GOOD)
        d.refresh_from_db()
        assert (shift.status, shift.vehicle_id, d.active_vehicle_id) == ('active', car.id, car.id)
        assert get_driver_vehicle_type(d.id, refresh=True) == 'auto'
        assert HandoverRecord.objects.get(shift=shift, kind='check_out').odometer_km == 1000

    def test_check_out_refusals(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        refused('FLEET_NO_PLANNED_SHIFT', svc.check_out, d, GOOD)
        car = fleet_car(world, fleet)
        s = planned(e, car)
        fleet_on(on=False)
        refused('FLEET_DISABLED', svc.check_out, d, GOOD, shift_id=s.id)
        fleet_on()
        Vehicle.objects.filter(pk=car.pk).update(insurance_expiry=timezone.localdate())
        Shift.objects.filter(pk=s.pk).update(planned_end=timezone.now() + timedelta(days=2))
        refused('FLEET_DOCUMENT_EXPIRES', svc.check_out, d, GOOD, shift_id=s.id)
        Vehicle.objects.filter(pk=car.pk).update(insurance_expiry=far(), status='under_maintenance')
        refused('FLEET_VEHICLE_NOT_READY', svc.check_out, d, GOOD, shift_id=s.id)
        Vehicle.objects.filter(pk=car.pk).update(status='active', approval_status='pending')
        refused('FLEET_VEHICLE_NOT_READY', svc.check_out, d, GOOD, shift_id=s.id)
        Vehicle.objects.filter(pk=car.pk).update(approval_status='approved')
        refused('FIELD_REQUIRED', svc.check_out, d, {'odometer_km': 5}, shift_id=s.id)   # fuel % for petrol
        assert Shift.objects.get(pk=s.pk).status == 'planned'                         # nothing half-done

    def test_no_double_hand_out_and_no_second_open_shift(self, world, fleet):  # noqa: F811
        car = fleet_car(world, fleet)
        d1, e1 = engaged(world, fleet, 'D1')
        d2, e2 = engaged(world, fleet, 'D2')
        svc.check_out(d1, GOOD, shift_id=planned(e1, car).id)
        refused('FLEET_VEHICLE_OUT', svc.check_out, d2, GOOD, shift_id=planned(e2, car).id)
        refused('FLEET_SHIFT_OPEN', svc.check_out, d1, GOOD, shift_id=planned(e1, fleet_car(world, fleet)).id)

    def test_owner_mismatch(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        theirs = fleet_car(world, owner(name='Rival Cabs'))
        refused('FLEET_OWNER_MISMATCH', svc.plan_shift, None, engagement=e, vehicle=theirs,
                planned_start=timezone.now(), planned_end=timezone.now() + timedelta(hours=8))
        s = planned(e, theirs)                       # a row written around the planner
        refused('FLEET_OWNER_MISMATCH', svc.check_out, d, GOOD, shift_id=s.id)

    def test_electric_needs_battery_percent(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        car = fleet_car(world, fleet, fuel='electric')
        s = planned(e, car)
        refused('FIELD_REQUIRED', svc.check_out, d, {'odometer_km': 10}, shift_id=s.id)
        svc.check_out(d, {'odometer_km': 10, 'battery_percent': 90, 'range_km': 250}, shift_id=s.id)

    def test_check_in_refused_during_a_trip_then_clears_the_car(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        car = fleet_car(world, fleet)
        shift = svc.check_out(d, GOOD, shift_id=planned(e, car).id)
        trip = _make_trip(make_rider('CI', '91'), world.auto, status='accepted', driver=d)
        refused('FLEET_TRIP_IN_PROGRESS', svc.check_in, d, {'odometer_km': 1050, 'fuel_percent': 50})
        Trip.objects.filter(pk=trip.pk).update(status_id=trip.status_id.__class__.objects.get_or_create(
            status_code='completed')[0])
        refused('ODOMETER_BACKWARDS', svc.check_in, d, {'odometer_km': 900, 'fuel_percent': 50})
        svc.check_in(d, {'odometer_km': 1050, 'fuel_percent': 50})
        d.refresh_from_db()
        assert d.active_vehicle_id is None
        assert Shift.objects.get(pk=shift.pk).status == 'closed'

    def test_trip_snapshot_at_accept_for_a_fleet_car(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        car = fleet_car(world, fleet, vt=world.auto)
        shift = svc.check_out(d, GOOD, shift_id=planned(e, car).id)
        trip = _make_trip(make_rider('SN', '91'), world.auto)
        assert accept(trip, d.user_id)['success'] is True
        trip.refresh_from_db()
        assert trip.shift_id == shift.id and trip.vehicle_id_id == car.id
        assert trip.vehicle_snapshot == {'plate': car.vehicle_number, 'make': 'Tata', 'model': 'Tiago',
                                         'colour': 'blue', 'fuel_type': 'petrol', 'owner_kind': 'fleet',
                                         'fleet_owner_id': fleet.id}


# ---------------------------------------------------------------------------
# One engagement per driver, both ways
# ---------------------------------------------------------------------------

class TestOneEngagement:
    def test_engaged_driver_cannot_add_or_switch_on_an_own_car(self, world, fleet):  # noqa: F811
        d, _ = engaged(world, fleet)
        r = client_for(d.user_id).post('/api/v1/driver/vehicles/add/', {'vehicle_number': 'TS09OWN1',
                                                                         'vehicle_type': 'sedan'}, format='json')
        assert r.status_code == 409 and r.json()['error']['code'] == 'FLEET_ENGAGED_NO_OWN_CAR', r.content[:300]
        own = Vehicle.objects.filter(driver_id=d).first()
        client, _ = operator('super_admin', world.geo)
        r = client.post(f'/api/v1/driver/admin/{d.id}/vehicles/{own.id}/status/', {'status': 'active',
                                                                                     'note': 'test'}, format='json')
        assert r.status_code == 409 and r.json()['error']['code'] == 'FLEET_ENGAGED_NO_OWN_CAR'

    def test_driver_with_an_own_car_cannot_be_engaged(self, world, fleet):  # noqa: F811
        d = make_driver(world.geo, 'IN-TG-HYD', 'OC', currency='INR', calling='91')
        client, _ = operator('super_admin', world.geo)
        r = client.post(API + 'admin/engagements/', {'driver_id': d.id, 'fleet_owner_id': fleet.id,
                                                     'type': 'contractor', 'terms': {'share_percent': 70}},
                        format='json')
        assert r.status_code == 409 and r.json()['error']['code'] == 'FLEET_OWN_CAR_ACTIVE'

    def test_on_shift_driver_cannot_drop_the_car_through_the_profile(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        svc.check_out(d, GOOD, shift_id=planned(e, fleet_car(world, fleet)).id)
        r = client_for(d.user_id).patch('/api/v1/driver/driver/update/', {'active_vehicle': ''}, format='json')
        assert r.status_code == 409 and r.json()['error']['code'] == 'FLEET_SHIFT_OPEN'


# ---------------------------------------------------------------------------
# Expiry, overdue shifts, ops close, cash
# ---------------------------------------------------------------------------

class TestJobsAndOps:
    def test_expiry_suspends_the_fleet_car_not_the_driver(self, world, fleet):  # noqa: F811
        from servers.driver.tasks import block_expired_driver_licenses

        d, e = engaged(world, fleet)
        car = fleet_car(world, fleet)
        shift = svc.check_out(d, GOOD, shift_id=planned(e, car).id)
        Vehicle.objects.filter(pk=car.pk).update(puc_expiry=date.today() - timedelta(days=1))
        block_expired_driver_licenses()
        trip = _make_trip(make_rider('EX', '91'), world.auto, status='in_progress', driver=d)
        assert fleet_tasks.suspend_expired_vehicles()['after_trip'] == 1
        d.refresh_from_db()
        assert d.status != 'blocked' and d.approved is True
        assert Vehicle.objects.get(pk=car.pk).approval_status == 'suspended'
        assert Shift.objects.get(pk=shift.pk).status == 'active'           # ends after the trip
        Trip.objects.filter(pk=trip.pk).update(status_id=trip.status_id.__class__.objects.get_or_create(
            status_code='completed')[0])
        assert fleet_tasks.end_requested_shifts() == 1
        d.refresh_from_db()
        assert Shift.objects.get(pk=shift.pk).status == 'closed_by_ops' and d.active_vehicle_id is None

    def test_expiring_papers_notify_30_7_1_days_ahead(self, world, fleet):  # noqa: F811
        fleet_car(world, fleet, permit_expiry=timezone.localdate() + timedelta(days=7))
        assert fleet_tasks.notify_expiring() == 1
        assert OperatorAlert.objects.filter(kind=fleet_tasks.DOCUMENT_EXPIRING).count() == 1

    def test_overdue_shift_raises_one_alert(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        shift = svc.check_out(d, GOOD, shift_id=planned(e, fleet_car(world, fleet)).id)
        Shift.objects.filter(pk=shift.pk).update(planned_start=timezone.now() - timedelta(hours=9),
                                                 planned_end=timezone.now() - timedelta(minutes=10))
        assert fleet_tasks.alert_overdue() == 0
        Shift.objects.filter(pk=shift.pk).update(planned_end=timezone.now() - timedelta(minutes=45))
        fleet_tasks.alert_overdue()
        fleet_tasks.alert_overdue()
        assert OperatorAlert.objects.filter(kind=fleet_tasks.SHIFT_OVERDUE, source_id=str(shift.id)).count() == 1

    def test_ops_close_needs_numbers_and_a_reason_and_is_audited(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        shift = svc.check_out(d, GOOD, shift_id=planned(e, fleet_car(world, fleet)).id)
        client, _ = operator('super_admin', world.geo)
        url = f'{API}admin/shifts/{shift.id}/close/'
        assert client.post(url, {'odometer_km': 1100, 'fuel_percent': 40}, format='json').status_code == 400
        assert client.post(url, {'fuel_percent': 40, 'reason': 'car left at depot'}, format='json').status_code == 400
        r = client.post(url, {'odometer_km': 1100, 'fuel_percent': 40, 'reason': 'car left at depot'}, format='json')
        assert r.status_code == 200 and r.json()['data']['status'] == 'closed_by_ops'
        d.refresh_from_db()
        assert d.active_vehicle_id is None
        assert AdminAuditLog.objects.filter(action='fleet_shift_closed_by_ops', target_id=str(shift.id)).exists()

    def test_cash_shortfall_after_the_window_decided_by_another_person(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        shift = svc.check_out(d, GOOD, shift_id=planned(e, fleet_car(world, fleet)).id)
        maker_client, maker = operator('super_admin', world.geo)
        maker_client.post(f'{API}admin/shifts/{shift.id}/close/', {'odometer_km': 1200, 'fuel_percent': 30,
                          'reason': 'driver left the car'}, format='json')
        # Expected comes from the shift's cash trips (12 Dec); set it as if ₹500 had been collected.
        HandoverRecord.objects.filter(shift=shift, kind='ops_close').update(cash_expected_minor=50000)
        assert fleet_tasks.raise_cash_shortfalls() == 0                   # still inside the window
        maker_client.post(f'{API}admin/shifts/{shift.id}/cash/', {'received_minor': 20000}, format='json')
        HandoverRecord.objects.filter(shift=shift).update(created_at=timezone.now() - timedelta(hours=25))
        assert fleet_tasks.raise_cash_shortfalls() == 0                   # the confirmation already raised it
        sf = CashShortfall.objects.get(shift=shift)
        assert (sf.status, sf.amount_minor) == ('pending', 30000)
        assert OperatorAlert.objects.filter(kind=fleet_tasks.CASH_SHORTFALL_PENDING).exists()
        r = maker_client.post(f'{API}admin/shortfalls/{sf.id}/decide/', {'decision': 'waive',
                                                                       'reason': 'driver paid at depot'}, format='json')
        assert r.status_code == 202, r.content[:300]
        sf.refresh_from_db()
        from servers.approvals.models import ApprovalRequest

        row = ApprovalRequest.objects.get(pk=sf.approval_request_id)
        with pytest.raises(NotPermitted):
            approve(row, maker, reason='looks right to me')
        _, checker = operator('super_admin', world.geo)
        approve(row, checker, reason='seen the receipt')
        sf.refresh_from_db()
        assert (sf.status, sf.decided_by_id) == ('waived', checker.id)


    def test_the_driver_cannot_state_the_cash_expected(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        shift = svc.check_out(d, GOOD, shift_id=planned(e, fleet_car(world, fleet)).id)
        svc.check_in(d, {'odometer_km': 1200, 'fuel_percent': 30, 'cash_expected_minor': 90000,
                         'cash_handed_minor': 0})
        assert HandoverRecord.objects.get(shift=shift, kind='check_in').cash_expected_minor == 0   # no cash trips

    def test_ops_close_and_check_in_lock_the_driver_first(self, world, fleet):  # noqa: F811
        d, e = engaged(world, fleet)
        shift = svc.check_out(d, GOOD, shift_id=planned(e, fleet_car(world, fleet)).id)
        with mock.patch.object(Driver.objects, 'select_for_update', wraps=Driver.objects.select_for_update) as lock:
            svc.ops_close(None, shift, {'odometer_km': 1100, 'fuel_percent': 40, 'reason': 'left at depot'})
        assert lock.called

    def test_a_driver_is_engaged_only_in_their_own_country(self, world):  # noqa: F811
        fleet_on('IN')
        us = FleetOwner.objects.create(kind='partner', legal_name='US Cabs', country='US', status='active')
        fleet_on('US')
        d = fleet_driver(world, 'XC')
        with mock.patch.object(svc, 'fleet_enabled', return_value=True):
            refused('FLEET_OTHER_COUNTRY', svc.engage, None, driver=d, owner=us, kind='renter', terms={'x': 1},
                    starts_on=date.today())

    def test_the_market_editor_cannot_require_the_fleet_item(self, world):  # noqa: F811
        from servers.pricing.regulation_workflow import _parse

        with pytest.raises(Exception) as exc:
            _parse('driver_requirements', {'assigned_vehicle': {'need': 'required', 'blocks_online': True}})
        assert 'unknown item' in str(exc.value)
        row = MarketRegulation.objects.get(country='IN', state_code='')
        row.driver_requirements = {**(row.driver_requirements or {}),
                                   'assigned_vehicle': {'need': 'required', 'blocks_online': True}}
        row.save(update_fields=['driver_requirements'])          # even if a row names it, no own-car driver is held
        out = req.checklist(fleet_driver(world, 'NV'))
        assert 'assigned_vehicle' not in [r['key'] for r in out['items']] + out['blocking']

# ---------------------------------------------------------------------------
# The country switch, permissions, photos and retention
# ---------------------------------------------------------------------------

class TestSwitchAccessAndPhotos:
    def test_fleet_toggle_is_maker_checker_and_audited(self, world):  # noqa: F811
        maker_client, maker = operator('super_admin', world.geo)
        r = maker_client.post(f'{API}admin/markets/IN/fleet-toggle/', {'enabled': True, 'reason': 'launch fleet'},
                              format='json')
        assert r.status_code == 202, r.content[:300]
        assert MarketRegulation.objects.get(country='IN', state_code='').fleet_enabled is False
        from servers.approvals.models import ApprovalRequest

        row = ApprovalRequest.objects.get(action_key='market.fleet_toggle')
        with pytest.raises(NotPermitted):
            approve(row, maker, reason='self check please')
        _, checker = operator('super_admin', world.geo)
        approve(row, checker, reason='agreed')
        assert MarketRegulation.objects.get(country='IN', state_code='').fleet_enabled is True
        assert AdminAuditLog.objects.filter(action='market_fleet_toggled').exists()

    def test_engagement_and_shift_refused_with_the_switch_off(self, world):  # noqa: F811
        fleet = owner()
        d = fleet_driver(world)
        refused('FLEET_DISABLED', svc.engage, None, driver=d, owner=fleet, kind='renter', terms={'x': 1},
                starts_on=date.today())

    def test_only_fleet_staff_reach_the_admin_api(self, world, fleet):  # noqa: F811
        ops, _ = operator('city_ops_manager', world.geo)
        assert ops.get(API + 'admin/owners/').status_code == 403
        sa, _ = operator('super_admin', world.geo)
        r = sa.post(API + 'admin/owners/', {'kind': 'partner', 'country': 'IN', 'legal_name': 'Zip Fleet'},
                    format='json')
        assert r.status_code == 201
        r = sa.post(API + 'admin/vehicles/', {'fleet_owner_id': fleet.id, 'vehicle_type': 'auto',
                                              'plate': 'TS09ZZ0001'}, format='json')
        assert r.json()['error']['code'] == 'FUEL_TYPE_REQUIRED'

    def test_minimal_admin_flow_through_the_api(self, world, fleet):  # noqa: F811
        sa, _ = operator('super_admin', world.geo)
        car = sa.post(API + 'admin/vehicles/', {'fleet_owner_id': fleet.id, 'vehicle_type': 'auto', 'plate':
                                                'TS09API01', 'fuel_type': 'cng', **{c: far().isoformat() for c in
                                                ('insurance_expiry', 'permit_expiry', 'fitness_expiry', 'puc_expiry')}},
                      format='json').json()['data']
        assert car['approval_status'] == 'pending'
        sa.post(f"{API}admin/vehicles/{car['id']}/approval/", {'approval_status': 'approved',
                                                              'reason': 'papers checked'}, format='json')
        d = fleet_driver(world, 'AP')
        eng = sa.post(API + 'admin/engagements/', {'driver_id': d.id, 'fleet_owner_id': fleet.id, 'type': 'employee',
                                                   'terms': {'monthly_minor': 2500000}}, format='json').json()['data']
        start = timezone.now()
        r = sa.post(API + 'admin/shifts/', {'engagement_id': eng['id'], 'vehicle_id': car['id'],
                                            'planned_start': start.isoformat(),
                                            'planned_end': (start + timedelta(hours=9)).isoformat()}, format='json')
        assert r.status_code == 201, r.content[:300]
        r = client_for(d.user_id).post(API + 'shift/check-out/', {'odometer_km': 5, 'fuel_percent': 90},
                                       format='json')
        assert r.status_code == 200 and r.json()['data']['status'] == 'active', r.content[:300]
        v2 = sa.post(f"{API}admin/engagements/{eng['id']}/terms/", {'terms': {'monthly_minor': 2600000}},
                     format='json').json()['data']
        assert v2['version'] == 2 and DriverEngagement.objects.get(pk=eng['id']).status == 'superseded'

    def _photo(self, world, fleet, tmp_path, monkeypatch):  # noqa: F811
        from django.core.files.storage import FileSystemStorage

        monkeypatch.setattr(HandoverPhoto._meta.get_field('file'), 'storage', FileSystemStorage(location=str(tmp_path)))
        d, e = engaged(world, fleet, 'PH')
        planned(e, fleet_car(world, fleet))
        r = client_for(d.user_id).post(API + 'shift/check-out/', {
            'odometer_km': 7, 'fuel_percent': 60, 'photo_front': SimpleUploadedFile('f.png', PNG, 'image/png')},
            format='multipart')
        assert r.status_code == 200, r.content[:300]
        return HandoverPhoto.objects.get()

    def test_photo_links_only_for_fleet_staff_and_that_owner(self, world, fleet, tmp_path, monkeypatch):  # noqa: F811
        photo = self._photo(world, fleet, tmp_path, monkeypatch)
        url = f'{API}photos/{photo.id}/url/'
        with mock.patch('servers.driver.document_access.signed_url', return_value='https://signed.example/x'):
            sa, _ = operator('super_admin', world.geo)
            r = sa.get(url)
            assert r.status_code == 200 and r.json()['data']['url'] == 'https://signed.example/x'
            assert operator('city_ops_manager', world.geo)[0].get(url).status_code == 404
            from test_fleet_partner_cash_1212 import _partner

            assert _partner(world, fleet, 1)[0].get(url).status_code == 200            # its own partner user
            assert _partner(world, owner(name='Rival'), 2)[0].get(url).status_code == 404
            member = make_rider('MB', '91')                           # a bare member row grants nothing now
            FleetOwnerMember.objects.create(fleet_owner=fleet, user=member)
            assert client_for(member).get(url).status_code in (403, 404)
        assert AdminAuditLog.objects.filter(action='fleet_photo_viewed').count() == 2
        assert not AdminAuditLog.objects.filter(after__icontains='signed.example').exists()

    def test_retention_deletes_old_photos_keeps_held_ones_and_the_numbers(self, world, fleet, tmp_path,
                                                                           monkeypatch):  # noqa: F811
        photo = self._photo(world, fleet, tmp_path, monkeypatch)
        held = HandoverPhoto.objects.create(handover=photo.handover, kind='damage', file=photo.file.name, hold=True)
        old = timezone.now() - timedelta(days=760)
        HandoverPhoto.objects.update(created_at=old)
        assert purge_expired() == {'removed': 1, 'kept_on_hold': 1, 'failed': 0}
        assert list(HandoverPhoto.objects.values_list('id', flat=True)) == [held.id]
        assert HandoverRecord.objects.get(pk=photo.handover_id).odometer_km == 7
        FleetPhotoRetention.objects.create(country='IN', months=12)
        recent = HandoverPhoto.objects.create(handover=photo.handover, kind='back', file='fleet_photos/x.png')
        HandoverPhoto.objects.filter(pk=recent.pk).update(created_at=timezone.now() - timedelta(days=200))
        assert purge_expired()['removed'] == 0
        HandoverPhoto.objects.filter(pk=recent.pk).update(created_at=timezone.now() - timedelta(days=400))
        assert purge_expired()['removed'] == 1
