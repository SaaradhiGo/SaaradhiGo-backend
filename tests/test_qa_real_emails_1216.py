"""qa_real_emails: each flow sends the inbox exactly one real email, never on production, and prints
no address, link, token or password. Fake addresses and ids only."""
import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError

from servers.pricing.models import ServiceZone
from servers.ride.models import Receipt
from tests.test_usa_payments_1114 import _trip, world  # noqa: F401  (fixture)

User = get_user_model()
INBOX = 'inbox@example.test'
pytestmark = pytest.mark.django_db


@pytest.fixture
def qa(settings, world):  # noqa: F811
    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    settings.AUTH_EMAIL_ALLOWLIST = ['@example.test', INBOX]
    holder = User.objects.create_user(id=31, phone_number='+919000000031', role='rider', email=INBOX,
                                      email_verified_at='2026-12-01T00:00Z', password='Old-pass-7319')
    for pk, phone, zone in ((69, '+919000000069', 'IN-TG-HYD'), (71, '+12085550071', 'US-ID-TV')):
        rider = User.objects.create_user(id=pk, phone_number=phone, role='rider')
        trip = _trip({**world, 'rider': rider})
        trip.zone = ServiceZone.objects.get(code=zone)
        trip.payment_method, trip.payment_status = 'cash', 'completed'
        trip.save()
    mail.outbox = []
    return holder


def _run(flows, capture):
    from io import StringIO
    out = StringIO()
    with capture(execute=True):
        call_command('qa_real_emails', flows=flows, stdout=out)
    return out.getvalue()


@pytest.mark.parametrize('flow', ['verify_email', 'password_reset', 'password_changed', 'receipt_in', 'receipt_us'])
def test_each_flow_sends_the_inbox_exactly_one_real_email(qa, flow, django_capture_on_commit_callbacks):
    out = _run(flow, django_capture_on_commit_callbacks)
    assert [m.to for m in mail.outbox] == [[INBOX]], out
    assert out.strip().startswith(f'{flow}: user ') and out.strip().endswith('sent')
    # Nothing a reader of the CI log could use: no address, link, token or password.
    body = mail.outbox[0].body
    numbers = set(Receipt.objects.values_list('receipt_number', flat=True))  # receipt numbers are printed on purpose
    assert '@' not in out and 'http' not in out and not any(w in out for w in body.split() if len(w) > 20 and w not in numbers)
    # The inbox is back on its usual holder.
    assert User.objects.get(email__iexact=INBOX).pk == 31


def test_a_receipt_is_issued_once_then_resent_through_the_riders_own_path(qa, django_capture_on_commit_callbacks):
    first = _run('receipt_in', django_capture_on_commit_callbacks)
    second = _run('receipt_in', django_capture_on_commit_callbacks)
    number = Receipt.objects.get(trip_id__user_id=69).receipt_number
    assert f'new receipt {number} sent' in first and f'resend receipt {number} sent' in second
    assert Receipt.objects.filter(trip_id__user_id=69).count() == 1 and len(mail.outbox) == 2


def test_password_changed_sets_a_first_password_silently(qa, django_capture_on_commit_callbacks):
    qa.set_unusable_password()
    qa.save()
    out = _run('password_changed', django_capture_on_commit_callbacks)
    assert len(mail.outbox) == 1 and 'had no password' in out
    qa.refresh_from_db()
    assert qa.has_usable_password() and not qa.check_password('Old-pass-7319')


def test_all_flows_one_line_each_and_production_refused(qa, settings, django_capture_on_commit_callbacks):
    out = _run('all', django_capture_on_commit_callbacks)
    assert len(out.strip().splitlines()) == 5 and len(mail.outbox) == 5
    with pytest.raises(CommandError):
        call_command('qa_real_emails', flows='nope')
    settings.IS_PRODUCTION = True
    with pytest.raises(CommandError):
        call_command('qa_real_emails')


def _newer_paid_trip(rider_id):
    from datetime import timedelta
    older = Receipt.objects.filter(trip_id__user_id=rider_id).first().trip_id
    trip = _trip({'rider': older.user_id, 'driver': older.driver_id, 'vehicle': older.vehicle_id, 'zone': older.zone})
    trip.payment_method, trip.payment_status = 'cash', 'completed'
    trip.completed_at = older.completed_at + timedelta(minutes=5)
    trip.save()
    return trip


def test_the_newest_paid_trip_is_resent_to_the_inbox_even_if_first_sent_elsewhere(qa, django_capture_on_commit_callbacks):
    # 17 Dec: the newest trip's receipt went to the rider's own address; an OLD trip was resent instead.
    _run('receipt_in', django_capture_on_commit_callbacks)
    newest = _newer_paid_trip(69)
    _run('receipt_in', django_capture_on_commit_callbacks)
    receipt = Receipt.objects.get(trip_id=newest)
    Receipt.objects.filter(pk=receipt.pk).update(sent_to_email='rider-own@example.test')
    mail.outbox = []
    out = _run('receipt_in', django_capture_on_commit_callbacks)
    assert f'trip {newest.id} resend receipt {receipt.receipt_number} (now to the inbox) sent' in out, out
    assert [m.to for m in mail.outbox] == [[INBOX]]
    assert Receipt.objects.get(pk=receipt.pk).sent_to_email == INBOX


def test_a_receipt_sent_elsewhere_is_never_resent_while_the_rider_lacks_the_inbox(qa, monkeypatch, django_capture_on_commit_callbacks):
    import servers.auth_user.management.commands.qa_real_emails as cmd
    _run('receipt_in', django_capture_on_commit_callbacks)
    Receipt.objects.filter(trip_id__user_id=69).update(sent_to_email='rider-own@example.test')
    real = cmd.call_command

    def borrow_then_lose(name, **kw):  # the rider's address changes after the inbox was borrowed
        real(name, **kw)
        if kw.get('country'):
            User.objects.filter(pk=69).update(email='rider-own@example.test')
    monkeypatch.setattr(cmd, 'call_command', borrow_then_lose)
    mail.outbox = []
    out = _run('receipt_in', django_capture_on_commit_callbacks)
    assert 'skipped' in out and 'does not hold the inbox' in out and mail.outbox == []
