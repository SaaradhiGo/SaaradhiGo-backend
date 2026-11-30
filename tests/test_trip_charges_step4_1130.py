"""Trip charges step 4 (30 Nov): the tolls, fees and permits report, its ledger reconciliation, and the
two alerts (toll claims waiting over 24 h; tolls drivers claim that the fares miss)."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from finance_world import operator, settle
from servers.reports import compute
from test_pricing_module import geo, world  # noqa: F401
from test_trip_charges_step3_1129 import ORR, RGIA, _trip

pytestmark = pytest.mark.django_db

IST = ZoneInfo('Asia/Kolkata')
DAY = date(2026, 11, 20)
NOON = datetime(2026, 11, 20, 12, 0, tzinfo=IST)
PERMIT = {'code': 'trip_extra', 'item_code': 'ts-permit', 'kind': 'permit', 'label': 'Interstate permit',
          'amount_minor': 30000, 'who_pays': 'rider', 'collection': 'platform_remits'}


def _settled(world, tag, *, method, extras, when=NOON):
    """A trip completed and settled at `when` (and its ledger lines written then)."""
    from servers.payments.models import TripSettlement
    from servers.ride.models import Trip
    from servers.rider.models import WalletTransaction

    trip = _trip(world, tag, method=method, extras=extras)
    settle(trip)
    Trip.objects.filter(pk=trip.pk).update(completed_at=when)
    TripSettlement.objects.filter(trip=trip).update(settled_at=when)
    WalletTransaction.objects.filter(reference_id=f'TRIP_{trip.id}').update(created_at=when)
    return trip


def _claim(trip, amount, *, status='submitted', created=NOON, decided=None):
    from servers.driver.models import TollClaim

    claim = TollClaim.objects.create(driver=trip.driver_id, trip=trip, amount_minor=amount, currency='INR',
                                     plaza='Kokapet plaza', receipt='toll_receipts/fixture.png', status=status)
    TollClaim.objects.filter(pk=claim.pk).update(created_at=created, decided_at=decided)
    return claim


def _row(world, day=DAY, currency='INR'):
    from servers.reports.models import DailyTripExtras

    compute.rebuild_day(world.geo['IN-TG-HYD'], day)
    return DailyTripExtras.objects.filter(city=world.geo['IN-TG-HYD'], date=day, currency=currency).first()


def _difference(row):
    from servers.reports.service import _derive_trip_extras

    values = {f.name: getattr(row, f.name) for f in row._meta.fields}
    _derive_trip_extras(values, 1, True)
    return values['ledger_difference_minor']


class TestRollup:
    def test_an_online_toll_is_paid_back_with_a_ledger_line(self, world):
        _settled(world, 'r1', method='online', extras=[ORR, RGIA])
        row = _row(world)
        assert row.trips_with_extras == 1
        assert (row.tolls_minor, row.fees_minor, row.permits_minor) == (4200, 15000, 0)
        assert row.paid_back_with_trip_minor == row.paid_back_online_expected_minor == 19200
        assert row.ledger_paid_back_minor == 19200
        assert _difference(row) == 0

    def test_a_cash_toll_has_no_ledger_line_and_still_reconciles(self, world):
        _settled(world, 'r2', method='cash', extras=[ORR])
        row = _row(world)
        assert row.paid_back_with_trip_minor == 4200
        assert row.paid_back_online_expected_minor == 0 and row.ledger_paid_back_minor == 0
        assert _difference(row) == 0
        assert compute.trip_extras_reconciliation(world.geo['IN-TG-HYD'], DAY)['INR']['trips'] == []

    def test_a_missing_ledger_line_shows_as_a_difference_and_names_the_trip(self, world):
        from servers.rider.models import WalletTransaction

        _settled(world, 'r3', method='online', extras=[ORR])
        broken = _settled(world, 'r4', method='online', extras=[RGIA])
        # The paid-back line landed on another day: missing here.
        WalletTransaction.objects.filter(reference_id=f'TRIP_{broken.id}', purpose='trip_extras_paid_back').update(
            created_at=NOON + timedelta(days=3))
        row = _row(world)
        assert _difference(row) == -15000
        rec = compute.trip_extras_reconciliation(world.geo['IN-TG-HYD'], DAY)['INR']
        assert rec == {'expected': 19200, 'ledger': 4200, 'difference': -15000, 'trips': [broken.id]}

    def test_a_permit_is_remitted_from_the_cash_driver_and_not_on_an_online_trip(self, world):
        _settled(world, 'r5', method='cash', extras=[PERMIT])
        _settled(world, 'r6', method='online', extras=[PERMIT])
        row = _row(world)
        assert row.permits_minor == 60000 and row.remitted_minor == 60000
        assert row.remitted_cash_expected_minor == 30000 and row.ledger_remit_minor == 30000
        assert _difference(row) == 0

    def test_paid_and_waiting_claims(self, world):
        trip = _settled(world, 'r7', method='online', extras=[ORR])
        _claim(trip, 9000, status='paid', created=NOON - timedelta(days=1), decided=NOON)
        _claim(trip, 7000, status='submitted', created=NOON)
        # Decided the next day: still waiting at the end of this one.
        _claim(trip, 5000, status='rejected', created=NOON, decided=NOON + timedelta(days=1))
        row = _row(world)
        assert (row.claims_paid, row.claims_paid_minor, row.claims_waiting) == (1, 9000, 2)

    def test_currencies_are_kept_apart(self, world):
        from servers.driver.models import TollClaim

        trip = _settled(world, 'r8', method='online', extras=[ORR])
        usd = _claim(trip, 1200, status='paid', created=NOON, decided=NOON)
        TollClaim.objects.filter(pk=usd.pk).update(currency='USD')
        inr, dollars = _row(world), _row(world, currency='USD')
        assert inr.tolls_minor == 4200 and inr.claims_paid_minor == 0
        assert dollars.tolls_minor == 0 and dollars.claims_paid_minor == 1200

    def test_a_rebuild_replaces_the_day(self, world):
        from servers.reports.models import DailyTripExtras

        _settled(world, 'r9', method='online', extras=[ORR])
        _row(world)
        _row(world)
        assert DailyTripExtras.objects.filter(date=DAY).count() == 1


class TestReportApi:
    def _get(self, client, path='', **params):
        return client.get(f'/api/v1/reports/admin/trip_extras/{path}',
                          {'from': '2026-11-01', 'to': '2026-11-30', **params})

    def test_finance_reads_it_by_city_and_exports_it(self, world):
        _settled(world, 'a1', method='online', extras=[ORR, RGIA])
        _settled(world, 'a2', method='cash', extras=[PERMIT])
        _row(world)
        client, _ = operator('finance', world.geo, 'IN-TG-HYD')
        r = self._get(client, group_by='city')
        assert r.status_code == 200, r.content[:400]
        body = r.json()['data']
        assert body['report']['title'] == 'Tolls, fees and permits'
        total = body['totals'][0]
        assert total['currency'] == 'INR'
        assert (total['tolls_minor'], total['fees_minor'], total['permits_minor']) == (4200, 15000, 30000)
        assert total['ledger_difference_minor'] == 0
        assert {row['city'] for row in body['rows']} == {'IN-TG-HYD'}
        export = self._get(client, 'export/')
        assert export.status_code == 200 and b'ledger_difference' in export.content

    def test_a_role_without_money_access_is_refused(self, world):
        client, _ = operator('marketing', world.geo, 'IN-TG-HYD')
        assert self._get(client).status_code == 403


class TestAlerts:
    def _open(self, kind):
        from servers.command_centre.models import OperatorAlert

        return list(OperatorAlert.objects.filter(kind=kind, acknowledged_at__isnull=True))

    def test_claims_waiting_over_a_day_raise_one_alert_per_city_and_clear(self, world):
        from django.utils import timezone

        from servers.command_centre.alert_policy import describe
        from servers.driver.models import TollClaim
        from servers.pricing.trip_extras_alerts import evaluate_trip_extras_alerts

        now = timezone.now()
        trip = _trip(world, 'w1', method='online', extras=[ORR])
        old = _claim(trip, 5000, created=now - timedelta(hours=50))
        _claim(trip, 5000, created=now - timedelta(hours=30))
        _claim(trip, 5000, created=now - timedelta(hours=2))          # not yet a day
        evaluate_trip_extras_alerts(now)
        [alert] = self._open('finance.toll_claim_waiting')
        assert alert.title == '2 toll claims waiting over 24 h (oldest 2 days)'
        assert alert.city.code == 'IN-TG-HYD' and alert.severity == 'warning'
        words = describe(alert, now)
        assert words['owner'] == 'Finance'
        assert words['next_step'] == {'text': 'Review the oldest toll claim',
                                      'link': '/finance/toll-claims?scope=IN-TG-HYD'}
        evaluate_trip_extras_alerts(now)
        assert len(self._open('finance.toll_claim_waiting')) == 1

        TollClaim.objects.filter(pk=old.pk).update(status='paid', decided_at=now)
        evaluate_trip_extras_alerts(now)
        [alert] = self._open('finance.toll_claim_waiting')
        assert alert.title == '1 toll claim waiting over 24 h (oldest 30 h)'

        TollClaim.objects.filter(status='submitted').update(status='rejected', decided_at=now)
        evaluate_trip_extras_alerts(now)
        assert self._open('finance.toll_claim_waiting') == []

    def test_toll_drift_raises_when_claims_reach_a_tenth_of_tolls_charged_and_clears(self, world):
        from django.utils import timezone

        from servers.command_centre.alert_policy import describe
        from servers.driver.models import TollClaim
        from servers.pricing.trip_extras_alerts import evaluate_trip_extras_alerts

        now = timezone.now()
        trip = _settled(world, 'd1', method='online', extras=[ORR], when=now - timedelta(days=1))
        for _ in range(2):
            _claim(trip, 1000, status='paid', created=now - timedelta(hours=5), decided=now)
        evaluate_trip_extras_alerts(now)
        assert self._open('pricing.toll_drift') == []                  # two claims are not a pattern

        _claim(trip, 1000, created=now - timedelta(hours=1))
        evaluate_trip_extras_alerts(now)
        [alert] = self._open('pricing.toll_drift')
        assert alert.title == ('Drivers claimed ₹30 in tolls not in fares in Hyderabad over 7 days '
                               '(71% of tolls charged): the catalogue may be missing a plaza or out of date')
        assert describe(alert, now)['next_step'] == {
            'text': 'Check the toll in the trip charges catalogue', 'link': '/pricing/trip-charges?scope=IN-TG-HYD'}

        TollClaim.objects.filter(status='submitted').update(status='rejected', decided_at=now)
        evaluate_trip_extras_alerts(now)
        assert self._open('pricing.toll_drift') == []

    def test_claims_with_no_toll_in_any_fare_raise_drift(self, world):
        from django.utils import timezone

        from servers.pricing.trip_extras_alerts import evaluate_trip_extras_alerts

        now = timezone.now()
        trip = _trip(world, 'd2', method='online', extras=[RGIA])
        _claim(trip, 2500, created=now - timedelta(hours=1))
        evaluate_trip_extras_alerts(now)
        [alert] = self._open('pricing.toll_drift')
        assert '(no tolls charged in fares)' in alert.title
