"""USA drivers pick make and model for the standard and xl classes (23 Dec).

The US catalogue is keyed by body style (sedan, hatchback, suv), so standard and xl drivers used to
see an empty list with only "Other". Now standard offers any car or SUV and xl only SUVs, from
Srini's 23 makes in his order. India is unchanged.
"""
import pytest

from servers.driver.models import Vehicle, VehicleCatalogueEntry
from servers.driver.vehicle_rules import US_MAKES
from test_driver_requirements import API, client_for, get, new_driver
from test_pricing_module import geo, world  # noqa: F401

pytestmark = [pytest.mark.django_db]


def _us(world):  # noqa: F811
    return client_for(new_driver(world, calling='1', node='US-TX-AUS').user_id)


def test_us_standard_lists_the_23_makes_in_order(world):  # noqa: F811
    cat = get(_us(world), 'vehicle-catalogue/?type=standard')
    assert [m['make'] for m in cat['makes']] == list(US_MAKES)
    toyota = next(m for m in cat['makes'] if m['make'] == 'Toyota')['models']
    names = [m['model'] for m in toyota]
    assert 'Camry' in names and len(names) == len(set(names))  # one row per model


def test_us_xl_lists_only_suv_models(world):  # noqa: F811
    cat = get(_us(world), 'vehicle-catalogue/?type=xl')
    ids = [m['id'] for mk in cat['makes'] for m in mk['models']]
    assert ids and set(VehicleCatalogueEntry.objects.filter(pk__in=ids).values_list('vehicle_type', flat=True)) == {'suv'}
    assert [m['make'] for m in cat['makes']] == [m for m in US_MAKES if m in {mk['make'] for mk in cat['makes']}]


def test_us_standard_vehicle_saves_from_the_list(world):  # noqa: F811
    client = _us(world)
    cat = get(client, 'vehicle-catalogue/?type=standard')
    camry = next(m for mk in cat['makes'] if mk['make'] == 'Toyota' for m in mk['models'] if m['model'] == 'Camry')
    r = client.post(API + 'vehicles/add/', {'vehicle_type': 'standard', 'catalogue_entry': camry['id'], 'year': 2021,
                                            'color': 'Silver', 'vehicle_number': '2BX4417'}, format='json')
    assert r.status_code == 201, r.content[:300]
    v = Vehicle.objects.get(pk=r.json()['data']['id'])
    assert (v.brand, v.model, v.custom_make_model) == ('Toyota', 'Camry', False)


def test_india_list_is_unchanged(world):  # noqa: F811
    cat = get(client_for(new_driver(world).user_id), 'vehicle-catalogue/?type=sedan')
    makes = [m['make'] for m in cat['makes']]
    assert 'Maruti Suzuki' in makes and makes == sorted(makes)
