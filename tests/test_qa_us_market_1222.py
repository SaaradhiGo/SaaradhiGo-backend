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
