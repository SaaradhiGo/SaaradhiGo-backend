"""Phase 3 (11 Dec): "All countries" across deployments.

Each deployment serves its own markets' totals on a signed route (counts and money totals only), and
the console's tiles read the other deployments' totals that way. Personal data never crosses."""
import json
import time
from unittest import mock

import pytest

from servers.command_centre import federation as fed
from test_command_centre import _no_cache_no_presence, world  # noqa: F401
from test_sos_support_zones_matrix import geo, operator  # noqa: F401

pytestmark = pytest.mark.django_db

PATH = '/api/v1/command-centre/federation/totals/'
TODAY = '/api/v1/command-centre/admin/today/'
KEY = 'k' * 40
DIRECTORY = json.dumps({
    'IN': {'api_base': 'https://api.saaradhigo.com/api/v1/', 'web': 'https://www.saaradhigo.com',
           'admin': 'https://admin.saaradhigo.com'},
    'US': {'api_base': 'https://api.us.saaradhigo.com/api/v1/', 'web': 'https://www.us.saaradhigo.com',
           'admin': 'https://admin.us.saaradhigo.com'},
})


def _signed(client, path=PATH, key=KEY, ts=None):
    ts = str(ts or int(time.time()))
    return client.get(path, HTTP_X_SG_TIMESTAMP=ts, HTTP_X_SG_SIGNATURE=fed.signature(key, ts, 'GET', path))


@pytest.fixture
def keyed(settings):
    from django.core.cache import cache
    cache.clear()
    settings.FEDERATION_KEY = KEY
    settings.MARKETS_DIRECTORY = DIRECTORY
    return settings


def test_a_signed_request_gets_totals_only(client, geo, world, keyed):
    r = _signed(client)
    assert r.status_code == 200
    tiles = {t['code']: t for t in r.json()['markets']}
    assert set(tiles) == {'IN', 'US'}
    assert all(set(t) == set(fed.TILE_KEYS) for t in tiles.values())     # no city, person or trip
    body = json.dumps(r.json())
    assert 'Hyderabad' not in body and '+91' not in body and 'Rider' not in body


@pytest.mark.parametrize('case', ['unsigned', 'wrong_key', 'stale', 'no_key'])
def test_anything_but_a_fresh_signature_with_our_key_is_404(client, geo, world, keyed, case):
    if case == 'unsigned':
        r = client.get(PATH)
    elif case == 'wrong_key':
        r = _signed(client, key='x' * 40)
    elif case == 'stale':
        r = _signed(client, ts=int(time.time()) - fed.MAX_SKEW_SECONDS - 5)
    else:
        keyed.FEDERATION_KEY = ''
        r = _signed(client)
    assert r.status_code == 404


def test_a_rotated_key_still_verifies(client, geo, world, keyed):
    keyed.FEDERATION_KEY = f'{"n" * 40},{KEY}'
    assert _signed(client).status_code == 200


def test_the_signature_covers_the_query(client, geo, world, keyed):
    ts = str(int(time.time()))
    sig = fed.signature(KEY, ts, 'GET', PATH)
    r = client.get(PATH + '?date_from=2026-12-01&date_to=2026-12-11', HTTP_X_SG_TIMESTAMP=ts, HTTP_X_SG_SIGNATURE=sig)
    assert r.status_code == 404


def _remote_response(tiles):
    resp = mock.Mock(status_code=200)
    resp.json.return_value = {'markets': tiles}
    resp.raise_for_status.return_value = None
    return resp


def test_an_india_console_shows_the_us_tile_from_the_us_deployment(geo, world, keyed):
    keyed.DEPLOYMENT_MARKETS = 'IN'
    sa, _ = operator('super_admin', geo)
    us = {'code': 'US', 'name': 'United States', 'currency': 'USD', 'requests': 7, 'completed': 5,
          'completion_rate': 71, 'sos_open': 0, 'payouts_waiting': 1, 'payouts_waiting_minor': 900,
          'revenue_minor': 12345, 'live_cities': 1, 'cities': ['leak'], 'rider_phone': '+12085550111'}
    with mock.patch.object(fed.requests, 'get', return_value=_remote_response([us])) as get:
        data = sa.get(TODAY).json()['data']
    url, kwargs = get.call_args[0][0], get.call_args[1]
    assert url == 'https://api.us.saaradhigo.com/api/v1/command-centre/federation/totals/'
    assert kwargs['headers']['X-SG-Signature'] == fed.signature(
        KEY, kwargs['headers']['X-SG-Timestamp'], 'GET', '/api/v1/command-centre/federation/totals/')
    tile = next(c for c in data['countries'] if c['code'] == 'US')
    assert tile['remote'] is True and tile['admin'] == 'https://admin.us.saaradhigo.com'
    assert tile['requests'] == 7 and tile['revenue_minor'] == 12345
    assert 'cities' not in tile and 'rider_phone' not in tile
    assert all(c['country'] != 'US' for c in data['cities'])


def test_an_unreachable_deployment_is_unavailable_never_zero(geo, world, keyed):
    keyed.DEPLOYMENT_MARKETS = 'IN'
    sa, _ = operator('super_admin', geo)
    with mock.patch.object(fed.requests, 'get', side_effect=fed.requests.ConnectionError('down')):
        data = sa.get(TODAY).json()['data']
    tile = next(c for c in data['countries'] if c['code'] == 'US')
    assert tile['unavailable'] is True and 'requests' not in tile


def test_a_city_operator_never_reads_another_deployment(geo, world, keyed):
    keyed.DEPLOYMENT_MARKETS = 'IN'
    ops, _ = operator('city_ops_manager', geo)
    with mock.patch.object(fed.requests, 'get') as get:
        ops.get(TODAY)
    get.assert_not_called()


def test_qa_serves_both_markets_and_calls_nobody(geo, world, settings):
    settings.FEDERATION_KEY, settings.DEPLOYMENT_MARKETS = KEY, 'IN,US'
    sa, _ = operator('super_admin', geo)
    with mock.patch.object(fed.requests, 'get') as get:
        data = sa.get(TODAY).json()['data']
    get.assert_not_called()
    assert not any(c.get('remote') for c in data['countries'])


# Review of c1cf755.
US_TILE = {'code': 'US', 'name': 'United States', 'currency': 'USD', 'requests': 7, 'completed': 5,
           'completion_rate': 71, 'sos_open': 0, 'payouts_waiting': 3, 'payouts_waiting_minor': 900,
           'revenue_minor': 12345, 'live_cities': 1}


def test_without_finance_a_remote_tile_carries_no_payout_figures(geo, world, keyed):
    keyed.DEPLOYMENT_MARKETS = 'IN'
    with mock.patch.object(fed.requests, 'get', return_value=_remote_response([US_TILE])) as get:
        tile = fed.remote_tiles(money=False)[0]
    assert tile['revenue_minor'] is None and tile['payouts_waiting_minor'] is None
    assert tile['payouts_waiting'] == 0
    assert get.call_args[1]['allow_redirects'] is False


def test_a_down_deployment_is_asked_once_per_cache_window(geo, world, keyed):
    keyed.DEPLOYMENT_MARKETS = 'IN'
    with mock.patch.object(fed.requests, 'get', side_effect=fed.requests.ConnectionError('down')) as get:
        first, second = fed.remote_tiles(money=True), fed.remote_tiles(money=True)
    assert get.call_count == 1
    assert first[0]['unavailable'] is True and second[0]['unavailable'] is True


def test_other_methods_are_404_and_a_range_is_checked(client, geo, world, keyed):
    assert client.post(PATH).status_code == 404
    q = PATH + '?date_from=2026-12-11&date_to=2026-12-01'
    assert _signed(client, path=q).status_code == 400



# 11 Dec (Srini): an unreachable country shows only if it was last seen launched.
def test_an_unreachable_country_carries_its_last_known_live_cities(geo, world, keyed):
    from datetime import date
    keyed.DEPLOYMENT_MARKETS = 'IN'
    down = fed.requests.ConnectionError('down')
    with mock.patch.object(fed.requests, 'get', side_effect=down):
        assert fed.remote_tiles(money=True)[0]['live_cities'] is None      # never seen: not launched
    with mock.patch.object(fed.requests, 'get', return_value=_remote_response([US_TILE])):
        fed.remote_tiles(money=True, date_range=(date(2026, 12, 1), date(2026, 12, 1)))
    with mock.patch.object(fed.requests, 'get', side_effect=down):
        tile = fed.remote_tiles(money=True, date_range=(date(2026, 12, 2), date(2026, 12, 2)))[0]
    assert tile['unavailable'] is True and tile['live_cities'] == 1
