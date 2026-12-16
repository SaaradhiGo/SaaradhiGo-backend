"""qa_push_test: one outcome line per user, never the token, refused on production."""
import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from integrations.push import fcm_direct

User = get_user_model()
pytestmark = pytest.mark.django_db
TOKEN = 'device-token-abc'


@pytest.fixture
def live(monkeypatch):
    sent = []
    monkeypatch.setattr(fcm_direct, 'ensure_initialised', lambda: None)
    monkeypatch.setattr(fcm_direct, 'is_initialised', lambda: True)
    monkeypatch.setattr(fcm_direct, 'send', lambda token, *a: sent.append(token) or 'id')
    return sent


def test_sends_to_each_user_and_never_prints_the_token(live, capsys):
    User.objects.create_user(id=69, phone_number='+919000000069', role='rider', fcm_token=TOKEN)
    User.objects.create_user(id=70, phone_number='+919000000070', role='driver')
    call_command('qa_push_test', user_ids=[69, 70, 999])
    out = capsys.readouterr().out
    assert live == [TOKEN]
    assert TOKEN not in out
    assert 'id=69 role=rider sent' in out
    assert 'id=70 role=driver no device token' in out
    assert 'id=999 role=- no such user' in out


def test_a_failed_send_reports_the_class_only(live, monkeypatch, capsys):
    User.objects.create_user(id=69, phone_number='+919000000069', role='rider', fcm_token=TOKEN)

    def boom(token, *a):
        raise fcm_direct.InvalidTokenError(token)
    monkeypatch.setattr(fcm_direct, 'send', boom)
    call_command('qa_push_test', user_ids=[69])
    out = capsys.readouterr().out
    assert 'failed (InvalidTokenError)' in out and TOKEN not in out


def test_refused_on_production(live, settings):
    settings.IS_PRODUCTION = True
    with pytest.raises(CommandError):
        call_command('qa_push_test', user_ids=[69])
    assert live == []


def test_reports_push_disabled_without_firebase(monkeypatch, capsys):
    User.objects.create_user(id=69, phone_number='+919000000069', role='rider', fcm_token=TOKEN)
    monkeypatch.setattr(fcm_direct, 'ensure_initialised', lambda: None)
    monkeypatch.setattr(fcm_direct, 'is_initialised', lambda: False)
    call_command('qa_push_test', user_ids=[69])
    assert 'id=69 role=rider push disabled' in capsys.readouterr().out
