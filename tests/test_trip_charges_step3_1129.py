"""Trip charges step 3 (29 Nov): the driver is paid back the tolls and gate fees they pay, a fee
SaaradhiGo remits is never the driver's, and no commission or driver fee ever touches either."""
from decimal import Decimal as D

import pytest

from servers.pricing import trip_charges
from test_pricing_module import BASE, LONG_AGO, geo, world  # noqa: F401

pytestmark = pytest.mark.django_db

ORR = {'code': 'trip_extra', 'item_code': 'outer-ring-road', 'kind': 'tolled_road', 'label': 'Toll: Outer Ring Road',
       'amount_minor': 4200, 'who_pays': 'rider', 'collection': 'driver_at_gate'}
RGIA = {'code': 'trip_extra', 'item_code': 'airport-pickup-fee-rgia', 'kind': 'airport', 'label': 'Airport pickup fee (RGIA)',
        'amount_minor': 15000, 'who_pays': 'rider', 'collection': 'driver_at_gate'}
PERMIT = {'code': 'trip_extra', 'item_code': 'airport-fee-boi', 'kind': 'airport', 'label': 'Airport fee (BOI)',
          'amount_minor': 30000, 'who_pays': 'rider', 'collection': 'platform_remits', 'remit_to': 'Boise Airport'}


def _trip(world, tag, *, method, extras, fare='1000'):
    from finance_world import make_driver, make_rider, make_trip
    from servers.ride.models import FarePricing
    from test_pricing_module import make_rule

    make_rule('IN', '20.00', node=world.geo['IN'])
    driver = make_driver(world.geo, 'IN-TG-HYD', tag, currency='INR', calling='91')
    trip = make_trip(world.hyd, make_rider(tag, '91'), driver, fare=fare, method=method)
    total = sum(x['amount_minor'] for x in extras)
    trip.trip_extras_minor = total
    trip.save(update_fields=['trip_extras_minor'])
    FarePricing.objects.create(trip_id=trip, base_fare=D('60'), distance_fare=D('700'), time_fare=D('40'),
                               surge_multiplier=D('1.00'), total_fare=D(fare), trip_extras=extras,
                               trip_extras_minor=total)
    return trip


def _commission(gross_minor, trip):
    """Whole rupees at the rate the settlement applied (the zone's rule, not the country's)."""
    from decimal import ROUND_HALF_UP
    from servers.driver.utils import settlement_amounts

    rate = settlement_amounts(trip)['commission_rate']
    return int((D(gross_minor) / 100 * rate / 100).quantize(D('1'), rounding=ROUND_HALF_UP)) * 100


def _lines(trip):
    from servers.rider.models import WalletTransaction

    return {(t.purpose, t.txn_type): t.amount_minor
            for t in WalletTransaction.objects.filter(reference_id=f'TRIP_{trip.id}')}


class TestSettlement:
    def test_online_the_driver_is_paid_back_tolls_and_gate_fees_with_no_commission(self, world):
        from finance_world import settle
        from servers.payments.models import TripSettlement

        trip = _trip(world, 's3a', method='online', extras=[ORR, RGIA])
        settle(trip)
        s = TripSettlement.objects.get(trip=trip)
        assert s.gross_fare_minor == 100000 - 19200                  # the fare without the extras
        c = _commission(80800, trip)                                 # on ₹808, nothing on the ₹192
        assert s.commission_amount_minor == c
        assert s.extras_paid_back_minor == 19200 and s.extras_remit_minor is None
        assert _lines(trip) == {('trip_earnings', 'credit'): 80800 - c,
                                ('trip_extras_paid_back', 'credit'): 19200}

    def test_cash_the_driver_keeps_the_toll_they_collected_and_paid(self, world):
        from finance_world import settle
        from servers.payments.models import TripSettlement

        trip = _trip(world, 's3b', method='cash', extras=[ORR])
        settle(trip)
        assert _lines(trip) == {('trip_commission', 'debit'): _commission(100000 - 4200, trip)}
        assert TripSettlement.objects.get(trip=trip).extras_paid_back_minor == 4200

    def test_cash_a_fee_saradhigo_remits_is_owed_back_by_the_driver(self, world):
        from finance_world import settle

        trip = _trip(world, 's3c', method='cash', extras=[ORR, PERMIT])
        settle(trip)
        lines = _lines(trip)
        assert lines[('trip_extras_remit', 'debit')] == 30000
        assert lines[('trip_commission', 'debit')] == _commission(100000 - 34200, trip)

    def test_online_a_remitted_fee_is_not_paid_to_the_driver(self, world):
        from servers.driver.utils import settlement_amounts

        trip = _trip(world, 's3d', method='online', extras=[ORR, PERMIT])
        a = settlement_amounts(trip)
        assert (a['paid_back_minor'], a['remit_minor']) == (4200, 30000)
        assert a['gross_minor'] == 100000 - 34200

    def test_lines_kept_before_the_collection_field_read_by_kind(self, world):
        from servers.driver.utils import trip_extras_split

        old_toll = {k: v for k, v in ORR.items() if k != 'collection'}
        old_permit = dict(PERMIT, kind='permit')
        old_permit.pop('collection')
        trip = _trip(world, 's3e', method='online', extras=[old_toll, old_permit])
        assert trip_extras_split(trip) == (4200, 30000)

    def test_settling_twice_pays_back_once(self, world):
        from finance_world import settle

        trip = _trip(world, 's3f', method='online', extras=[ORR])
        settle(trip)
        settle(trip)
        from servers.rider.models import WalletTransaction

        assert WalletTransaction.objects.filter(reference_id=f'TRIP_{trip.id}', purpose='trip_extras_paid_back').count() == 1


def test_a_catalogue_toll_is_not_called_estimated():
    class Item:
        kind, name = 'tolled_road', 'Outer Ring Road'
    assert trip_charges.rider_label(Item()) == 'Toll: Outer Ring Road'
    assert trip_charges.rider_label(Item(), estimated=True) == 'Toll (estimated): Outer Ring Road'


class TestOffer:
    def test_the_offer_says_what_the_driver_pays_and_that_it_is_paid_back(self, world):
        from servers.ride.dispatch import offer_extras

        trip = _trip(world, 'o1', method='online', extras=[ORR, PERMIT])
        lines, back = offer_extras(trip)
        assert back == '42.00'
        assert lines[0] == {'label': 'Toll: Outer Ring Road', 'amount': '42.00', 'you_pay': True,
                            'words': 'You pay it at the plaza. Paid back to you in full with this trip.'}
        assert lines[1]['you_pay'] is False
        assert lines[1]['words'] == 'Collected from the rider and paid by SaaradhiGo to Boise Airport. You pay nothing.'

    def test_on_a_cash_trip_the_toll_is_in_the_cash_fare(self, world):
        from servers.ride.dispatch import offer_extras

        trip = _trip(world, 'o2', method='cash', extras=[RGIA])
        lines, back = offer_extras(trip)
        assert back == '150.00'
        assert lines[0]['words'] == 'You pay it at the gate. It is in the cash fare you collect.'

    def test_no_extras_no_lines(self, world):
        from finance_world import make_driver, make_rider, make_trip
        from servers.ride.dispatch import offer_extras

        driver = make_driver(world.geo, 'IN-TG-HYD', 'o3', currency='INR', calling='91')
        trip = make_trip(world.hyd, make_rider('o3', '91'), driver, fare='300')
        assert offer_extras(trip) == ([], None)


class TestEarningsLine:
    def _detail(self, trip):
        from rest_framework.test import APIRequestFactory, force_authenticate
        from servers.driver.earnings_history_views import driver_trip_detail

        req = APIRequestFactory().get(f'/api/v1/driver/trips/{trip.id}/')
        force_authenticate(req, user=trip.driver_id.user_id)
        return driver_trip_detail(req, trip.id).data['data']

    def test_the_trip_shows_its_tolls_paid_back_and_a_fee_without_the_toll(self, world):
        from finance_world import settle

        trip = _trip(world, 'e1', method='online', extras=[ORR])
        settle(trip)
        d = self._detail(trip)
        assert d['fare'] == '958.00'                                  # the fare without the ₹42 toll
        assert d['tolls_fees_paid_back'] == '42.00'
        assert D(d['fare']) - D(d['platform_fee']) == D(d['earned'])  # the toll is never platform fee

    def test_the_detail_names_the_trip_and_its_zone(self, world):
        # 1 Dec (apps catch-up): the app shows the reference and reads times in the city's zone.
        from finance_world import settle

        trip = _trip(world, 'e9', method='online', extras=[ORR])
        settle(trip)
        trip.refresh_from_db()
        d = self._detail(trip)
        assert d['public_ref'] == trip.public_ref
        assert d['timezone'] == 'Asia/Kolkata'

    def test_a_cash_driver_holds_the_whole_fare_and_owes_a_remitted_fee(self, world):
        from finance_world import settle
        from servers.driver.earnings import EarningRow, settlement_rows  # noqa: F401

        trip = _trip(world, 'e2', method='cash', extras=[ORR, PERMIT])
        settle(trip)
        d = self._detail(trip)
        assert d['cash_in_hand'] == '1000.00'
        assert d['tolls_fees_paid_back'] == '42.00' and d['tolls_fees_remitted'] == '300.00'


PNG = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
       b'\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82')


@pytest.fixture
def local_receipts(tmp_path, monkeypatch):
    from django.core.files.storage import FileSystemStorage
    from servers.driver.models import TollClaim

    monkeypatch.setattr(TollClaim._meta.get_field('receipt'), 'storage', FileSystemStorage(location=str(tmp_path)))


class TestTollClaims:
    def _file(self, trip, **over):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from finance_world import client_for

        body = {'trip_id': trip.id, 'amount': '65', 'plaza': 'Shamshabad plaza (NH 44)',
                'receipt': SimpleUploadedFile('toll.png', PNG, content_type='image/png')}
        body.update(over)
        body = {k: v for k, v in body.items() if v is not None}
        return client_for(trip.driver_id.user_id).post('/api/v1/driver/toll-claims/', body, format='multipart')

    def test_filed_sent_by_one_person_approved_by_another_and_paid_back(self, world, local_receipts):
        from finance_world import operator
        from servers.approvals.models import ApprovalRequest
        from servers.driver.models import TollClaim
        from servers.rider.models import Wallet, WalletTransaction
        from test_finance_actions import approve_request, checker

        trip = _trip(world, 'tc1', method='online', extras=[ORR])
        r = self._file(trip)
        assert r.status_code == 201, r.content[:300]
        claim = TollClaim.objects.get(pk=r.json()['data']['id'])
        assert (claim.amount_minor, claim.status) == (6500, 'submitted')

        maker, maker_user = operator('finance', world.geo)
        sent = maker.post(f'/api/v1/driver/admin/toll-claims/{claim.id}/send/', {'reason': 'Receipt matches NH 44'}, format='json')
        assert sent.status_code == 200, sent.content[:300]
        req = ApprovalRequest.objects.get(pk=sent.json()['data']['approval_request_id'])
        assert req.status == 'requested'                                  # always a second person
        assert approve_request(maker, req.id).status_code in (403, 409)   # never the maker

        wallet = Wallet.objects.get(user_id=trip.driver_id.user_id, scope=Wallet.SCOPE_DRIVER)
        before = wallet.balance_minor
        client, _ = checker()
        assert approve_request(client, req.id).status_code == 200
        claim.refresh_from_db()
        wallet.refresh_from_db()
        assert claim.status == 'paid' and wallet.balance_minor == before + 6500
        assert WalletTransaction.objects.get(idempotency_key=f'TOLL_CLAIM_{claim.id}').purpose == 'toll_claim_paid_back'

    def test_refused_after_48_hours_without_a_receipt_or_on_someone_elses_trip(self, world, local_receipts):
        from datetime import timedelta
        from django.utils import timezone

        trip = _trip(world, 'tc2', method='online', extras=[])
        assert self._file(trip, receipt=None).json()['error']['code'] == 'RECEIPT_REQUIRED'
        assert self._file(trip, amount='0').json()['error']['code'] == 'AMOUNT_REQUIRED'
        trip.completed_at = timezone.now() - timedelta(hours=49)
        trip.save(update_fields=['completed_at'])
        assert self._file(trip).json()['error']['code'] == 'CLAIM_WINDOW_CLOSED'
        other = _trip(world, 'tc3', method='online', extras=[])
        from django.core.files.uploadedfile import SimpleUploadedFile
        from finance_world import client_for

        r = client_for(other.driver_id.user_id).post('/api/v1/driver/toll-claims/', {
            'trip_id': trip.id, 'amount': '65', 'plaza': 'x',
            'receipt': SimpleUploadedFile('t.png', PNG, content_type='image/png')}, format='multipart')
        assert r.status_code == 404

    def test_a_rejected_claim_says_why_and_pays_nothing(self, world, local_receipts):
        from finance_world import operator
        from servers.rider.models import WalletTransaction

        trip = _trip(world, 'tc4', method='online', extras=[])
        claim_id = self._file(trip).json()['data']['id']
        maker, _ = operator('finance', world.geo)
        r = maker.post(f'/api/v1/driver/admin/toll-claims/{claim_id}/reject/', {'reason': 'This toll was in the fare'}, format='json')
        assert r.json()['data']['status'] == 'rejected'
        mine = self._list(trip)
        assert mine[0]['status_words'] == 'Not paid' and mine[0]['decision_reason'] == 'This toll was in the fare'
        assert not WalletTransaction.objects.filter(purpose='toll_claim_paid_back').exists()

    def test_the_console_gets_the_receipt_photo_itself_never_a_storage_link(self, world, local_receipts):
        """24 Dec (round 12): the photo's bytes come through the signed-in API, like trip receipts."""
        from finance_world import operator

        trip = _trip(world, 'tc5', method='online', extras=[])
        claim_id = self._file(trip).json()['data']['id']
        maker, _ = operator('finance', world.geo)
        r = maker.get(f'/api/v1/driver/admin/toll-claims/{claim_id}/receipt/')
        assert r.status_code == 200 and r['Content-Type'] == 'image/png' and r.content == PNG
        assert 'no-store' in r['Cache-Control'] and r['X-Content-Type-Options'] == 'nosniff'
        assert b'http' not in r.content and 'url' not in r.headers.get('Content-Type', '')
        listed = maker.get('/api/v1/driver/admin/toll-claims/').content
        assert b'amazonaws' not in listed and b'toll_receipts' not in listed
        assert maker.get(f'/api/v1/driver/admin/toll-claims/{claim_id + 999}/receipt/').status_code == 404

    def _list(self, trip):
        from finance_world import client_for

        return client_for(trip.driver_id.user_id).get('/api/v1/driver/toll-claims/').json()['data']['results']


def test_the_checker_reads_what_they_approve():
    from servers.approvals.describe import describe

    class Row:
        payload = {'kind': 'toll_claim', 'amount_minor': 6500, 'currency': 'INR', 'driver_name': 'Ravi Kumar',
                   'plaza': 'Shamshabad plaza (NH 44)', 'trip_id': 1388}
    assert describe(Row(), 'x') == ("Pay back Ravi Kumar's toll: ₹65 at Shamshabad plaza (NH 44) "
                                    '(trip 1388), receipt attached')
