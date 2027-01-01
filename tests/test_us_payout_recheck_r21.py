"""Round 21 item 5: a US payout (Stripe Connect transfer) can be re-checked with Stripe, from the
console and by the daily task. Stripe is faked; test accounts only.
"""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import mock

import pytest

from servers.driver.models import Driver, WithdrawalRequest
from servers.payments import us_payout_status as ups
from servers.rider.models import Wallet, WalletTransaction, get_wallet

pytestmark = pytest.mark.django_db


class FakeStripe:
    def __init__(self, status='PROCESSED', bucket='success'):
        self.answer = {'status': status, 'bucket': bucket, 'payout_id': 'tr_test_1'}
        self.asked = []

    def get_payout_status(self, ref):
        self.asked.append(ref)
        return dict(self.answer) if self.answer else None


@pytest.fixture
def us_driver(django_user_model):
    user = django_user_model.objects.create_user(phone_number='+12085550951', role='driver',
                                                 full_name='Test Driver')
    d = Driver.objects.create(user_id=user, approved=True)
    wallet = get_wallet(user, Wallet.SCOPE_DRIVER)
    wallet.balance = D('100.00')
    wallet.save(update_fields=['balance_minor'])
    return d


def _payout(driver, status='completed', mode='STRIPE_CONNECT', currency='USD'):
    w = WithdrawalRequest.objects.create(driver=driver, amount=D('25.30'), currency=currency,
                                         payout_method='upi', status=status)
    from django.utils import timezone
    w.payout_reference_id = f'withdrawal_{w.id}_driver_{driver.id}'
    w.payout_mode, w.payout_status, w.processed_at = mode, 'processed', timezone.now()
    w.save(update_fields=['payout_reference_id', 'payout_mode', 'payout_status', 'processed_at'])
    return w


def _credits(driver):
    return WalletTransaction.objects.filter(user_id=driver.user_id, purpose='refund_reversed_withdrawal')


def test_a_paid_transfer_that_stands_moves_nothing(us_driver):
    w = _payout(us_driver)
    stripe = FakeStripe()
    result = ups.recheck(w.id, gateway=stripe)
    w.refresh_from_db()
    assert result['outcome'] == 'still_paid' and w.status == 'completed'
    assert w.payout_status == 'processed' and stripe.asked == [w.payout_reference_id]
    assert not _credits(us_driver).exists()


def test_an_in_flight_transfer_that_stands_becomes_paid_with_the_webhook_trail(us_driver):
    from servers.payments.models import TransactionHistory
    w = _payout(us_driver, status='processed')
    assert ups.recheck(w.id, gateway=FakeStripe())['outcome'] == 'paid'
    w.refresh_from_db()
    us_driver.refresh_from_db()
    assert (w.status, w.payout_status) == ('completed', 'processed')
    assert us_driver.last_withdrawal_at is not None
    assert TransactionHistory.objects.filter(withdrawal_request=w, status='completed').count() == 1


def test_refunded_here_while_the_transfer_stands_is_frozen_for_finance(us_driver):
    from servers.command_centre.models import OperatorAlert
    w = _payout(us_driver, status='failed')
    assert ups.recheck(w.id, gateway=FakeStripe())['outcome'] == 'conflict'
    w.refresh_from_db()
    assert w.status == 'conflict'
    assert OperatorAlert.objects.filter(kind='finance.payout_conflict').count() == 1


def test_a_transfer_reversed_after_paid_is_credited_back_once(us_driver):
    w = _payout(us_driver)
    before = get_wallet(us_driver.user_id, Wallet.SCOPE_DRIVER).balance_minor
    stripe = FakeStripe('REVERSED', 'reversed')
    with mock.patch('servers.payments.payout_reversal.notify_driver'):
        assert ups.recheck(w.id, gateway=stripe)['outcome'] == 'reversed'
        assert ups.recheck(w.id, gateway=stripe)['outcome'] == 'reversed'
    w.refresh_from_db()
    assert w.status == 'reversed'
    assert _credits(us_driver).count() == 1
    after = get_wallet(us_driver.user_id, Wallet.SCOPE_DRIVER).balance_minor
    assert after - before == w.amount_minor


def test_reversed_before_paid_is_left_for_a_person_with_an_alert(us_driver):
    from servers.command_centre.models import OperatorAlert
    w = _payout(us_driver, status='processed')
    assert ups.recheck(w.id, gateway=FakeStripe('REVERSED', 'reversed'))['outcome'] == 'needs_review'
    w.refresh_from_db()
    assert w.status == 'processed' and not _credits(us_driver).exists()
    assert OperatorAlert.objects.filter(source_type='withdrawal_recheck', source_id=str(w.id)).exists()


def test_no_answer_from_stripe_changes_nothing(us_driver):
    w = _payout(us_driver)
    stripe = FakeStripe()
    stripe.answer = None
    assert ups.recheck(w.id, gateway=stripe)['outcome'] == 'unknown'
    w.refresh_from_db()
    assert w.status == 'completed'


def test_india_payouts_are_not_checked(us_driver):
    w = _payout(us_driver, currency='INR', mode='UPI')
    stripe = FakeStripe()
    assert ups.recheck(w.id, gateway=stripe)['outcome'] == 'not_checkable'
    assert stripe.asked == []


def test_the_daily_sweep_counts_outcomes_newest_first(us_driver):
    old = _payout(us_driver)
    _payout(us_driver, status='processed')
    _payout(us_driver, status='failed')
    _payout(us_driver, currency='INR', mode='UPI')
    stripe = FakeStripe()
    result = ups.recheck_recent(gateway=stripe)
    assert result == {'ok': True, 'checked': 3, 'still_paid': 1, 'paid': 1, 'conflict': 1}
    assert stripe.asked[-1] == old.payout_reference_id      # the oldest is asked last
    assert len(ups.recheck_recent(gateway=stripe, limit=1) and stripe.asked) == 4


def test_the_daily_task_is_scheduled():
    from django.conf import settings
    names = {v['task'] for v in settings.CELERY_BEAT_SCHEDULE.values()}
    assert 'payments.recheck_us_payouts' in names


def test_stripe_is_asked_by_our_reference_when_there_is_no_transfer_id():
    from integrations.payouts import stripe_connect
    gateway = stripe_connect.StripeConnectGateway.__new__(stripe_connect.StripeConnectGateway)
    calls = []

    def fake_request(method, path, data=None, idempotency_key=None, params=None):
        calls.append((method, path, params))
        return 200, {'data': [{'id': 'tr_test_9', 'reversed': False,
                               'metadata': {'reference_id': 'withdrawal_5_driver_237'}}]}

    with mock.patch.object(stripe_connect.stripe, 'request', fake_request), \
            mock.patch.object(stripe_connect.StripeConnectGateway, '__bool__', return_value=True):
        info = gateway.get_payout_status('withdrawal_5_driver_237')
    assert calls == [('GET', '/transfers', {'transfer_group': 'withdrawal_5_driver_237', 'limit': 1})]
    assert info['payout_id'] == 'tr_test_9' and info['bucket'] == 'success'


def test_the_console_action_is_audited_and_refuses_india(us_driver, django_user_model):
    from rest_framework.test import APIRequestFactory, force_authenticate
    from servers.payments import admin_actions

    w = _payout(us_driver)
    staff = django_user_model.objects.create_user(phone_number='+12085550952', role='admin',
                                                  full_name='Test Staff')
    factory = APIRequestFactory()
    with mock.patch('servers.admin_access.bridge.ScopedPermission.has_permission', return_value=True), \
            mock.patch('servers.payments.payout_actions.in_scope_row', return_value=w), \
            mock.patch.object(ups, '_gateway', return_value=FakeStripe()), \
            mock.patch.object(admin_actions, 'record_admin_action') as audit:
        request = factory.post(f'/payments/admin/payouts/{w.id}/recheck/', {}, format='json')
        force_authenticate(request, user=staff)
        response = admin_actions.payout_recheck(request, payout_id=w.id)
    assert response.status_code == 200, response.data
    assert response.data['data']['outcome'] == 'still_paid'
    assert audit.call_args.kwargs['action'] == 'withdrawal_rechecked_with_stripe'

    india = _payout(us_driver, currency='INR', mode='UPI')
    with mock.patch('servers.admin_access.bridge.ScopedPermission.has_permission', return_value=True), \
            mock.patch('servers.payments.payout_actions.in_scope_row', return_value=india):
        request = factory.post(f'/payments/admin/payouts/{india.id}/recheck/', {}, format='json')
        force_authenticate(request, user=staff)
        response = admin_actions.payout_recheck(request, payout_id=india.id)
    assert response.status_code == 409
