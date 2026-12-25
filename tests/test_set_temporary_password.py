"""set_temporary_password (owner, 24 Dec): a temporary password from an environment variable,
the new password asked for first at sign-in, then the authenticator QR code, then a token.
Nothing secret is printed or audited."""

from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError

from base import ops_mfa
from servers.admin_audit.models import AdminAuditLog
from test_create_operator import ACTOR_EMAIL, NEW_PASSWORD, _code, _login, actor  # noqa: F401

User = get_user_model()
pytestmark = pytest.mark.django_db

TEMP = 'Temporary-Quartz-4410-river'
EMAIL = 'staff.temp@saaradhigo.test'


@pytest.fixture(autouse=True)
def _env(settings, monkeypatch):
    settings.OPS_LOGIN_MAX_ATTEMPTS = 50
    settings.OPS_LOGIN_MAX_ATTEMPTS_PER_IP = 500
    settings.ADMIN_MFA_REQUIRED = True
    monkeypatch.setenv('QA_TEMP_PASSWORD', TEMP)
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def operator(db):
    return User.objects.create_user(phone_number='+919741000055', username='+919741000055', email=EMAIL,
                                    password='Old-Password-For-Tests-1', full_name='Staff Temp',
                                    role='admin', is_staff=True)


def _run(**kw):
    out = StringIO()
    kw.setdefault('actor_email', ACTOR_EMAIL)
    kw.setdefault('reason', 'Owner request: temporary password')
    call_command('set_temporary_password', stdout=out, **kw)
    return out.getvalue()


def test_the_password_is_set_never_printed_and_never_audited(operator):
    out = _run(user_id=operator.pk)
    operator.refresh_from_db()
    assert operator.check_password(TEMP) and operator.must_change_password
    assert TEMP not in out and 'authenticator pending: yes' in out
    row = AdminAuditLog.objects.filter(action='operator_temporary_password').get()
    assert TEMP not in str(row.after) and row.after['must_change_password'] is True


def test_first_sign_in_asks_new_password_then_qr_then_signs_in(operator):
    _run(user_id=operator.pk)
    first = _login(email=EMAIL, password=TEMP)
    assert first.json()['error']['code'] == 'AUTH_PASSWORD_CHANGE_REQUIRED'
    same = _login(email=EMAIL, password=TEMP, new_password=TEMP)
    assert same.json()['error']['code'] == 'AUTH_PASSWORD_WEAK'
    second = _login(email=EMAIL, password=TEMP, new_password=NEW_PASSWORD)
    assert second.json()['error']['code'] == 'AUTH_MFA_REQUIRED'
    assert second.json()['error']['setup']['otpauth_uri'].startswith('otpauth://')
    operator.refresh_from_db()
    assert operator.must_change_password and operator.check_password(TEMP)  # nothing saved yet
    device = ops_mfa.pending_totp_device(operator)
    done = _login(email=EMAIL, password=TEMP, new_password=NEW_PASSWORD, mfa_code=_code(device))
    assert done.status_code == 200, done.content[:300]
    operator.refresh_from_db()
    assert operator.check_password(NEW_PASSWORD) and not operator.must_change_password
    assert ops_mfa.has_device(operator)


def test_an_enrolled_operator_still_proves_the_code_before_the_change(operator):
    device, _ = ops_mfa.enroll_totp(operator)
    device.confirmed = True
    device.save()
    _run(user_id=operator.pk)
    r = _login(email=EMAIL, password=TEMP)
    assert r.json()['error']['code'] == 'AUTH_MFA_REQUIRED'
    assert 'setup' not in r.json()['error']


def test_with_two_step_off_only_the_new_password_is_asked(operator, settings):
    settings.ADMIN_MFA_REQUIRED = False
    assert 'authenticator pending: no' in _run(user_id=operator.pk)
    assert _login(email=EMAIL, password=TEMP).json()['error']['code'] == 'AUTH_PASSWORD_CHANGE_REQUIRED'
    assert _login(email=EMAIL, password=TEMP, new_password=NEW_PASSWORD).status_code == 200


def test_create_makes_an_operator_with_no_role(db):
    out = _run(create='new.staff@saaradhigo.test', name='New Staff', phone='+919741000066')
    user = User.objects.get(email='new.staff@saaradhigo.test')
    assert f'user id {user.pk}' in out and not user.is_superuser and user.must_change_password
    assert not user.admin_assignments.exists()
    with pytest.raises(CommandError):
        _run(create='new.staff@saaradhigo.test', name='New Staff', phone='+919741000067')


def test_refusals(operator, monkeypatch):
    monkeypatch.setenv('QA_TEMP_PASSWORD', 'short')
    with pytest.raises(CommandError):
        _run(user_id=operator.pk)
    monkeypatch.setenv('QA_TEMP_PASSWORD', TEMP)
    rider = User.objects.create_user(phone_number='+919741000099', username='+919741000099',
                                     email='rider.x@saaradhigo.test', role='rider')
    with pytest.raises(CommandError):
        _run(user_id=rider.pk)
    operator.refresh_from_db()
    assert not operator.must_change_password


def test_a_temporary_password_expires_after_72_hours(operator):
    from datetime import timedelta

    from django.utils import timezone

    _run(user_id=operator.pk)
    User.objects.filter(pk=operator.pk).update(temporary_password_set_at=timezone.now() - timedelta(hours=73))
    r = _login(email=EMAIL, password=TEMP, new_password=NEW_PASSWORD)
    assert r.json()['error']['code'] == 'AUTH_TEMP_PASSWORD_EXPIRED'
    operator.refresh_from_db()
    assert operator.check_password(TEMP) and operator.must_change_password
