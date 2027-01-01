"""Round 20 (owner): QA texts India sign-in codes to any +91 number, with guards.

Only sign-in codes open up; trip shares, SOS, pages and marketing stay allowlist-only outside
production. US stays allowlist / fixed test numbers. Per number: 5 codes an hour, 20 a day.
Tests never send a real text. Fake numbers only.
"""

from unittest import mock

import pytest
from django.conf import settings as dj_settings

from base import sms_templates
from base.throttles import OtpRequestThrottle
from servers.notifications.direct import sms as direct_sms

STRANGER_IN = '+919888000502'
STRANGER_US = '+12125550502'


@pytest.fixture
def qa(settings):
    settings.SMS_TEST_ALLOWLIST_ENFORCED = True
    settings.NOTIFY_TEST_RECIPIENTS = []
    settings.SMS_TEST_RECIPIENTS = []
    settings.SMS_OTP_OPEN_COUNTRIES = frozenset({'IN'})
    settings.SMS_OTP_OPEN_DAILY_CAP = 200
    settings.SMS_DIRECT_PROVIDERS = {}
    settings.MSG91_AUTH_KEY = 'test-key'
    settings.MSG91_FLOW_IDS = {'otp_in': 'flow-otp', 'otp': 'flow-otp', 'trip_share_in': 'flow-share'}
    settings.MSG91_DLT_TEMPLATE_IDS = {'otp_in': '1707000000000000001', 'otp': '1707000000000000001',
                                       'trip_share_in': '1707000000000000002'}
    direct_sms.cache.clear()
    return settings


def _send(phone, kind):
    text = sms_templates.render(kind, otp='111222') if kind.startswith('otp') else 'Trip link'
    ref = direct_sms.stash_sms_message(text, kind=kind, values={'otp': '111222'})
    client = mock.Mock()
    client.publish.return_value = {'MessageId': 'm-1'}
    with mock.patch.object(direct_sms, 'get_sns_client', return_value=client), \
            mock.patch('integrations.sms.msg91._post', return_value={'message': 'r-1'}) as post:
        result = direct_sms.send_sms_task.run(phone, ref)
    return result, client, post


def test_an_india_sign_in_code_reaches_a_number_off_the_list(qa):
    result, _, post = _send(STRANGER_IN, 'otp_in')
    assert result == {'success': True, 'message_id': 'r-1'}
    post.assert_called_once()


def test_other_india_texts_stay_allowlist_only(qa):
    assert direct_sms.sms_recipient_allowed(STRANGER_IN, 'trip_share_in') is False
    assert direct_sms.sms_recipient_allowed(STRANGER_IN, 'sos_emergency') is False
    assert direct_sms.sms_recipient_allowed(STRANGER_IN, '') is False


def test_us_sign_in_codes_stay_on_the_list(qa):
    result, client, post = _send(STRANGER_US, 'otp')
    assert result['error'] == 'not on test allowlist'
    post.assert_not_called()
    client.publish.assert_not_called()


def test_without_the_setting_nothing_opens(qa):
    qa.SMS_OTP_OPEN_COUNTRIES = frozenset()
    result, _, post = _send(STRANGER_IN, 'otp_in')
    assert result['error'] == 'not on test allowlist'
    post.assert_not_called()


def test_the_daily_cost_cap_stops_open_codes(qa, caplog):
    qa.SMS_OTP_OPEN_DAILY_CAP = 2
    assert direct_sms.sms_recipient_allowed('+919888000511', 'otp_in')
    assert direct_sms.sms_recipient_allowed('+919888000512', 'otp_in')
    with caplog.at_level('WARNING'):
        assert direct_sms.sms_recipient_allowed('+919888000513', 'otp_in') is False
    assert 'open_otp_daily_cap' in caplog.text and '9888000513' not in caplog.text


def test_an_allowlisted_number_is_not_counted_against_the_cap(qa):
    qa.SMS_OTP_OPEN_DAILY_CAP = 0
    qa.SMS_TEST_RECIPIENTS = [STRANGER_IN]
    assert direct_sms.sms_recipient_allowed(STRANGER_IN, 'otp_in')


def test_tests_never_open_real_texts():
    # base/settings.py forces it empty whenever pytest runs, whatever the environment says.
    assert dj_settings.SMS_OTP_OPEN_COUNTRIES == frozenset()


def test_the_per_number_limits_are_5_an_hour_and_20_a_day(settings):
    assert dj_settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['otp_request'] == '5/hour'
    settings.IS_PRODUCTION = False
    direct_sms.cache.clear()
    for _ in range(19):
        direct_sms.count_otp_sent('+91 98880 00521')
    assert direct_sms.otp_daily_limit_reached('+919888000521') is False
    direct_sms.count_otp_sent('+919888000521')
    assert direct_sms.otp_daily_limit_reached('+91-9888-000521') is True
    assert direct_sms.otp_daily_limit_reached('+919888000522') is False


def test_the_daily_limit_never_applies_in_production(settings):
    settings.IS_PRODUCTION = True
    direct_sms.cache.clear()
    for _ in range(25):
        direct_sms.count_otp_sent('+919888000523')
    assert direct_sms.otp_daily_limit_reached('+919888000523') is False


def test_a_retried_message_counts_once_against_the_cost_cap(qa):
    qa.SMS_OTP_OPEN_DAILY_CAP = 1
    assert direct_sms.sms_recipient_allowed(STRANGER_IN, 'otp_in', 'ref-a')
    assert direct_sms.sms_recipient_allowed(STRANGER_IN, 'otp_in', 'ref-a')      # a Celery retry
    assert direct_sms.sms_recipient_allowed(STRANGER_IN, 'otp_in', 'ref-b') is False


@pytest.mark.parametrize('typed', ['+919888000502', '+91 98880 00502', '+91-9888-000502'])
def test_the_limits_count_one_number_however_it_is_typed(typed):
    req = mock.Mock()
    req.data = {'phone_number': typed}
    assert OtpRequestThrottle().get_cache_key(req, None).endswith('919888000502')


def test_a_fixed_test_number_is_never_texted_and_never_throttled(settings):
    settings.TEST_PHONE_NUMBERS = {STRANGER_IN: '123456'}
    req = mock.Mock()
    req.data = {'phone_number': STRANGER_IN}
    assert OtpRequestThrottle().get_cache_key(req, None) is None


@pytest.mark.django_db
def test_the_21st_real_code_of_the_day_is_refused_and_a_refusal_never_counts(settings):
    from rest_framework.test import APIClient

    settings.TEST_PHONE_NUMBERS = {}
    settings.IS_PRODUCTION = False
    direct_sms.cache.clear()
    phone = '+919888000531'
    for _ in range(19):
        direct_sms.count_otp_sent(phone)

    def post():
        with mock.patch('servers.notifications.direct.sms.send_sms_task.delay', return_value='task-1') as delay, \
                mock.patch('base.throttles._PhoneNumberRateThrottle.allow_request', return_value=True):
            r = APIClient().post('/api/v1/auth/otp/', {'phone_number': phone, 'role': 'rider'}, format='json')
        return r, delay

    r, delay = post()                              # the 20th code is sent and counted
    assert r.status_code == 200, r.content
    delay.assert_called_once()
    for _ in range(3):                             # then refused; refusals are not counted
        r, delay = post()
        assert r.status_code == 429 and r.json()['error']['code'] == 'AUTH_OTP_DAILY_LIMIT'
        delay.assert_not_called()
    assert int(direct_sms.cache.get(direct_sms._otp_daily_key(phone))) == 20
