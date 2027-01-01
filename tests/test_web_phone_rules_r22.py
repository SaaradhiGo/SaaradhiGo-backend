"""Round 22 (owner), website phone rules, the same as the apps.

4. Sign-in codes: India any +91 gets a real code (same limits); US only the fixed test numbers
   until Twilio. A number this environment cannot text is told so at once, never "code sent".
5. Booking after email sign-in: the rider's own number is accepted once a code proves it. An
   older, empty rider account holding it gives it up; one with history keeps it and the rider is
   told to sign in with that number (never a dead end).
Fake numbers only; no text is ever sent."""
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from servers.admin_audit.models import AdminAuditLog
from servers.auth_user import phone_proof
from servers.auth_user.phone_identity import is_placeholder_phone, placeholder_phone
from servers.notifications.direct import sms as direct_sms

pytestmark = pytest.mark.django_db
User = get_user_model()

IN_NUMBER = '+919888000722'
US_NUMBER = '+12125550722'


@pytest.fixture
def qa(settings):
    settings.SMS_TEST_ALLOWLIST_ENFORCED = True
    settings.NOTIFY_TEST_RECIPIENTS = []
    settings.SMS_TEST_RECIPIENTS = []
    settings.SMS_OTP_OPEN_COUNTRIES = frozenset({'IN'})
    settings.TEST_PHONE_NUMBERS = {'+12085550999': '424242'}
    direct_sms.cache.clear()
    return settings


def _otp(phone):
    with mock.patch.object(direct_sms, 'send_sms', return_value='t-1') as send:
        res = APIClient().post('/api/v1/auth/otp/', {'phone_number': phone, 'role': 'rider'}, format='json')
    return res, send


class TestSignInCodes:
    def test_any_india_number_gets_a_real_code(self, qa):
        res, send = _otp(IN_NUMBER)
        assert res.status_code == 200
        send.assert_called_once()

    def test_a_us_number_off_the_list_is_told_now_and_nothing_is_sent(self, qa):
        res, send = _otp(US_NUMBER)
        assert res.status_code == 403
        err = res.json()['error']
        assert err['code'] == 'SMS_NOT_AVAILABLE'
        assert err['message'] == "Codes by text aren't available for US numbers yet. Sign in with your email and password."
        assert 'test number' not in err['message']
        send.assert_not_called()

    def test_a_us_fixed_test_number_still_gets_its_code(self, qa):
        res, send = _otp('+12085550999')
        assert res.status_code == 200
        send.assert_not_called()  # the fixed code, no text

    def test_production_texts_anyone(self, qa):
        qa.SMS_TEST_ALLOWLIST_ENFORCED = False
        assert direct_sms.otp_can_reach(US_NUMBER) is True


def _email_rider(tag):
    return User.objects.create_user(phone_number=placeholder_phone(), role='rider', email=f'{tag}@example.test')


def _change(user, phone):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
    return c.post('/api/v1/auth/phone/change/', {'phone_number': phone,
                                                  'phone_proof': phone_proof.issue(phone, 'rider')}, format='json')


class TestOwnNumberAfterEmailSignIn:
    def test_a_free_number_is_taken(self):
        rider = _email_rider('a')
        res = _change(rider, IN_NUMBER)
        assert res.status_code == 200, res.content
        rider.refresh_from_db()
        assert rider.phone_number == IN_NUMBER

    def test_an_empty_rider_account_gives_the_number_up_audited(self):
        old = User.objects.create_user(phone_number=IN_NUMBER, role='rider')
        rider = _email_rider('b')
        res = _change(rider, IN_NUMBER)
        assert res.status_code == 200, res.content
        rider.refresh_from_db()
        old.refresh_from_db()
        assert rider.phone_number == IN_NUMBER
        assert is_placeholder_phone(old.phone_number)
        assert AdminAuditLog.objects.filter(action='phone_released_to_verified_owner', target_id=str(old.pk)).exists()

    def test_an_account_with_a_trip_keeps_it_and_the_rider_may_sign_in_with_it(self):
        from servers.ride.models import Trip, TripStatus

        old = User.objects.create_user(phone_number=IN_NUMBER, role='rider')
        Trip.objects.create(user_id=old, status_id=TripStatus.objects.get_or_create(status_code='cancelled')[0],
                            pickup_lat=17.4, pickup_long=78.4, destination_lat=17.5, destination_long=78.5)
        rider = _email_rider('c')
        res = _change(rider, IN_NUMBER)
        assert res.status_code == 400
        err = res.json()['error']
        assert err['code'] == 'AUTH_PHONE_TAKEN' and err['can_sign_in_with_phone'] is True
        assert 'Sign in with this number' in err['message']
        old.refresh_from_db()
        assert old.phone_number == IN_NUMBER

    def test_a_driver_number_is_never_moved(self):
        User.objects.create_user(phone_number=IN_NUMBER, role='driver')
        rider = _email_rider('d')
        res = _change(rider, IN_NUMBER)
        assert res.status_code == 400
        assert res.json()['error']['can_sign_in_with_phone'] is False
