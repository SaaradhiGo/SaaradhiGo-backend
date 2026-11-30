"""Launch checklist (30 Nov, Srini): two named Super Admins, and the market's real toll/fee amounts
approved, before a city goes live. A QA sample value or a waiting charge never counts."""
from datetime import date

import pytest

from servers.admin_access import readiness
from servers.pricing.trip_charge_models import TripChargeItem
from test_sos_support_zones_matrix import geo, operator  # noqa: F401 - fixtures

pytestmark = pytest.mark.django_db


def row(node, key):
    return {i['key']: i for i in readiness.city_readiness(node)}[key]


def charge(kind='airport', *, sample=False, code='rgia'):
    return TripChargeItem.objects.create(
        country='IN', code=code, version=1, kind=kind, name=code, amounts={'*': 5000}, currency='INR',
        effective_from=date(2026, 1, 1), sample=sample,
        geometry={} if kind == 'waiting' else {'type': 'Polygon', 'coordinates': [[[0, 0], [0, 0.01], [0.01, 0.01], [0, 0]]]})


class TestSecondSuperAdmin:
    def test_one_super_admin_blocks_and_two_pass(self, geo):
        node = geo['IN-TG-HYD']
        operator('super_admin', geo)
        r = row(node, 'second_super_admin')
        assert r['blocking'] and r['owner'] == 'Super Admin' and 'second one' in r['detail']
        operator('super_admin', geo)
        assert row(node, 'second_super_admin')['ok']


class TestRealAmounts:
    def test_no_amounts_block_with_where_to_enter_them(self, geo):
        r = row(geo['IN-TG-HYD'], 'trip_extras_amounts')
        assert r['blocking'] and r['href'] == '/pricing/trip-charges' and 'Never copy QA sample values' in r['detail']

    def test_a_sample_value_or_waiting_never_counts(self, geo):
        charge(sample=True)
        charge('waiting', code='waiting')
        assert row(geo['IN-TG-HYD'], 'trip_extras_amounts')['blocking']

    def test_a_real_approved_amount_passes(self, geo):
        charge()
        r = row(geo['IN-TG-HYD'], 'trip_extras_amounts')
        assert r['ok'] and '1 approved' in r['detail']

