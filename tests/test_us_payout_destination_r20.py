"""Round 20 item 7: a US driver's payout destination is their Stripe account, not a UPI ID.

On QA payout run 19 (US, $25.30) showed "No payout details on file" and could not be released,
although the driver's Stripe account was ready: `has_payout_destination` used the India rule.
Fake accounts only; Stripe is mocked.
"""
from types import SimpleNamespace
from unittest import mock

import pytest

from servers.payments import payout_destination as pd


def _driver(upi='', acct='acct_test_r20'):
    return SimpleNamespace(pk=902, id=902, upi_id=upi, stripe_account_id=acct,
                           stripe_onboarding_status='complete', save=lambda update_fields=None: None)


@pytest.fixture
def stripe_ready(monkeypatch, settings):
    from servers.driver import stripe_connect
    settings.STRIPE_SECRET_KEY = 'sk_test_x'
    state = {'ready': True}
    monkeypatch.setattr(stripe_connect, 'confirmed_status', lambda d: 'ready' if state['ready'] else 'in_progress')
    return state


def test_a_us_driver_with_a_ready_stripe_account_has_a_destination(stripe_ready):
    assert pd.has_payout_destination(_driver(), 'USD') is True


def test_a_typed_upi_id_never_counts_in_dollars(stripe_ready):
    stripe_ready['ready'] = False
    assert pd.has_payout_destination(_driver(upi='someone@upi'), 'USD') is False
    assert pd.has_payout_destination(_driver(acct=''), 'USD') is False


def test_without_a_currency_the_drivers_own_is_used(stripe_ready):
    with mock.patch('servers.driver.services.driver_currency', return_value='USD'):
        assert pd.has_payout_destination(_driver()) is True


def test_india_keeps_its_rule():
    with mock.patch('servers.payments.weekly_payout.has_payout_handle', return_value=False) as handle:
        assert pd.has_payout_destination(_driver(upi='someone@upi'), 'INR') is True     # typed UPI counts
        assert pd.has_payout_destination(_driver(), 'INR') is False
    handle.assert_called_with(mock.ANY, 'INR')


def test_the_payout_run_blocker_is_gone_for_a_ready_us_driver(stripe_ready):
    from servers.approvals import views
    w = SimpleNamespace(id=5, driver=_driver(), driver_id=902, currency='USD', amount_minor=2530, status='pending')
    w.driver.user_id = SimpleNamespace(full_name='Test Driver')
    rows = mock.MagicMock()
    rows.select_related.return_value = [w]
    with mock.patch('servers.driver.models.WithdrawalRequest.objects.filter', return_value=rows), \
            mock.patch('servers.approvals.views.refs') as refs:
        refs.payout_ref.return_value, refs.driver_ref.return_value = 'PO-TV-TEST', 'D-TV-TEST'
        subjects, blockers = views._withdrawal_facts(SimpleNamespace(payload={'withdrawal_ids': [5]}))
    assert blockers == [] and subjects[0]['currency'] == 'USD'
    stripe_ready['ready'] = False
    with mock.patch('servers.driver.models.WithdrawalRequest.objects.filter', return_value=rows), \
            mock.patch('servers.approvals.views.refs') as refs:
        refs.payout_ref.return_value, refs.driver_ref.return_value = 'PO-TV-TEST', 'D-TV-TEST'
        _, blockers = views._withdrawal_facts(SimpleNamespace(payload={'withdrawal_ids': [5]}))
    assert blockers == ['No payout details on file for D-TV-TEST']


def test_the_us_refusal_names_stripe_not_upi():
    assert 'Stripe' in pd.MISSING_MESSAGE_US and 'UPI' not in pd.MISSING_MESSAGE_US
