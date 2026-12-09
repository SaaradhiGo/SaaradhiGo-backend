"""Withdraw is refused by the API until the payout account is active (owner, 8 Dec).

On QA a driver with only a typed UPI ID asked for Rs 186 while her payout setup read "payouts
start once SaaradhiGo activates your payout account"; the request was accepted, approved by an
operator and failed at the gateway. Hiding the button is not enough: the endpoint itself refuses,
for "Withdraw now" too, and nothing is locked, debited or created.
"""
import pytest

from finance_world import (
    activate_payouts, client_for, make_driver, seed_in_payout_config,
)
from servers.admin_access.models import GeoNode
from servers.driver.models import DriverUPIContact, WithdrawalRequest
from servers.payments.models import PayoutCountryConfig
from servers.rider.models import Wallet, WalletTransaction

pytestmark = pytest.mark.django_db

URL = '/api/v1/driver/withdrawals/request/'
BALANCE = '/api/v1/driver/withdrawals/balance/'


@pytest.fixture
def geo(db):
    from conftest import seed_admin_access

    seed_admin_access()
    return {n.code: n for n in GeoNode.objects.all()}


@pytest.fixture
def typed_upi_driver(geo):
    seed_in_payout_config()
    PayoutCountryConfig.objects.filter(country='IN', is_active=True).update(
        instant_cashout_enabled=True, instant_fee_provider='RazorpayX',
        instant_fee_tiers=[[99999, 472], [None, 1062]])
    d = make_driver(geo, 'IN-TG-HYD', 'PA', currency='INR', calling='91')   # upi_id typed only
    Wallet.objects.filter(user_id=d.user_id, scope=Wallet.SCOPE_DRIVER).update(balance_minor=18_600)
    return d


def _balance_minor(d):
    return Wallet.objects.get(user_id=d.user_id, scope=Wallet.SCOPE_DRIVER).balance_minor


@pytest.mark.parametrize('instant', [False, True])
def test_a_typed_upi_alone_is_refused_and_nothing_moves(typed_upi_driver, instant):
    d = typed_upi_driver
    r = client_for(d.user_id).post(URL, {'amount': '186.00', 'instant': instant}, format='json')
    assert r.status_code == 400, r.content
    err = r.json()['error']
    assert err['code'] == 'PAYOUTS_NOT_ACTIVE'
    assert 'payouts start once SaaradhiGo activates your payout account' in err['message']
    assert not WithdrawalRequest.objects.filter(driver=d).exists()
    assert not WalletTransaction.objects.filter(user_id=d.user_id, purpose='withdrawal').exists()
    assert _balance_minor(d) == 18_600


def test_a_contact_razorpayx_has_not_confirmed_is_still_refused(typed_upi_driver):
    d = typed_upi_driver
    DriverUPIContact.objects.create(driver=d, upi_id=d.upi_id, is_active=True)   # no fund account
    r = client_for(d.user_id).post(URL, {'amount': '186.00'}, format='json')
    assert r.status_code == 400 and r.json()['error']['code'] == 'PAYOUTS_NOT_ACTIVE'


def test_the_balance_says_why_and_offers_no_withdrawal(typed_upi_driver):
    body = client_for(typed_upi_driver.user_id).get(BALANCE).json()['data']
    assert body['payout_details_on_file'] is True
    assert body['withdrawals_available'] is False
    assert 'activates your payout account' in body['message']


def test_once_razorpayx_confirms_the_same_request_goes_through(typed_upi_driver):
    d = typed_upi_driver
    DriverUPIContact.objects.create(driver=d, upi_id=d.upi_id, is_active=True,
                                    gateway_fund_account_id='fa_confirmed')
    body = client_for(d.user_id).get(BALANCE).json()['data']
    assert 'withdrawals_available' not in body
    r = client_for(d.user_id).post(URL, {'amount': '186.00'}, format='json')
    assert r.status_code == 201, r.content
    assert WithdrawalRequest.objects.filter(driver=d, amount_minor=18_600).count() == 1
    assert _balance_minor(d) == 0


def test_a_verified_bank_account_is_active_too(typed_upi_driver):
    d = activate_payouts(typed_upi_driver)
    r = client_for(d.user_id).post(URL, {'amount': '186.00'}, format='json')
    assert r.status_code == 201, r.content
