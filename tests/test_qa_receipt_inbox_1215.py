"""qa_receipt_inbox: the test inbox moves between the two QA riders, verified, never on production."""
import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

User = get_user_model()
INBOX = 'inbox@example.test'
pytestmark = pytest.mark.django_db


@pytest.fixture
def riders():
    a = User.objects.create_user(id=69, phone_number='+919000000069', role='rider', email='old69@example.test')
    b = User.objects.create_user(id=71, phone_number='+12085550071', role='rider', email='old71@example.test')
    return a, b


def test_the_inbox_moves_from_one_market_to_the_other(settings, riders, capsys):
    settings.AUTH_EMAIL_ALLOWLIST = ['@example.test', INBOX]
    call_command('qa_receipt_inbox', country='IN')
    in_rider = User.objects.get(pk=69)
    assert in_rider.email == INBOX and in_rider.email_verified_at is not None
    out = capsys.readouterr().out
    assert INBOX not in out and 'id=69' in out
    call_command('qa_receipt_inbox', country='US')
    assert User.objects.get(pk=71).email == INBOX
    assert User.objects.get(pk=69).email is None


def test_refuses_on_production_or_when_another_account_holds_the_inbox(settings, riders):
    settings.AUTH_EMAIL_ALLOWLIST = [INBOX]
    settings.IS_PRODUCTION = True
    with pytest.raises(CommandError):
        call_command('qa_receipt_inbox', country='IN')
    settings.IS_PRODUCTION = False
    User.objects.create_user(phone_number='+919000000099', role='rider', email=INBOX.upper())
    with pytest.raises(CommandError):
        call_command('qa_receipt_inbox', country='IN')


def test_the_inbox_is_borrowed_from_rider_31_and_restored(settings, riders, capsys):
    settings.AUTH_EMAIL_ALLOWLIST = [INBOX]
    User.objects.create_user(id=31, phone_number='+919000000031', role='rider', email=INBOX, email_verified_at='2026-12-01T00:00Z')
    call_command('qa_receipt_inbox', country='US')
    assert User.objects.get(pk=71).email == INBOX and User.objects.get(pk=31).email is None
    call_command('qa_receipt_inbox', restore=True)
    assert User.objects.get(pk=31).email == INBOX and User.objects.get(pk=31).email_verified_at is not None
    assert User.objects.get(pk=71).email is None
    assert INBOX not in capsys.readouterr().out
    with pytest.raises(CommandError):
        call_command('qa_receipt_inbox')  # a country or --restore is required

