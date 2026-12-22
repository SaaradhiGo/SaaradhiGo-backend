"""The balance says why a withdrawal would be refused, with the request's own code (round 6).

The app's sheet let a driver tap Confirm and only the POST said no (PAYOUTS_NOT_ACTIVE on QA).
`withdrawal_gate.withdrawal_refusal` now answers both, so for every reason the balance's
`block_code` is exactly the code the request refuses with, and nothing is debited.
"""
from datetime import timedelta

import pytest
from django.utils import timezone

from finance_world import activate_payouts, client_for, make_driver, seed_in_payout_config
from servers.admin_access.models import GeoNode
from servers.driver.models import WithdrawalRequest
from servers.payments.models import PayoutCountryConfig
from servers.rider.models import Wallet

pytestmark = pytest.mark.django_db

URL = '/api/v1/driver/withdrawals/request/'
BALANCE = '/api/v1/driver/withdrawals/balance/'


@pytest.fixture
def driver(db):
    from conftest import seed_admin_access

    seed_admin_access()
    geo = {n.code: n for n in GeoNode.objects.all()}
    seed_in_payout_config()
    d = make_driver(geo, 'IN-TG-HYD', 'GT', currency='INR', calling='91')   # typed UPI only
    Wallet.objects.filter(user_id=d.user_id, scope=Wallet.SCOPE_DRIVER).update(balance_minor=23_200)
    return d


def _both(d):
    client = client_for(d.user_id)
    body = client.get(BALANCE).json()['data']
    r = client.post(URL, {'amount': '232.00'}, format='json')
    return body, r


def _refused_alike(d, code):
    body, r = _both(d)
    assert body['withdrawals_available'] is False and body['block_code'] == code
    assert body['instant']['available'] is False
    assert r.status_code == 400 and r.json()['error']['code'] == code
    assert r.json()['error']['message'] == body['message']
    assert not WithdrawalRequest.objects.filter(driver=d).exists()
    return body


def test_an_account_that_cannot_send_money_yet(driver):
    body = _refused_alike(driver, 'PAYOUTS_NOT_ACTIVE')
    assert body['payout_details_on_file'] is True and body['block_until'] is None


def test_no_payout_details(driver):
    driver.upi_id = ''
    driver.save(update_fields=['upi_id'])
    body = _refused_alike(driver, 'PAYOUT_DETAILS_MISSING')
    assert body['payout_details_on_file'] is False


def test_details_changed_in_the_last_day_says_until_when(driver):
    activate_payouts(driver)
    driver.payout_details_changed_at = timezone.now() - timedelta(hours=1)
    driver.save(update_fields=['payout_details_changed_at'])
    body = _refused_alike(driver, 'PAYOUT_DETAILS_CHANGED')
    assert body['block_until'] is not None


def test_a_payout_hold_is_said_in_neutral_words(driver, monkeypatch):
    from servers.fraud import money

    activate_payouts(driver)
    monkeypatch.setattr(money, 'active_payout_hold', lambda d, *a, **k: object())
    body = _refused_alike(driver, 'PAYOUT_ON_HOLD')
    assert body['message'] == 'Your payouts are on hold right now. Please contact support.'


def test_a_country_with_no_payout_config(driver):
    PayoutCountryConfig.objects.all().delete()
    _refused_alike(driver, 'WITHDRAWALS_NOT_AVAILABLE')


def test_nothing_in_the_way_means_no_block_code_and_the_request_goes_through(driver):
    activate_payouts(driver)
    body, r = _both(driver)
    assert 'block_code' not in body and 'withdrawals_available' not in body
    assert r.status_code == 201, r.content


def test_an_open_payout_conflict_holds_too(driver, monkeypatch):
    from servers.payments import payout_conflict

    activate_payouts(driver)
    monkeypatch.setattr(payout_conflict, 'has_open_conflict', lambda driver_id: True)
    _refused_alike(driver, 'PAYOUT_ON_HOLD')
