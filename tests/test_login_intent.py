"""`/auth/login/` with `intent` and `phone_proof` (sign-in vs sign-up on the apps' sign-in screen).

The owner's rule (20 Dec 2026): a number typed under *Sign in* that has no account must
lead into sign-up, not silently create an account. The answer comes only after the code
is proved, so it tells the caller nothing about numbers they do not hold.
"""

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from servers.auth_user import phone_proof

pytestmark = pytest.mark.django_db

User = get_user_model()

OTP = '/api/v1/auth/otp/'
VERIFY = '/api/v1/auth/otp/verify/'
LOGIN = '/api/v1/auth/login/'

# QA test phones from settings_ci: fixed codes, no SMS.
PHONE, CODE = '+919999000001', '100001'
OTHER, OTHER_CODE = '+919999000002', '100002'


def _code(r):
    return r.json()['error']['code']


def _send(client, phone, role='rider'):
    assert client.post(OTP, {'phone_number': phone, 'role': role}, format='json').status_code == 200


def _login(client, **body):
    return client.post(LOGIN, body, format='json')


class TestSignInNeverCreates:
    def test_unknown_number_gets_not_found_and_a_proof_and_nothing_is_created(self):
        c = APIClient()
        _send(c, PHONE)
        r = _login(c, phone_number=PHONE, otp=CODE, intent='sign_in')
        assert r.status_code == 404
        assert _code(r) == 'AUTH_ACCOUNT_NOT_FOUND'
        assert r.json()['data']['phone_proof']
        assert r.json()['data']['expires_in'] > 0
        assert not User.objects.filter(phone_number=PHONE).exists()

    def test_the_proof_from_not_found_finishes_sign_up_without_a_second_code(self):
        c = APIClient()
        _send(c, PHONE, role='driver')
        proof = _login(c, phone_number=PHONE, otp=CODE, intent='sign_in').json()['data']['phone_proof']
        r = _login(c, phone_number=PHONE, phone_proof=proof, role='driver', intent='sign_up')
        assert r.status_code == 200, r.json()
        assert r.json()['data']['token']
        user = User.objects.get(phone_number=PHONE)
        assert user.role == 'driver'
        assert hasattr(user, 'driver')

    def test_wrong_code_under_sign_in_says_wrong_code_not_no_account(self):
        c = APIClient()
        _send(c, PHONE)
        r = _login(c, phone_number=PHONE, otp='000000', intent='sign_in')
        assert _code(r) == 'AUTH_INVALID_OTP'

    def test_existing_account_signs_in_normally(self):
        c = APIClient()
        _send(c, PHONE)
        assert _login(c, phone_number=PHONE, otp=CODE, intent='sign_up').status_code == 200
        _send(c, PHONE)
        r = _login(c, phone_number=PHONE, otp=CODE, intent='sign_in')
        assert r.status_code == 200
        assert r.json()['data']['token']


class TestPhoneProofInPlaceOfCode:
    def test_proof_from_verify_creates_the_account_for_sign_up(self):
        c = APIClient()
        _send(c, PHONE)
        proof = c.post(VERIFY, {'phone_number': PHONE, 'otp': CODE}, format='json').json()['data']['phone_proof']
        r = _login(c, phone_number=PHONE, phone_proof=proof, role='rider', intent='sign_up')
        assert r.status_code == 200
        assert User.objects.get(phone_number=PHONE).role == 'rider'

    def test_a_proof_is_single_use(self):
        c = APIClient()
        proof = phone_proof.issue(PHONE, 'rider')
        assert _login(c, phone_number=PHONE, phone_proof=proof, role='rider').status_code == 200
        r = _login(c, phone_number=PHONE, phone_proof=proof, role='rider')
        assert _code(r) == phone_proof.USED

    def test_another_numbers_proof_is_refused(self):
        r = _login(APIClient(), phone_number=PHONE, phone_proof=phone_proof.issue(OTHER, 'rider'), role='rider')
        assert _code(r) == phone_proof.INVALID
        assert not User.objects.filter(phone_number=PHONE).exists()

    def test_a_proof_for_another_role_is_refused(self):
        r = _login(APIClient(), phone_number=PHONE, phone_proof=phone_proof.issue(PHONE, 'rider'), role='driver')
        assert _code(r) == phone_proof.INVALID

    def test_a_privileged_role_is_refused_before_the_proof_is_read(self):
        r = _login(APIClient(), phone_number=PHONE, phone_proof=phone_proof.issue(PHONE, 'admin'), role='admin')
        assert _code(r) == 'AUTH_INVALID_ROLE'
        assert not User.objects.filter(phone_number=PHONE).exists()

    def test_a_forged_proof_is_refused(self):
        r = _login(APIClient(), phone_number=PHONE, phone_proof='forged:proof:sig', role='rider')
        assert _code(r) == phone_proof.INVALID


class TestOldAppsUnchanged:
    def test_no_intent_still_creates_on_first_use(self):
        c = APIClient()
        _send(c, OTHER)
        r = _login(c, phone_number=OTHER, otp=OTHER_CODE)
        assert r.status_code == 200
        assert User.objects.filter(phone_number=OTHER).exists()

    def test_unknown_intent_is_refused(self):
        r = _login(APIClient(), phone_number=PHONE, otp=CODE, intent='maybe')
        assert _code(r) == 'AUTH_INVALID_INTENT'

    def test_no_code_and_no_proof_still_asks_for_the_code(self):
        r = _login(APIClient(), phone_number=PHONE)
        assert _code(r) == 'AUTH_OTP_REQUIRED'


class TestReviewFindings:
    """Independent review of PR #431, 20 Dec 2026."""

    def test_sign_in_with_a_proof_never_renews_it(self):
        c = APIClient()
        proof = phone_proof.issue(PHONE, 'rider')
        r = _login(c, phone_number=PHONE, phone_proof=proof, role='rider', intent='sign_in')
        assert r.status_code == 404
        assert _code(r) == 'AUTH_ACCOUNT_NOT_FOUND'
        assert 'data' not in r.json()
        # The original proof is still good for sign-up, exactly once.
        assert _login(c, phone_number=PHONE, phone_proof=proof, role='rider', intent='sign_up').status_code == 200

    def test_a_proof_spent_at_login_is_refused_at_email_register(self):
        c = APIClient()
        proof = phone_proof.issue(PHONE, 'rider')
        assert _login(c, phone_number=PHONE, phone_proof=proof, role='rider', intent='sign_up').status_code == 200
        r = c.post('/api/v1/auth/email/register/', {
            'full_name': 'Asha Rao', 'phone_number': PHONE, 'email': 'asha.spent@example.test',
            'password': 'Monsoon-Ferry-2026!', 'confirm_password': 'Monsoon-Ferry-2026!',
            'role': 'rider', 'phone_proof': proof}, format='json')
        assert _code(r) == phone_proof.USED

    def test_driver_app_on_a_rider_number_gets_role_mismatch_not_a_rider_session(self):
        c = APIClient()
        _send(c, PHONE, role='rider')
        assert _login(c, phone_number=PHONE, otp=CODE, intent='sign_up').status_code == 200
        r = _login(c, phone_number=PHONE, phone_proof=phone_proof.issue(PHONE, 'driver'),
                   role='driver', intent='sign_up')
        assert r.status_code == 409
        assert _code(r) == 'AUTH_ROLE_MISMATCH'
        assert 'token' not in r.json().get('data', {})

    def test_created_flag_tells_sign_up_from_sign_in(self):
        c = APIClient()
        _send(c, PHONE)
        assert _login(c, phone_number=PHONE, otp=CODE, intent='sign_up').json()['data']['created'] is True
        _send(c, PHONE)
        assert _login(c, phone_number=PHONE, otp=CODE, intent='sign_in').json()['data']['created'] is False

    def test_proof_path_refuses_an_inactive_account(self):
        User.objects.create_user(phone_number=PHONE, role='rider', is_active=False)
        r = _login(APIClient(), phone_number=PHONE, phone_proof=phone_proof.issue(PHONE, 'rider'),
                   role='rider', intent='sign_in')
        assert r.status_code == 403
        assert _code(r) == 'AUTH_ACCOUNT_INACTIVE'

    def test_proof_path_refuses_an_operator_with_the_generic_answer(self):
        from unittest import mock
        User.objects.create_user(phone_number=PHONE, role='rider')
        with mock.patch('base.permissions.is_operator', return_value=True):
            r = _login(APIClient(), phone_number=PHONE, phone_proof=phone_proof.issue(PHONE, 'rider'),
                       role='rider', intent='sign_in')
        assert _code(r) == 'AUTH_INVALID_OTP'
        assert 'token' not in r.json().get('data', {})
