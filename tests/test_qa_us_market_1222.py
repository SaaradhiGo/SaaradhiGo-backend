"""qa_us_market: QA only; the report names what keeps US drivers offline; --apply clears the two
market gates (QA TEST insurance, a $0 QA fee plan) once, and prints no personal data."""
from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from finance_world import make_driver
from servers.admin_access.models import GeoNode
from servers.driver import requirements
from servers.pricing.fee_plan_models import ACTIVE, DriverFeePlan
from servers.pricing.regulation_models import MarketRegulation

pytestmark = pytest.mark.django_db


@pytest.fixture
def us_driver(db, settings):
    from conftest import seed_admin_access

    seed_admin_access()
    settings.ENVIRONMENT = 'qa'
    settings.IS_PRODUCTION = False
    MarketRegulation.objects.update_or_create(country='US', state_code='ID', defaults={
        'platform_insurance_required': True, 'fee_plan_required': True, 'platform_insurance': None})
    DriverFeePlan.objects.filter(country='US').delete()   # QA has no US plan in force (the gate)
    geo = {n.code: n for n in GeoNode.objects.all()}
    return make_driver(geo, 'US-ID-TV', 'US1', currency='USD', calling='1')


def _run(*args):
    buf = StringIO()
    call_command('qa_us_market', *args, stdout=buf)
    return buf.getvalue()


def test_refused_outside_qa(us_driver, settings):
    settings.ENVIRONMENT = 'production'
    with pytest.raises(CommandError):
        _run('--apply')
    assert not DriverFeePlan.objects.filter(country='US').exists()


def test_report_names_both_gates_and_no_personal_data(us_driver):
    text = _run()
    assert f'driver {us_driver.id} ' in text
    assert 'Platform insurance is not set up' in text and 'driver fee plan' in text
    assert us_driver.user_id.phone_number not in text and '@' not in text


def test_apply_clears_the_market_gates_once(us_driver):
    assert len(requirements.market_gates_unmet(us_driver)) == 2
    first = _run('--apply')
    assert 'applied insurance, fee_plan' in first
    assert requirements.market_gates_unmet(us_driver) == []
    plan = DriverFeePlan.objects.get(country='US', scope_code='US-ID-TV')
    assert plan.status == ACTIVE and plan.amounts == {'*': {'per_trip_fee_minor': 0}}
    assert 'QA TEST' in plan.note
    ins = MarketRegulation.objects.get(country='US', state_code='ID').platform_insurance
    assert 'not a real policy' in ins['insurer']
    assert 'applied nothing' in _run('--apply')
    assert DriverFeePlan.objects.filter(country='US').count() == 1


def test_apply_moves_a_tester_sedan_to_a_class_with_treasure_valley_fares(us_driver):
    from servers.driver.models import Vehicle, VehicleType
    from servers.pricing.models import RateCard, ServiceZone

    zone = ServiceZone.objects.get(code='US-ID-TV')
    if not RateCard.objects.filter(zone=zone, is_active=True).exists():  # as on QA: standard and xl only
        from decimal import Decimal

        from test_pricing_module import LONG_AGO
        for vt in ('standard', 'xl'):
            RateCard.objects.create(zone=zone, vehicle_type=VehicleType.objects.get_or_create(type=vt)[0],
                                    effective_from=LONG_AGO, base_fare=Decimal('3'), per_km_fare=Decimal('1'),
                                    per_min_fare=Decimal('0.2'), min_fare=Decimal('6'))
    classes = set(RateCard.objects.filter(zone=zone, is_active=True).values_list('vehicle_type__type', flat=True))
    assert 'standard' in classes and 'sedan' not in classes, classes
    sedan, _ = VehicleType.objects.get_or_create(type='sedan')
    user = us_driver.user_id
    user.email = 'tester.driver.us1@saaradhigo.test'
    user.save(update_fields=['email'])
    vehicle = Vehicle.objects.filter(driver_id=us_driver).first()
    if vehicle is None:
        vehicle = Vehicle.objects.create(driver_id=us_driver, vehicle_type_id=sedan, vehicle_number='2TQA001',
                                         doors=4, year=2020)
    Vehicle.objects.filter(pk=vehicle.pk).update(vehicle_type_id=sedan)
    us_driver.active_vehicle = vehicle
    us_driver.save(update_fields=['active_vehicle'])
    assert f'driver {us_driver.id} vehicle sedan->standard' in _run('--apply')
    vehicle.refresh_from_db()
    assert vehicle.vehicle_type_id.type == 'standard'
    assert 'sedan->standard' not in _run('--apply')
