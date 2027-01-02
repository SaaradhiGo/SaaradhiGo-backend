"""Round 22 QA-only test data commands: a Play driver tester's class switch and document expiry, and the
dedicated US fleet test driver. QA only; never touch another account."""
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from finance_world import make_driver
from servers.driver.models import Driver, Vehicle
from test_pricing_module import geo  # noqa: F401

pytestmark = pytest.mark.django_db


def _tester(geo, tag='r22t'):  # noqa: F811
    d = make_driver(geo, 'IN-TG-HYD', tag, currency='INR', calling='91')
    d.user_id.email = f'tester.{tag}@example.test'
    d.user_id.save(update_fields=['email'])
    Vehicle.objects.filter(pk=d.active_vehicle_id).update(status='active', approval_status='approved',
                                                          insurance_expiry=timezone.localdate() + timedelta(days=300))
    return d


def _run(*args):
    out = StringIO()
    call_command(*args, stdout=out)
    return out.getvalue()


def test_the_commands_refuse_outside_qa(settings, geo):  # noqa: F811
    settings.ENVIRONMENT = 'production'
    _tester(geo)
    for args in (('qa_tester_vehicle', '--country', 'IN', '--vehicle-class', 'bike'),
                 ('qa_tester_doc_expiry', '--country', 'IN'), ('qa_us_fleet_driver',)):
        with pytest.raises(CommandError):
            _run(*args)


def test_a_tester_switches_to_a_bike_and_back(settings, geo):  # noqa: F811
    settings.ENVIRONMENT, settings.IS_PRODUCTION = 'qa', False
    d = _tester(geo)
    sedan = d.active_vehicle_id
    assert 'now drives bike' in _run('qa_tester_vehicle', '--country', 'IN', '--vehicle-class', 'bike')
    d.refresh_from_db()
    bike = Vehicle.objects.get(pk=d.active_vehicle_id)
    assert bike.vehicle_type_id.type == 'bike' and bike.approval_status == 'approved' and bike.status == 'active'
    assert bike.insurance_expiry == Vehicle.objects.get(pk=sedan).insurance_expiry  # papers copied
    assert Vehicle.objects.get(pk=sedan).status == 'inactive'
    assert 'reused' in _run('qa_tester_vehicle', '--country', 'IN', '--vehicle-class', 'sedan')
    d.refresh_from_db()
    assert d.active_vehicle_id == sedan
    assert Driver.objects.count() == 1  # nobody else touched


def test_the_insurance_expiry_moves_and_restores(settings, geo):  # noqa: F811
    settings.ENVIRONMENT, settings.IS_PRODUCTION = 'qa', False
    d = _tester(geo)
    before = Vehicle.objects.get(pk=d.active_vehicle_id).insurance_expiry
    out = _run('qa_tester_doc_expiry', '--country', 'IN', '--days', '20')
    assert f'{before} -> {timezone.localdate() + timedelta(days=20)}' in out
    _run('qa_tester_doc_expiry', '--country', 'IN', '--restore', before.isoformat())
    assert Vehicle.objects.get(pk=d.active_vehicle_id).insurance_expiry == before


def test_the_us_fleet_driver_is_engaged_with_a_shift_and_reruns_cleanly(settings, geo, monkeypatch):  # noqa: F811
    from servers.fleet.models import DriverEngagement, FleetOwner, Shift
    settings.ENVIRONMENT, settings.IS_PRODUCTION = 'qa', False
    monkeypatch.setenv('QA_US_FLEET_PASSWORD', 'qa-fleet-pass-r22')
    # No object storage in tests: the placeholder upload just names the file.
    from servers.fleet.management.commands import qa_us_fleet_driver as cmd
    monkeypatch.setattr(cmd, '_placeholder', lambda obj, field, name: getattr(obj, field) or setattr(
        obj, field, f'qa/{name}-{field}.png'))
    _run('qa_us_fleet_driver')
    out = _run('qa_us_fleet_driver')  # idempotent
    print('\nFLEET', out)
    left = out.split('setup items still open: ')[1].splitlines()[0]
    # Placeholders fill every item; the assigned car clears when the driver starts the shift.
    assert left == 'Assigned car', left
    driver = Driver.objects.get(user_id__email='qa.usfleet1@saaradhigo.test')
    assert driver.user_id.check_password('qa-fleet-pass-r22')
    assert driver.user_id.email_verified_at is not None  # email sign-in needs a confirmed address
    assert FleetOwner.objects.filter(kind='saaradhigo', country='US').count() == 1
    assert DriverEngagement.objects.filter(driver=driver).count() == 1
    assert Shift.objects.filter(driver=driver).count() >= 1
    assert Vehicle.objects.filter(owner_kind='fleet', vehicle_number='R22F0001').count() == 1


def test_a_qa_email_rider_loses_the_verified_number_only_on_qa(settings):
    from django.contrib.auth import get_user_model

    from servers.auth_user.phone_identity import has_verified_phone
    User = get_user_model()
    rider = User.objects.create_user(phone_number='+919700000222', email='qa.webrider@saaradhigo.test', role='rider')
    other = User.objects.create_user(phone_number='+919700000223', email='someone@example.test', role='rider')
    settings.ENVIRONMENT = 'production'
    with pytest.raises(CommandError):
        _run('qa_email_rider_unverified', '--email', 'qa.webrider@saaradhigo.test')
    settings.ENVIRONMENT, settings.IS_PRODUCTION = 'qa', False
    with pytest.raises(CommandError):  # never a non-QA account
        _run('qa_email_rider_unverified', '--email', 'someone@example.test')
    assert 'now has no verified number' in _run('qa_email_rider_unverified', '--email', 'qa.webrider@saaradhigo.test')
    rider.refresh_from_db(); other.refresh_from_db()
    assert not has_verified_phone(rider) and has_verified_phone(other)
    assert 'already' in _run('qa_email_rider_unverified', '--email', 'qa.webrider@saaradhigo.test')
