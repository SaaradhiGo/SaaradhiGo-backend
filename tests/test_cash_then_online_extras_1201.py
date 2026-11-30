"""A cash trip later paid online (1 Dec): the new settlement version keeps the tolls, fees and permit
figures, the driver gets the gate tolls back as their own line, and the report reconciles."""
from datetime import timedelta

import pytest

from finance_world import settle
from test_pricing_module import geo, world  # noqa: F401
from test_trip_charges_step3_1129 import ORR, _trip
from test_trip_charges_step4_1130 import DAY, NOON, PERMIT, _difference, _row

pytestmark = pytest.mark.django_db


def _balance(trip):
    from servers.rider.models import Wallet, get_wallet

    return get_wallet(trip.driver_id.user_id, Wallet.SCOPE_DRIVER).balance_minor


def _pay_online(trip, when=None):
    from servers.driver.utils import settle_paid_by_platform
    from servers.rider.models import WalletTransaction

    trip.payment_method = 'online'
    trip.save(update_fields=['payment_method'])
    before = set(WalletTransaction.objects.filter(reference_id=f'TRIP_{trip.id}').values_list('id', flat=True))
    settle_paid_by_platform(trip, trip.final_fare_minor)
    if when:
        from servers.payments.models import TripSettlement

        WalletTransaction.objects.filter(reference_id=f'TRIP_{trip.id}').exclude(id__in=before).update(created_at=when)
        TripSettlement.objects.filter(trip=trip, version__gt=1).update(created_at=when)


class TestSettlement:
    def test_the_new_version_keeps_the_extras_and_pays_the_tolls_back(self, world):
        from servers.payments.models import TripSettlement
        from servers.rider.models import WalletTransaction

        trip = _trip(world, 'co1', method='cash', extras=[ORR, PERMIT])
        settle(trip)
        _pay_online(trip)
        v1, v2 = TripSettlement.objects.filter(trip=trip).order_by('version')
        assert (v2.version, v2.payment_method) == (2, 'online')
        assert (v2.extras_paid_back_minor, v2.extras_remit_minor) == (4200, 30000)
        assert (v2.extras_paid_back_minor, v2.extras_remit_minor) == (v1.extras_paid_back_minor, v1.extras_remit_minor)
        lines = {t.purpose: t.amount_minor for t in WalletTransaction.objects.filter(
            reference_id=f'TRIP_{trip.id}', txn_type='credit')}
        assert lines['trip_extras_paid_back'] == 4200
        assert lines['fare_collected_by_platform'] == trip.final_fare_minor - 4200

    def test_the_driver_ends_where_an_online_trip_ends(self, world):
        cash = _trip(world, 'co2', method='cash', extras=[ORR, PERMIT])
        settle(cash)
        _pay_online(cash)
        online = _trip(world, 'co3', method='online', extras=[ORR, PERMIT])
        settle(online)
        assert _balance(cash) == _balance(online)

    def test_a_repeat_payment_writes_nothing(self, world):
        from servers.payments.models import TripSettlement

        trip = _trip(world, 'co4', method='cash', extras=[ORR])
        settle(trip)
        _pay_online(trip)
        balance = _balance(trip)
        _pay_online(trip)
        assert _balance(trip) == balance
        assert TripSettlement.objects.filter(trip=trip).count() == 2


class TestReport:
    def test_each_day_reconciles_and_the_trip_counts_once(self, world):
        trip = _trip(world, 'co5', method='cash', extras=[ORR, PERMIT])
        settle(trip)
        from servers.payments.models import TripSettlement
        from servers.ride.models import Trip
        from servers.rider.models import WalletTransaction

        Trip.objects.filter(pk=trip.pk).update(completed_at=NOON)
        TripSettlement.objects.filter(trip=trip).update(settled_at=NOON)
        WalletTransaction.objects.filter(reference_id=f'TRIP_{trip.id}').update(created_at=NOON)
        _pay_online(trip, when=NOON + timedelta(days=1))

        first = _row(world)
        assert (first.trips_with_extras, first.paid_back_with_trip_minor, first.remitted_minor) == (1, 4200, 30000)
        assert first.remitted_cash_expected_minor == first.ledger_remit_minor == 30000
        assert first.paid_back_online_expected_minor == first.ledger_paid_back_minor == 0
        assert _difference(first) == 0

        second = _row(world, DAY + timedelta(days=1))
        assert second.paid_back_with_trip_minor == second.remitted_minor == 0
        assert second.paid_back_online_expected_minor == second.ledger_paid_back_minor == 4200
        assert _difference(second) == 0
