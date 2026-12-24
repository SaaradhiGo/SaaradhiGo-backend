"""Round 14 (24 Dec): self-registered drivers get a home city, and the queue shows applications
still signing up with their step progress.

Found on QA: an app sign-up never set `home_city`, so only Global staff saw the application, and
the approvals queue listed only drivers with a licence uploaded.
"""
from io import StringIO

import pytest
from django.core.management import call_command

from finance_world import client_for, operator
from servers.admin_audit.models import AdminAuditLog
from servers.driver import home_city
from servers.driver.models import Driver, DriverAddress
from test_driver_requirements import new_driver
from test_pricing_module import geo, world  # noqa: F401

pytestmark = pytest.mark.django_db

API = '/api/v1/driver/'
QUEUE = '/api/v1/driver/admin/kyc-queue/'
HYD_ADDRESS = {'line1': '1 Road', 'city': 'hyderabad ', 'state_code': 'TG', 'postal_code': '500034'}


def unplaced(world):  # noqa: F811
    d = new_driver(world)
    Driver.objects.filter(pk=d.pk).update(home_city=None)
    return Driver.objects.get(pk=d.pk)


def audit_rows(driver):
    return AdminAuditLog.objects.filter(action=home_city.ASSIGNED_ACTION, target_id=str(driver.pk))


class TestAssignment:
    def test_saving_the_address_places_the_driver_in_that_city(self, world):  # noqa: F811
        driver = unplaced(world)
        r = client_for(driver.user_id).patch(API + 'personal/', {'address': HYD_ADDRESS}, format='json')
        assert r.status_code == 200, r.content[:300]
        driver.refresh_from_db()
        assert driver.home_city == world.geo['IN-TG-HYD']
        row = audit_rows(driver).get()
        assert row.before == {'home_city_id': None}
        assert row.after['home_city_code'] == 'IN-TG-HYD' and row.after['source'] == 'address'

    def test_a_home_city_already_set_is_never_changed(self, world):  # noqa: F811
        driver = unplaced(world)
        Driver.objects.filter(pk=driver.pk).update(home_city=world.geo['IN-AP-VJA'])
        client_for(driver.user_id).patch(API + 'personal/', {'address': HYD_ADDRESS}, format='json')
        driver.refresh_from_db()
        assert driver.home_city.code == 'IN-AP-VJA'
        assert not audit_rows(driver).exists()
        # Even a stale in-memory copy cannot overwrite it: the write is conditional.
        stale = Driver.objects.get(pk=driver.pk)
        stale.home_city_id = None
        assert home_city.assign(stale, world.geo['IN-TG-HYD'], 'address') is False
        assert Driver.objects.get(pk=driver.pk).home_city.code == 'IN-AP-VJA'

    def test_an_unknown_city_or_another_country_matches_nothing(self, world):  # noqa: F811
        assert home_city.city_for_address('IN', 'Atlantis') is None
        assert home_city.city_for_address('US', 'Hyderabad') is None
        assert home_city.city_for_address('IN', '') is None

    def test_a_zone_name_matches_its_city(self, world):  # noqa: F811
        world.hyd.name = 'Secunderabad'
        world.hyd.city = 'Secunderabad'
        world.hyd.save()
        assert home_city.city_for_address('IN', 'SECUNDERABAD', 'TG') == world.geo['IN-TG-HYD']

    def test_the_location_places_the_driver(self, world):  # noqa: F811
        driver = unplaced(world)
        assert home_city.learn_from_point(driver, '17.44', '78.38') is True
        assert Driver.objects.get(pk=driver.pk).home_city == world.geo['IN-TG-HYD']
        assert audit_rows(driver).get().after['source'] == 'location'

    def test_outside_every_zone_nothing_changes(self, world):  # noqa: F811
        driver = unplaced(world)
        assert home_city.learn_from_point(driver, '12.97', '77.59') is False
        assert Driver.objects.get(pk=driver.pk).home_city is None

    def test_an_audit_failure_keeps_no_assignment_and_the_save_still_works(self, world, monkeypatch):  # noqa: F811
        driver = unplaced(world)
        monkeypatch.setattr('servers.admin_audit.services.AdminAuditLog.objects.create',
                            lambda **kw: (_ for _ in ()).throw(RuntimeError('db down')))
        r = client_for(driver.user_id).patch(API + 'personal/', {'address': HYD_ADDRESS}, format='json')
        assert r.status_code == 200
        assert DriverAddress.objects.filter(driver=driver, kind='current').exists()
        assert Driver.objects.get(pk=driver.pk).home_city is None


class TestScoping:
    def test_a_city_verifier_sees_the_driver_once_placed_and_not_other_cities(self, world):  # noqa: F811
        driver = unplaced(world)
        hyd_kyc, _ = operator('kyc_verifier', world.geo, 'IN-TG-HYD')
        vja_kyc, _ = operator('kyc_verifier', world.geo, 'IN-AP-VJA')

        def seen(client):
            r = client.get(QUEUE + '?stage=signing_up')
            assert r.status_code == 200, r.content[:300]
            return driver.pk in [row['id'] for row in r.json()['data']['results']]

        assert not seen(hyd_kyc)
        client_for(driver.user_id).patch(API + 'personal/', {'address': HYD_ADDRESS}, format='json')
        assert seen(hyd_kyc)
        assert not seen(vja_kyc)


class TestBackfill:
    def test_report_writes_nothing_apply_assigns_once(self, world):  # noqa: F811
        by_address, nowhere = unplaced(world), unplaced(world)
        DriverAddress.objects.create(driver=by_address, kind='current', line1='1 Road', city='Hyderabad',
                                     state_code='TG', postal_code='500034', country='IN')
        DriverAddress.objects.create(driver=nowhere, kind='current', line1='1 Road', city='Atlantis',
                                     state_code='TG', postal_code='500034', country='IN')
        out = StringIO()
        call_command('assign_driver_home_cities', stdout=out)
        assert 'by_address=1' in out.getvalue() and 'applied=False' in out.getvalue()
        assert Driver.objects.get(pk=by_address.pk).home_city is None

        call_command('assign_driver_home_cities', '--apply', stdout=StringIO())
        assert Driver.objects.get(pk=by_address.pk).home_city == world.geo['IN-TG-HYD']
        assert Driver.objects.get(pk=nowhere.pk).home_city is None
        row = audit_rows(by_address).get()
        assert row.actor_label == 'assign_driver_home_cities'

        again = StringIO()
        call_command('assign_driver_home_cities', '--apply', stdout=again)
        assert 'by_address=0' in again.getvalue()
        assert audit_rows(by_address).count() == 1

    def test_falls_back_to_the_newest_trip_zone(self, world):  # noqa: F811
        from finance_world import make_rider, make_trip

        driver = unplaced(world)
        make_trip(world.hyd, make_rider('R14', '91'), driver, fare='100')
        assert home_city.backfill(apply=True)['by_location'] == 1
        assert Driver.objects.get(pk=driver.pk).home_city == world.geo['IN-TG-HYD']


class TestSigningUpQueue:
    def test_signing_up_lists_step_progress_and_review_does_not(self, world):  # noqa: F811
        driver = new_driver(world)
        rows = world.super[0].get(QUEUE + '?stage=signing_up').json()['data']['results']
        row = next(r for r in rows if r['id'] == driver.pk)
        assert row['stage'] == 'signing_up'
        steps = row['steps']
        assert steps['total'] == 6 and 0 <= steps['done'] < 6
        assert steps['current']['number'] >= 1 and steps['current']['label']
        review = world.super[0].get(QUEUE).json()['data']['results']
        assert driver.pk not in [r['id'] for r in review]

    def test_an_unknown_stage_is_refused(self, world):  # noqa: F811
        r = world.super[0].get(QUEUE + '?stage=everything')
        assert r.status_code == 400
        assert r.json()['error']['code'] == 'INVALID_FILTER'
