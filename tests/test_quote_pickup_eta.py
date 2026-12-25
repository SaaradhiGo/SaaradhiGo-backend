"""The fare quote says how far the nearest free driver of the class is, in minutes only."""

from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from servers.ride.pickup_eta import pickup_eta
from servers.rider.models import Rider

User = get_user_model()
pytestmark = pytest.mark.django_db

QUOTE_URL = '/api/v1/ride/estimate-fare/'
NEARBY = 'servers.ride.pickup_eta.nearby_drivers'


@pytest.fixture
def rider_client():
    user = User.objects.create_user(phone_number='+919566000077', role='rider')
    Rider.objects.create(user_id=user)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
    return client


def _quote(client):
    resp = client.post(QUOTE_URL, {
        'pickup_lat': '17.4450', 'pickup_long': '78.3800',
        'destination_lat': '17.4660', 'destination_long': '78.3800',
        'distance_km': '2.4', 'duration_min': '8', 'vehicle_type': 'sedan',
    }, format='json')
    assert resp.status_code == 200, resp.content
    body = resp.json()
    return body.get('data', body)


def test_minutes_to_the_nearest_driver_and_no_position(rider_client):
    with mock.patch(NEARBY, return_value=[['driver:7', '1450.0', (78.38, 17.44)]]) as near:
        body = _quote(rider_client)
    assert body['pickup_eta_min'] == 5  # 1.45 km at 18 km/h
    assert body['drivers_nearby'] is True
    assert near.call_args.kwargs['vehicle_type'] == 'sedan'
    assert '78.38' not in str(body) and 'driver:7' not in str(body)


def test_no_driver_nearby(rider_client):
    with mock.patch(NEARBY, return_value=[]):
        body = _quote(rider_client)
    assert body['pickup_eta_min'] is None and body['drivers_nearby'] is False


def test_a_redis_failure_never_fails_the_quote(rider_client):
    with mock.patch(NEARBY, side_effect=RuntimeError('down')):
        body = _quote(rider_client)
    assert body['drivers_nearby'] is False and body['estimated_fare']


def test_a_driver_at_the_pickup_is_one_minute_away():
    with mock.patch(NEARBY, return_value=[['driver:1', '20.0', (0, 0)]]):
        assert pickup_eta(17.4, 78.4, 'auto') == (1, True)


class _Geo:
    """Just enough of Redis: one geo index sorted by distance, honouring `count`, and heartbeats."""

    def __init__(self, members, alive):
        self.members, self.alive = members, alive

    def geosearch(self, key, count=None, **_):
        return [list(m) for m in self.members][:count]

    def exists(self, key):
        return key.rsplit(':', 1)[-1] in self.alive

    def get(self, key):
        return getattr(self, 'cache', {}).get(key)

    def zrem(self, key, member):
        self.removed = getattr(self, 'removed', []) + [(key, member)]
        return 1

    def scan_iter(self, match=None, count=None):
        return iter(['drivers:geo:bike'])


def test_a_stale_entry_in_front_does_not_hide_a_live_driver(monkeypatch):
    """Round 16: the nearest indexed bike had no heartbeat; the live one 600 m away was missed."""
    from servers import redis_client

    geo = _Geo([('driver:9', '0.0', (78.3772, 17.4435)), ('driver:7', '600.0', (78.3800, 17.4470))],
               alive={'7'})
    monkeypatch.setattr(redis_client, 'redis_client', geo)
    minutes, nearby = pickup_eta(17.4435, 78.3772, 'bike')
    assert nearby is True and minutes == 2  # 0.6 km at 18 km/h


def test_only_stale_entries_still_mean_no_driver(monkeypatch):
    from servers import redis_client

    monkeypatch.setattr(redis_client, 'redis_client', _Geo([('driver:9', '0.0', (78.3772, 17.4435))], alive=set()))
    assert pickup_eta(17.4435, 78.3772, 'bike') == (None, False)


def test_a_driver_who_switched_vehicles_is_not_offered_under_the_old_class(monkeypatch):
    """Round 16: driver 7 moved from Auto to Bike while online; the Auto index still held them."""
    from servers import redis_client

    geo = _Geo([('driver:7:auto', '600.0', (78.3800, 17.4470))], alive={'7'})
    monkeypatch.setattr(redis_client, 'redis_client', geo)
    # The cache only: a database read here was a query per driver per wave.
    monkeypatch.setattr(redis_client, 'get_driver_vehicle_type', lambda *a, **k: pytest.fail('no DB read'))
    geo.cache = {'driver:vehicle_type:7': 'bike'}
    assert pickup_eta(17.4435, 78.3772, 'auto') == (None, False)
    assert geo.removed == [('drivers:geo:auto', 'driver:7:auto')]

    geo.cache = {'driver:vehicle_type:7': 'auto'}
    assert pickup_eta(17.4435, 78.3772, 'auto') == (2, True)

    # A cache miss keeps the entry; the driver's next ping fills the cache again.
    geo.cache = {}
    assert pickup_eta(17.4435, 78.3772, 'auto') == (2, True)


def test_a_quote_without_a_class_is_a_400_not_a_500(rider_client):
    """Round 17: the release smoke found QA answering 500 when vehicle_type was left out."""
    resp = rider_client.post(QUOTE_URL, {
        'pickup_lat': '17.4450', 'pickup_long': '78.3800',
        'destination_lat': '17.4660', 'destination_long': '78.3800',
        'distance_km': '2.4', 'duration_min': '8',
    }, format='json')
    assert resp.status_code == 400
    assert resp.json()['error']['code'] == 'MISSING_FIELDS'
    assert 'vehicle_type' in resp.json()['error']['message']


def test_a_class_with_no_rate_card_is_a_400_not_a_500(rider_client, monkeypatch):
    """Round 17: Sedan in the Treasure Valley has no rate card; the quote answered 500."""
    from servers.pricing.services import PricingUnavailable

    def no_card(*args, **kwargs):
        raise PricingUnavailable('Pricing is not configured for this area yet.')

    monkeypatch.setattr('servers.ride.views.estimate_amount', no_card)
    resp = rider_client.post(QUOTE_URL, {
        'pickup_lat': '17.4450', 'pickup_long': '78.3800',
        'destination_lat': '17.4660', 'destination_long': '78.3800',
        'distance_km': '2.4', 'duration_min': '8', 'vehicle_type': 'sedan',
    }, format='json')
    assert resp.status_code == 400
    assert resp.json()['error']['code'] == 'CLASS_NOT_OFFERED'
