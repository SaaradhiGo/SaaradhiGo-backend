"""Round 5 (22 Dec): a driver is offered only the car classes that have a fare in their country.

The add-vehicle form listed every class the platform knows, so a Hyderabad driver could
register a car as `standard`/`xl` (Boise classes) or `bike`/`mini` (no fare anywhere), and that
car could never be booked. Unknown country, or a country with no fare yet: the whole catalogue.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from servers.driver.compliance import registrable_vehicle_types
from servers.driver.models import Driver, VehicleType
from servers.pricing.models import RateCard, ServiceZone
from tests.conftest import ensure_zone_covering

pytestmark = pytest.mark.django_db

User = get_user_model()


def _types(*names):
    return {n: VehicleType.objects.get_or_create(type=n)[0] for n in names}


def _card(zone, vt, **kw):
    return RateCard.objects.create(
        zone=zone, vehicle_type=vt, base_fare=Decimal('10'), per_km_fare=Decimal('1'),
        per_min_fare=Decimal('1'), min_fare=Decimal('10'), version=1, **kw)


def _driver(phone):
    user = User.objects.create_user(phone_number=phone, role='driver')
    return Driver.objects.create(user_id=user, approved=False, status='off')


@pytest.fixture
def market():
    RateCard.objects.all().delete()
    vts = _types('auto', 'sedan', 'standard', 'xl', 'bike')
    india = ensure_zone_covering(17.24, 78.43, country='IN')
    usa = ensure_zone_covering(43.6, -116.2, country='US')
    _card(india, vts['auto'])
    _card(india, vts['sedan'])
    _card(usa, vts['standard'])
    _card(usa, vts['xl'])
    return vts, india


def test_an_indian_driver_is_offered_only_indian_priced_classes(market):
    names = [vt.type for vt in registrable_vehicle_types(_driver('+919800000901'))]
    assert set(names) == {'auto', 'sedan'}
    assert names == sorted(names, key=lambda n: VehicleType.objects.get(type=n).id)


def test_a_us_driver_is_offered_only_us_priced_classes(market):
    names = {vt.type for vt in registrable_vehicle_types(_driver('+12085550901'))}
    assert names == {'standard', 'xl'}


def test_retired_and_future_cards_do_not_count(market):
    vts, india = market
    RateCard.objects.filter(vehicle_type=vts['sedan']).update(is_active=False)
    _card(india, vts['bike'], effective_from=timezone.now() + timedelta(days=3))
    names = {vt.type for vt in registrable_vehicle_types(_driver('+919800000902'))}
    assert names == {'auto'}


def test_a_country_with_no_fare_gets_the_whole_catalogue(market):
    RateCard.objects.filter(zone__country='IN').delete()
    names = {vt.type for vt in registrable_vehicle_types(_driver('+919800000903'))}
    assert {'auto', 'sedan', 'standard', 'xl', 'bike'} <= names


def test_requirements_and_onboarding_both_use_it(market):
    driver = _driver('+919800000904')
    api = APIClient()
    api.force_authenticate(user=driver.user_id)
    req = api.get('/api/v1/driver/requirements/')
    assert req.status_code == 200, req.content
    assert set(req.json()['data']['vehicle_types']) == {'auto', 'sedan'}
    onb = api.get('/api/v1/driver/driver/onboarding/')
    assert onb.status_code == 200, onb.content
    assert {c['type'] for c in onb.json()['data']['vehicle_types']} == {'auto', 'sedan'}


def test_a_driver_with_a_home_city_is_offered_only_that_citys_classes(market):
    """22 Dec (owner): a Boise driver is never offered 'sedan', priced in another US city only."""
    from conftest import seed_admin_access
    from servers.admin_access.models import GeoNode

    seed_admin_access()
    vts, _ = market
    boise = ServiceZone.objects.get(code='TEST-COVER-US')
    austin = ServiceZone.objects.create(
        code='TEST-AUSTIN', name='Test Austin', zone_type='city', country='US', is_active=True, priority=1,
        polygon_geojson={'type': 'Polygon', 'coordinates': [[[-97.8, 30.2], [-97.6, 30.2], [-97.6, 30.4],
                                                             [-97.8, 30.4], [-97.8, 30.2]]]})
    _card(austin, vts['sedan'])
    node = GeoNode.objects.get(code='US-ID-TV')
    ServiceZone.objects.filter(pk=boise.pk).update(geo_node=node)
    driver = _driver('+12085550905')
    assert {vt.type for vt in registrable_vehicle_types(driver)} == {'standard', 'xl', 'sedan'}  # no city yet
    driver.home_city = node
    driver.save(update_fields=['home_city'])
    assert {vt.type for vt in registrable_vehicle_types(driver)} == {'standard', 'xl'}
