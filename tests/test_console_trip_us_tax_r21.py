"""Round 21: the console trip Money tab names a US trip's sales tax and regulatory fee.

It read "Tax $0.00 (GST stub)" on a US trip whose charge held tax and the per-trip fee. The split is
the settlement one (servers.pricing.promo_tax.settlement_split); India keeps its GST line only.
TEST-ONLY NUMBERS: 8.25 percent tax, 0.50 fee (the worked example in test_rulings_2759.py).
"""

from decimal import Decimal as D

import pytest

from servers.ride.admin_trips import _fare_minor
from test_operator_end_us_tax import us, us_started  # noqa: F401 - fixtures and helpers
from test_rulings_2759 import us825, us_trip  # noqa: F401
from test_sos_support_zones_matrix import geo, operator  # noqa: F401 - fixtures
from test_stale_started_release import card, started  # noqa: F401
from test_stale_trip_actions import world  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db


def test_us_trip_money_names_tax_and_fee(us825):  # noqa: F811
    from servers.ride.models import Trip, TripStatus

    trip = us_trip(us825, fare=2215)
    Trip.objects.filter(pk=trip.pk).update(status_id=TripStatus.objects.get_or_create(status_code='completed')[0])
    trip.refresh_from_db()
    money = _fare_minor(trip)
    assert money['charged_minor'] == 2215
    assert (money['pretax_minor'], money['sales_tax_minor'], money['regulatory_fee_minor']) == (
        2000, 165, 50)
    assert money['pretax_minor'] + money['sales_tax_minor'] + money['regulatory_fee_minor'] == 2215


def test_india_trip_has_no_us_tax_lines(world):  # noqa: F811
    trip = world['ghost']('in_progress')
    money = _fare_minor(trip)
    assert money['sales_tax_minor'] is None
    assert money['regulatory_fee_minor'] is None
    assert money['pretax_minor'] is None
    assert money['tax_stub'] is True


class _FakeRedis:
    def __init__(self):
        self.d = {}

    def incr(self, k):
        self.d[k] = self.d.get(k, 0) + 1
        return self.d[k]

    def expire(self, k, s):
        return True


def test_maps_search_typing_does_not_use_up_the_fare_estimate(monkeypatch):
    """Round 21 (US run): one maps counter per rider let search typing block directions (booking)."""
    from servers import redis_client as rc

    monkeypatch.setattr(rc, 'redis_client', _FakeRedis())
    for _ in range(300):
        assert rc.check_maps_rate_limit(7, limit=300, kind='search')
    assert not rc.check_maps_rate_limit(7, limit=300, kind='search')
    assert rc.check_maps_rate_limit(7, limit=200, kind='directions')
    assert rc.check_maps_rate_limit(7, limit=200, kind='details')


def test_the_rider_is_told_the_drivers_reason_code_only(world):  # noqa: F811
    """Round 21: the rider app says why the driver cancelled; the driver's own note stays private."""
    from servers.ride.serializers import TripListSerializer

    trip = world['ghost']()
    trip.cancelled_by = 'driver'
    for stored, shown in (('vehicle_issue: flat tyre near the mall', 'vehicle_issue'), ('no_show', 'no_show'),
                          ('safety: felt unsafe', None), ('other: anything', None), ('personal', 'personal')):
        trip.cancellation_reason = stored
        trip.save(update_fields=['cancelled_by', 'cancellation_reason'])
        assert TripListSerializer(trip).data['cancellation_reason'] == shown


def test_the_driver_cancel_push_never_promises_another_driver():
    from unittest import mock

    from servers.notifications.ride_copy import ride_copy

    title, message = ride_copy('driver_canceled_rider', mock.Mock(phone_number='+15550100000'), ref='TV-1')
    assert 'another driver' not in message and 'Reason' not in message


@pytest.mark.parametrize('stored', [False, True])
def test_us_waiting_is_the_drivers_never_sales_tax(us825, stored):  # noqa: F811
    """Round 21 (Opus review): waiting is added to the final fare at completion, untaxed. The split
    took it as tax (gross - stored pretax - fee), so the driver lost it on a taxed US trip."""
    from servers.driver.utils import settlement_amounts
    from servers.ride.models import FarePricing, Trip

    trip = us_trip(us825, fare=2215)                         # 20.00 + 8.25% 1.65 + 0.50 fee
    if stored:
        FarePricing.objects.create(
            trip_id=trip, base_fare=D('5.00'), distance_fare=D('10.00'), time_fare=D('5.00'),
            surge_multiplier=D('1.00'), total_fare=D('22.15'),
            pretax_fare_minor=2_000, tax_minor=165, per_trip_fee_minor=50)
    Trip.objects.filter(pk=trip.pk).update(final_fare_minor=2215 + 160, waiting_minor=160, waiting_minutes=4)
    trip = Trip.objects.get(pk=trip.pk)
    money = settlement_amounts(trip)
    assert (money['gross_minor'], money['tax_minor'], money['fee_minor']) == (2160, 165, 50)


def test_the_us_receipt_tax_leaves_the_waiting_out(us825):  # noqa: F811
    """Round 21 (Opus review): the receipt worked tax out on a total holding the untaxed waiting."""
    from servers.ride.models import Trip
    from servers.ride.receipts import _tax_basis

    trip = us_trip(us825, fare=2215)
    Trip.objects.filter(pk=trip.pk).update(final_fare_minor=2215 + 160, waiting_minor=160, waiting_minutes=4)
    trip = Trip.objects.get(pk=trip.pk)
    assert _tax_basis(trip, D('23.75')) == D('22.15')
