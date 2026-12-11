"""The dashboard's "today": per country in its own currency, per live city what needs action, and no
test trip in any figure (owner, 22 Nov, items 3 and 11)."""

import pytest

from base.test_data import real_trips
from servers.admin_access.models import GeoNode
from servers.ride.models import Trip
from test_command_centre import world  # noqa: F401 - fixture
from test_sos_support_zones_matrix import geo, operator  # noqa: F401 - fixtures

pytestmark = pytest.mark.django_db

TODAY = '/api/v1/command-centre/admin/today/'


def _live(*codes):
    GeoNode.objects.filter(code__in=codes).update(status='active')


class TestTestTripsNeverCount:
    def test_a_seed_trip_is_left_out(self, geo, world):
        trip = Trip.objects.first()
        before = real_trips(Trip.objects.all()).count()
        Trip.objects.filter(pk=trip.pk).update(is_seed=True)
        assert real_trips(Trip.objects.all()).count() == before - 1

    def test_a_test_riders_trips_are_left_out(self, geo, world):
        rider = world['rider']
        theirs = Trip.objects.filter(user_id=rider).count()
        before = real_trips(Trip.objects.all()).count()
        from servers.auth_user.models import TestAccount
        TestAccount.objects.create(user=rider)
        assert theirs and real_trips(Trip.objects.all()).count() == before - theirs

    def test_a_test_drivers_trips_are_left_out(self, geo, world):
        user = world['hyd_driver'].user_id
        theirs = Trip.objects.filter(driver_id=world['hyd_driver']).count()
        before = real_trips(Trip.objects.all()).count()
        from servers.auth_user.models import TestAccount
        TestAccount.objects.create(user=user)
        assert theirs and real_trips(Trip.objects.all()).count() == before - theirs


    def test_on_qa_with_the_setting_test_accounts_count(self, geo, world, settings):
        # 11 Dec (CTO): QA only; production refuses the setting at start-up.
        from base.test_data import figure_trips
        from servers.auth_user.models import TestAccount

        settings.QA_FIGURES_INCLUDE_TEST_ACCOUNTS, settings.IS_PRODUCTION = True, False
        rider = world['rider']
        before = figure_trips(Trip.objects.all()).count()
        TestAccount.objects.create(user=rider)
        assert figure_trips(Trip.objects.all()).count() == before
        assert real_trips(Trip.objects.all()).count() < before   # the city rule still leaves them out


class TestToday:
    def test_one_tile_per_country_in_its_own_currency(self, geo, world):
        _live('IN-TG-HYD', 'US-TX-AUS')
        sa, _ = operator('super_admin', geo)

        data = sa.get(TODAY).json()['data']

        by = {c['code']: c for c in data['countries']}
        assert by['IN']['currency'] == 'INR' and by['US']['currency'] == 'USD'
        assert 'total' not in data and 'revenue_minor' not in data  # never one figure across countries
        assert {'requests', 'completed', 'completion_rate', 'sos_open', 'payouts_waiting',
                'revenue_minor'} <= set(by['IN'])

    def test_only_live_cities_list_their_actions_with_links(self, geo, world):
        _live('IN-TG-HYD')
        GeoNode.objects.filter(code='US-TX-AUS').update(status='draft')
        sa, _ = operator('super_admin', geo)

        data = sa.get(TODAY).json()['data']

        assert [c['code'] for c in data['cities']] == ['IN-TG-HYD']
        hyd = data['cities'][0]
        keys = {a['key'] for a in hyd['actions']}
        assert {'sos', 'payouts', 'kyc', 'stuck'} <= keys
        assert all(a['link'].startswith('/ops/') and 'scope=IN-TG-HYD' in a['link'] for a in hyd['actions'])
        sos = next(a for a in hyd['actions'] if a['key'] == 'sos')
        assert sos['count'] >= 1 and data['all_clear'] is False

    def test_money_is_left_out_without_finance_read(self, geo, world):
        _live('IN-TG-HYD')
        ops, _ = operator('city_ops_manager', geo)

        data = ops.get(TODAY).json()['data']

        assert data['money'] is False
        assert all(c['revenue_minor'] is None for c in data['countries'])
        assert all(a['key'] != 'payouts' for c in data['cities'] for a in c['actions'])

    def test_a_city_role_sees_only_its_city(self, geo, world):
        _live('IN-TG-HYD', 'US-TX-AUS')
        ops, _ = operator('city_ops_manager', geo)

        data = ops.get(TODAY).json()['data']

        assert [c['code'] for c in data['countries']] == ['IN']
        assert [c['code'] for c in data['cities']] == ['IN-TG-HYD']


class TestPlaceNamesNotStateCodes:
    @pytest.mark.parametrize('address,city,expected', [
        ('Boise, ID, USA', 'Treasure Valley', 'Boise'),
        ('1910 University Dr, Boise, ID 83725, USA', 'Treasure Valley', 'Boise'),
        ('Boise State University, 1910 University Dr, Boise, ID 83725, USA', 'Treasure Valley', 'Boise'),
        ('The Village at Meridian, Meridian, ID 83646, USA', 'Treasure Valley', 'Meridian'),
        ('Road No. 3, Banjara Hills, Hyderabad, Telangana 500034, India', 'Hyderabad', 'Banjara Hills'),
        ('ID', 'Treasure Valley', None),
    ])
    def test_a_state_code_is_never_the_place(self, address, city, expected):
        from base.locality import locality

        assert locality(address, city) == expected


class TestTodayRange1123:
    """23 Nov: the dashboard's date presets ask for local days, at most 12 months."""

    def test_a_range_is_counted_and_echoed(self):
        from datetime import date

        from servers.command_centre.overview import window_bounds
        from zoneinfo import ZoneInfo
        from django.utils import timezone as tz

        now = tz.now()
        start, end = window_bounds(('range', date(2026, 11, 1), date(2026, 11, 7)), now, ZoneInfo('Asia/Kolkata'))
        assert start.isoformat().startswith('2026-10-31T18:30')
        assert end <= now
