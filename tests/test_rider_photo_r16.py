"""Round 16: the driver of a trip sees its rider's photo on the trip card, by trip, while under way."""
import pytest

from finance_world import client_for, make_rider
from servers.ride import dispatch
from servers.ride.rider_photo import rider_photo_path
from test_avatar_api_1224 import _give_photo, _no_storage_link, _streamed, _trip, store  # noqa: F401
from test_fleet_model_1211 import engaged, fleet, owner  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401

pytestmark = pytest.mark.django_db


def _url(trip):
    return f'/api/v1/ride/trips/{trip.pk}/rider-photo/'


@pytest.mark.parametrize('code', ['accepted', 'reached', 'in_progress'])
def test_the_trips_driver_sees_the_rider_while_under_way(world, fleet, store, code):  # noqa: F811
    d, _ = engaged(world, fleet, 'PA' + code[:2].upper())
    rider = _give_photo(make_rider('PA' + code[:2].upper(), '91'), store)
    trip = _trip(rider, d, code=code)
    r = client_for(d.user_id).get(_url(trip))
    _streamed(r)
    _no_storage_link(r)


@pytest.mark.parametrize('code', ['requested', 'completed', 'cancelled'])
def test_not_before_accept_nor_after_the_trip(world, fleet, store, code):  # noqa: F811
    d, _ = engaged(world, fleet, 'PB' + code[:2].upper())
    trip = _trip(_give_photo(make_rider('PB' + code[:2].upper(), '91'), store), d, code=code)
    assert client_for(d.user_id).get(_url(trip)).status_code == 404


def test_another_driver_the_rider_and_no_sign_in(world, fleet, store):  # noqa: F811
    d, _ = engaged(world, fleet, 'PC')
    other, _ = engaged(world, fleet, 'PD')
    rider = _give_photo(make_rider('PC', '91'), store)
    trip = _trip(rider, d)
    assert client_for(other.user_id).get(_url(trip)).status_code == 404
    assert client_for(rider).get(_url(trip)).status_code == 404
    from rest_framework.test import APIClient
    assert APIClient().get(_url(trip)).status_code == 401


def test_no_photo_is_404_and_no_path(world, fleet, store):  # noqa: F811
    d, _ = engaged(world, fleet, 'PE')
    trip = _trip(make_rider('PE', '91'), d)
    assert rider_photo_path(trip) is None
    assert client_for(d.user_id).get(_url(trip)).status_code == 404


def test_the_offer_carries_the_trip_path_and_no_user_id(world, fleet, store):  # noqa: F811
    d, _ = engaged(world, fleet, 'PF')
    rider = _give_photo(make_rider('PF', '91'), store)
    trip = _trip(rider, d, code='requested')
    payload = dispatch._offer_payload(trip, 'Rider', 'sedan')
    assert payload['rider_photo'].startswith(f'/api/v1/ride/trips/{trip.pk}/rider-photo/?v=')
    assert f'/users/{rider.pk}/' not in str(payload)
