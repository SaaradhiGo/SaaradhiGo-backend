"""17 Dec: a new receipt names how the rider paid ("Paid by card/UPI/netbanking", "Paid in cash"), and
"Paid online" when the gateway did not say. Settlement never waits on it; issued receipts keep their words."""
from decimal import Decimal
from unittest import mock

import pytest
from django.core import mail

from servers.payments.models import Payment
from servers.pricing.models import ServiceZone
from servers.ride.models import Receipt
from servers.ride.receipts import issue_receipt, payment_status_words
from tests.test_usa_payments_1114 import _trip, world  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db
FACTORY = 'servers.payments.payment_gateways.factory.get_payment_gateway'


@pytest.fixture(autouse=True)
def outbox(settings):
    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    settings.AUTH_EMAIL_ALLOWLIST = ['rider@example.test']
    mail.outbox = []
    return mail.outbox


def _online_trip(world, method=None):  # noqa: F811
    trip = _trip(world)
    trip.zone = ServiceZone.objects.get(code='IN-TG-HYD')
    trip.payment_method, trip.payment_status = 'online', 'completed'
    trip.save()
    meta = {'method': method} if method else {}
    Payment.objects.create(trip_id=trip, user_id=trip.user_id, amount=Decimal('195.00'), method='online',
                           status='completed', payment_gateway='razorpay', gateway_order_id='order_x',
                           gateway_payment_id='pay_x', gateway_metadata=meta)
    return trip


def _body(box):
    return box[0].body + ''.join(c for c, _ in (box[0].alternatives or []))


@pytest.mark.parametrize('method,words', [('card', 'Paid by card'), ('upi', 'Paid by UPI'),
                                          ('netbanking', 'Paid by netbanking')])
def test_india_online_receipt_names_the_recorded_method(world, outbox, method, words):  # noqa: F811
    trip = _online_trip(world, method)
    receipt = issue_receipt(trip)
    assert words in receipt.html_body and words in _body(outbox) and receipt.payment_method == method


def test_india_cash_receipt_says_paid_in_cash(world, outbox):  # noqa: F811
    trip = _trip(world)
    trip.zone = ServiceZone.objects.get(code='IN-TG-HYD')
    trip.payment_method, trip.payment_status = 'cash', 'completed'
    trip.save()
    assert 'Paid in cash' in issue_receipt(trip).html_body


def test_unknown_method_reads_paid_online_and_never_blocks(world, outbox):  # noqa: F811
    trip = _online_trip(world)
    with mock.patch(FACTORY, side_effect=RuntimeError('gateway down')):
        receipt = issue_receipt(trip)
    assert 'Paid online' in receipt.html_body and 'Paid online' in _body(outbox)


def test_us_card_receipt_says_paid_by_card(world, outbox):  # noqa: F811
    trip = _trip(world)
    trip.payment_status = 'completed'
    trip.save()
    receipt = issue_receipt(trip)
    assert 'Paid by card' in receipt.html_body and receipt.payment_method == 'card'


def test_receipt_issued_before_the_method_is_recorded_gets_the_real_method(world, outbox):  # noqa: F811
    trip = _online_trip(world)  # settled, method not on the Payment yet (the receipt job beat verify)
    gateway = mock.Mock()
    gateway.get_payment.return_value = {'method': 'upi'}
    with mock.patch(FACTORY, return_value=gateway):
        receipt = issue_receipt(trip)
    gateway.get_payment.assert_called_once_with('pay_x')
    assert 'Paid by UPI' in receipt.html_body and receipt.payment_method == 'upi'
    assert Payment.objects.get(trip_id=trip).gateway_metadata['method'] == 'upi'


def test_an_issued_receipt_keeps_its_wording(world, outbox):  # noqa: F811
    trip = _online_trip(world)
    with mock.patch(FACTORY, side_effect=RuntimeError('down')):
        receipt = issue_receipt(trip)
    html = receipt.html_body
    Payment.objects.filter(trip_id=trip).update(gateway_metadata={'method': 'card'})
    assert issue_receipt(trip).pk == receipt.pk
    assert Receipt.objects.get(pk=receipt.pk).html_body == html and 'Paid online' in html


def test_words_for_each_method():
    assert payment_status_words('online', 'completed') == 'Paid'  # a receipt issued before this change
    assert payment_status_words('online', 'completed', 'online_other') == 'Paid online'
    assert payment_status_words('online', 'completed', 'wallet') == 'Paid from wallet'
    assert payment_status_words('online', 'completed', 'emi') == 'Paid online'


def test_gateway_is_called_once_and_outside_the_receipt_transaction(world, outbox):  # noqa: F811
    from django.db import connection

    trip = _online_trip(world)
    base_depth, depths = len(connection.savepoint_ids), []
    gateway = mock.Mock()

    def get_payment(_pid):
        depths.append(len(connection.savepoint_ids))  # the receipt's atomic block would add a savepoint
        return {'method': 'card'}
    gateway.get_payment.side_effect = get_payment
    with mock.patch(FACTORY, return_value=gateway):
        issue_receipt(trip)
    assert depths == [base_depth]


def test_old_online_receipts_keep_reading_paid(world, outbox):  # noqa: F811
    from servers.ride.receipts import refresh_receipt_pdf
    from servers.ride.models import Receipt as R

    trip = _online_trip(world)
    old = issue_receipt(trip)
    R.objects.filter(pk=old.pk).update(payment_method='online', payment_status='pending')  # issued before this change
    old.refresh_from_db()
    assert payment_status_words('online', 'completed', old.payment_method) == 'Paid'
    refresh_receipt_pdf(old)  # rebuilds the PDF with the old wording
    old.refresh_from_db()
    assert old.payment_status == 'completed' and old.payment_method == 'online'


def test_grievance_test_command_refuses_outside_qa(settings):
    from django.core.management import call_command
    from django.core.management.base import CommandError

    for env in ('production', 'development'):
        settings.ENVIRONMENT, settings.IS_PRODUCTION = env, env == 'production'
        with mock.patch('integrations.email.ses.ses_client') as client, pytest.raises(CommandError):
            call_command('qa_grievance_mail_test')
        client.assert_not_called()
