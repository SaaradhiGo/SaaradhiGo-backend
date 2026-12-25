"""Phase 3 (11 Dec): each deployment serves its own markets (DEPLOYMENT_MARKETS).

Another market's cities, zones, riders, drivers and trips are refused with the host that serves them,
a deploy fails when the database already holds such rows, and markets.json lists every market's
hosts without personal data."""
import json

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from base import deployment_markets as dm
from finance_world import make_driver, make_rider, make_trip, zone
from servers.admin_access.models import CITY, DRAFT, GeoNode
from django.contrib.auth import get_user_model
from test_pricing_module import geo, world  # noqa: F401

pytestmark = pytest.mark.django_db

DIRECTORY = json.dumps({
    'IN': {'api_base': 'https://api.saaradhigo.com/api/v1/', 'web': 'https://www.saaradhigo.com',
           'admin': 'https://admin.saaradhigo.com'},
    'US': {'api_base': 'https://api.us.saaradhigo.com/api/v1/', 'web': 'https://www.us.saaradhigo.com',
           'admin': 'https://admin.us.saaradhigo.com'},
})


@pytest.fixture
def india_only(settings):
    settings.DEPLOYMENT_MARKETS = 'IN'
    settings.MARKETS_DIRECTORY = DIRECTORY
    return settings


def test_the_setting_is_parsed_and_a_typo_is_refused():
    assert dm.parse(' in, US ,in') == ('IN', 'US')
    assert dm.parse('') == ()
    with pytest.raises(ValueError):
        dm.parse('IN,UK')


def test_unset_means_every_market(settings):
    settings.DEPLOYMENT_MARKETS = ''
    assert dm.markets() == ('IN', 'US') and dm.serves('US')


def test_a_city_of_another_market_is_refused_naming_its_host(geo, india_only):
    with pytest.raises(dm.MarketNotServed) as exc:
        GeoNode.objects.create(kind=CITY, code='US-ID-NMP', name='Nampa', parent=geo['US-ID'], status=DRAFT)
    assert 'United States' in str(exc.value.detail) and 'https://www.us.saaradhigo.com' in str(exc.value.detail)
    GeoNode.objects.create(kind=CITY, code='IN-TG-KMM', name='Khammam', parent=geo['IN-TG'], status=DRAFT)


def test_a_zone_rider_driver_and_trip_of_another_market_are_refused(world, settings):
    us_driver = make_driver(world.geo, 'US-TX-AUS', 'a', currency='USD', calling='1')
    us_rider = make_rider('a', '1')
    settings.DEPLOYMENT_MARKETS = 'IN'
    with pytest.raises(dm.MarketNotServed):
        make_rider('b', '1')
    with pytest.raises(dm.MarketNotServed):
        zone('US-TX-DAL', world.geo['US-TX'], country='US', state_code='TX', timezone_name='America/Chicago')
    with pytest.raises(dm.MarketNotServed):
        make_trip(world.aus, us_rider, us_driver, fare='20.00')
    # India is served; a staff account is not market data, whatever its number.
    make_rider('c', '91')
    get_user_model().objects.create_user(phone_number='+12085550999', username='ops-us', role='admin')


def test_otp_for_another_market_is_refused_before_any_sms(client, india_only):
    with pytest.MonkeyPatch.context() as mp:
        sent = []
        mp.setattr('integrations.sms.direct.production_sms_missing', lambda *_: sent.append(1) or False)
        r = client.post('/api/v1/auth/otp/', {'phone_number': '+12085550111', 'role': 'rider'},
                        content_type='application/json')
    assert r.status_code == 403
    assert r.json()['error']['code'] == 'MARKET_NOT_SERVED'
    assert 'https://www.us.saaradhigo.com' in r.json()['error']['message']
    assert not sent


def test_the_start_up_check_fails_on_another_markets_rows_with_counts_only(world, settings, capsys):
    us_driver = make_driver(world.geo, 'US-TX-AUS', 'd', currency='USD', calling='1')
    make_trip(world.aus, make_rider('d', '1'), us_driver, fare='20.00')
    call_command('check_deployment_markets')                    # IN,US: nothing foreign
    settings.DEPLOYMENT_MARKETS = 'IN'
    with pytest.raises(CommandError) as exc:
        call_command('check_deployment_markets')
    text = str(exc.value)
    assert 'US:' in text and 'trips' in text and 'riders_and_drivers' in text
    assert us_driver.user_id.phone_number not in text and 'Reddy' not in text
    settings.DEPLOYMENT_MARKETS = 'IN,US'
    call_command('check_deployment_markets')


def test_an_india_deployment_seeds_no_us_places(geo, settings):
    from servers.admin_access.management.commands.seed_admin_access import Command

    settings.DEPLOYMENT_MARKETS = 'IN'
    before = GeoNode.objects.filter(path__startswith='GLOBAL/US/').count()
    nodes = Command()._seed_geo()
    assert not [code for code in nodes if code.startswith('US')]
    assert GeoNode.objects.filter(path__startswith='GLOBAL/US/').count() == before


@pytest.mark.parametrize('path', ['/markets.json', '/api/v1/markets/'])
def test_markets_json_lists_every_market_without_personal_data(client, settings, path):
    settings.DEPLOYMENT_MARKETS = 'IN'
    settings.MARKETS_DIRECTORY = DIRECTORY
    r = client.get(path)
    assert r.status_code == 200 and 'max-age' in r['Cache-Control']
    body = r.json()
    by = {m['code']: m for m in body['markets']}
    assert by['IN']['served_here'] is True and by['US']['served_here'] is False
    assert by['US']['api_base'] == 'https://api.us.saaradhigo.com/api/v1/'
    assert set(by['IN']) == {'code', 'name', 'calling_code', 'currency', 'served_here', 'api_base', 'web', 'admin'}


def test_qa_serves_both_markets_from_one_host(settings):
    settings.MARKETS_DIRECTORY, settings.ENVIRONMENT, settings.IS_PRODUCTION = '', 'qa', False
    hosts = {m['api_base'] for m in dm.markets_document()['markets']}
    assert hosts == {'https://api.qa.saaradhigo.com/api/v1/'}


def test_exotel_defaults_to_the_mumbai_cluster():
    from django.conf import settings
    assert settings.EXOTEL_SUBDOMAIN == 'api.in.exotel.com'


def test_a_number_of_an_unsupported_country_is_refused_when_markets_are_set(settings, client):
    settings.DEPLOYMENT_MARKETS = 'IN'
    with pytest.raises(dm.MarketNotServed):
        dm.require_phone('+447911123456')
    dm.require_phone('email-abc123')          # email sign-up placeholder, not a number
    r = client.post('/api/v1/auth/otp/', {'phone_number': '+447911123456', 'role': 'rider'},
                    content_type='application/json')
    assert r.status_code == 403 and r.json()['error']['code'] == 'MARKET_NOT_SERVED'
    settings.DEPLOYMENT_MARKETS = ''
    dm.require_phone('+447911123456')          # unset: today's behaviour


def test_codes_are_normalised(settings):
    settings.DEPLOYMENT_MARKETS = 'IN'
    assert dm.serves('in') and dm.serves(' IN ') and not dm.serves('us') and not dm.serves('')


def test_a_production_deploy_serving_india_refuses_the_singapore_exotel_cluster(settings):
    settings.IS_PRODUCTION, settings.DEPLOYMENT_MARKETS = True, 'IN'
    settings.EXOTEL_API_KEY, settings.EXOTEL_SUBDOMAIN = 'k', 'api.exotel.com'
    with pytest.raises(CommandError, match='api.in.exotel.com'):
        call_command('check_deployment_markets')


@pytest.mark.parametrize('raw', ['not json', '{"IN": {"api_base": "x"}}', '{"UK": {"api_base": "https://a", "web": "https://b", "admin": "https://c"}}',
                                 '{"IN": {"api_base": "http://a", "web": "https://b", "admin": "https://c"}}'])
def test_a_malformed_directory_is_refused(raw):
    with pytest.raises(ValueError):
        dm.validate_directory(raw)
