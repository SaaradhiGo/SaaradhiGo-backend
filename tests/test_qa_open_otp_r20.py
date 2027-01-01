"""Round 20 (owner): QA texts India sign-in codes to any +91 number, with guards.

Only sign-in codes open up; trip shares, SOS, pages and marketing stay allowlist-only outside
production. US stays allowlist / fixed test numbers. Per number: 5 codes an hour, 20 a day.
Tests never send a real text. Fake numbers only.
"""

from unittest import mock

import pytest
from django.conf import settings as dj_settings

from base import sms_templates
from base.throttles import OtpRequestDailyThrottle, OtpRequestThrottle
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


def test_the_per_number_limits_are_5_an_hour_and_20_a_day():
    rates = dj_settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']
    assert rates['otp_request'] == '5/hour'
    assert rates['otp_request_daily'] == '20/day'
    assert OtpRequestDailyThrottle().parse_rate('20/day') == (20, 86400)


@pytest.mark.parametrize('typed', ['+919888000502', '+91 98880 00502', '+91-9888-000502'])
def test_the_limits_count_one_number_however_it_is_typed(typed):
    req = mock.Mock()
    req.data = {'phone_number': typed}
    for cls in (OtpRequestThrottle, OtpRequestDailyThrottle):
        key = cls().get_cache_key(req, None)
        assert key.endswith('919888000502')


def test_a_fixed_test_number_is_never_texted_and_never_throttled(settings):
    settings.TEST_PHONE_NUMBERS = {STRANGER_IN: '123456'}
    req = mock.Mock()
    req.data = {'phone_number': STRANGER_IN}
    assert OtpRequestDailyThrottle().get_cache_key(req, None) is None
