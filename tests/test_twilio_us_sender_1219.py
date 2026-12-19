"""US sign-in texts on Twilio (19 Dec): SaaradhiGo sends only from its own 208 number.

The Twilio account also holds another product's number, so every send names From explicitly,
and a from-number outside the allowed area codes or on the blocked list is refused before any
HTTP call and stops a production boot. No test reaches the network; no message names a number.
"""

import logging
from unittest import mock

import pytest

from notifications_support import block_the_network  # noqa: F401
from servers.notifications.providers.base import PermanentProviderError
from test_production_boot_guards import _boot

OURS = '+12085550100'
OTHER_PRODUCT = '+12085550199'
NOT_TREASURE_VALLEY = '+12125550100'


@pytest.fixture
def twilio(settings):
    settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN = 'ACtest', 'test-token'
    settings.TWILIO_FROM_NUMBER = OURS
    settings.TWILIO_MESSAGING_SERVICE_SID = ''
    settings.TWILIO_ALLOWED_FROM_AREA_CODES = ['208']
    settings.TWILIO_BLOCKED_FROM_NUMBERS = [OTHER_PRODUCT]
    return settings


def _send():
    from types import SimpleNamespace

    from integrations.sms.twilio import TwilioSms
    reply = mock.Mock(status_code=201, json=lambda: {'sid': 'SM1', 'status': 'queued'})
    with mock.patch('integrations.sms.twilio.requests.post', return_value=reply) as post:
        TwilioSms().send(SimpleNamespace(to_phone='+12085550142', body='Hi'))
    return post


def test_from_is_always_sent(twilio):
    assert _send().call_args.kwargs['data']['From'] == OURS


def test_from_is_sent_with_a_messaging_service_too(twilio):
    twilio.TWILIO_MESSAGING_SERVICE_SID = 'MGtest'
    data = _send().call_args.kwargs['data']
    assert data['From'] == OURS and data['MessagingServiceSid'] == 'MGtest'


@pytest.mark.parametrize('number, blocked', [
    (NOT_TREASURE_VALLEY, []),         # not 208
    ('2085550100', []),                # not E.164
    ('+442085550100', []),             # not +1
    ('', []),                          # missing: a Messaging Service alone is not enough
    (OTHER_PRODUCT, [OTHER_PRODUCT]),  # the other product's number
    (OTHER_PRODUCT, ['208-555-0199']),  # blocked entry written loosely
])
def test_a_wrong_from_number_is_refused_before_any_http_call(twilio, caplog, number, blocked):
    twilio.TWILIO_FROM_NUMBER = number
    twilio.TWILIO_BLOCKED_FROM_NUMBERS = blocked
    twilio.TWILIO_MESSAGING_SERVICE_SID = 'MGtest'
    with caplog.at_level(logging.DEBUG), \
            mock.patch('integrations.sms.twilio.requests.post') as post, \
            pytest.raises(PermanentProviderError) as exc:
        _send()
    post.assert_not_called()
    assert 'from-number not' in str(exc.value)
    for digits in ('5550100', '5550199'):
        assert digits not in str(exc.value) and digits not in caplog.text


@pytest.mark.django_db
def test_the_sign_in_task_refuses_without_the_number_in_its_result_or_logs(twilio, caplog):
    from base import sms_templates
    from servers.notifications.direct import sms as direct_sms

    twilio.SMS_DIRECT_PROVIDERS = {'IN': 'msg91', 'US': 'twilio'}
    twilio.SMS_TEST_ALLOWLIST_ENFORCED = False
    twilio.TWILIO_FROM_NUMBER = OTHER_PRODUCT
    ref = direct_sms.stash_sms_message(sms_templates.render('otp', otp='111222'),
                                       kind='otp', values={'otp': '111222'})
    with caplog.at_level(logging.DEBUG), \
            mock.patch('integrations.sms.twilio.requests.post') as post:
        result = direct_sms.send_sms_task.run('+12085550142', ref)
    post.assert_not_called()
    assert result['terminal'] is True and result['error'] == 'Twilio from-number not allowed'
    assert '5550199' not in caplog.text and '5550142' not in caplog.text


@pytest.mark.django_db
def test_qa_allowlist_still_blocks_a_us_number_routed_to_twilio(twilio, caplog):
    from base import sms_templates
    from servers.notifications.direct import sms as direct_sms

    twilio.SMS_DIRECT_PROVIDERS = {'IN': 'msg91', 'US': 'twilio'}
    twilio.SMS_TEST_ALLOWLIST_ENFORCED = True
    twilio.NOTIFY_TEST_RECIPIENTS = []
    twilio.SMS_TEST_RECIPIENTS = ['+12085550143']
    ref = direct_sms.stash_sms_message(sms_templates.render('otp', otp='111222'),
                                       kind='otp', values={'otp': '111222'})
    with caplog.at_level(logging.DEBUG), \
            mock.patch('integrations.sms.twilio.requests.post') as post:
        result = direct_sms.send_sms_task.run('+12085550142', ref)
    post.assert_not_called()
    assert result == {'success': False, 'error': 'not on test allowlist', 'terminal': True}
    assert '5550142' not in caplog.text


# --- the production boot guard (real boots in a subprocess) ------------------------------------

def test_production_boots_with_our_208_number_and_twilio_routed():
    rc, out = _boot(TWILIO_FROM_NUMBER=OURS, TWILIO_BLOCKED_FROM_NUMBERS=OTHER_PRODUCT,
                    SMS_DIRECT_PROVIDERS='{"US": "twilio"}')
    assert rc == 0 and 'BOOT_OK' in out, out[-3000:]


@pytest.mark.parametrize('overrides', [
    {'TWILIO_FROM_NUMBER': NOT_TREASURE_VALLEY},
    {'TWILIO_FROM_NUMBER': OTHER_PRODUCT, 'TWILIO_BLOCKED_FROM_NUMBERS': f'+15550000000,{OTHER_PRODUCT}'},
    {'TWILIO_FROM_NUMBER': None, 'SMS_DIRECT_PROVIDERS': '{"US": "twilio"}'},
], ids=['not-208', 'blocked', 'twilio-routed-without-number'])
def test_production_refuses_to_boot_with_a_wrong_from_number(overrides):
    rc, out = _boot(**overrides)
    assert rc != 0, 'production booted with a wrong Twilio from-number'
    assert 'Twilio from-number not' in out
    assert '5550100' not in out and '5550199' not in out


# --- review fixes: pasted blocked lists, malformed entries, Twilio Voice -----------------------

@pytest.mark.parametrize('raw', [f'{OTHER_PRODUCT}\n+12085550188', f'+12085550188;{OTHER_PRODUCT}',
                                 f' +12085550188 ,\t{OTHER_PRODUCT} '])
def test_a_pasted_blocked_list_still_blocks(raw):
    from base.twilio_sender import NOT_ALLOWED, from_number_problem, parse_list
    assert from_number_problem(OTHER_PRODUCT, ['208'], parse_list(raw)) == NOT_ALLOWED
    assert from_number_problem(OURS, ['208'], parse_list(raw)) == ''


@pytest.mark.parametrize('blocked', [['+120855501'], ['+120855501991234'], ['n/a']])
def test_a_malformed_blocked_list_fails_closed(twilio, blocked):
    twilio.TWILIO_BLOCKED_FROM_NUMBERS = blocked
    with mock.patch('integrations.sms.twilio.requests.post') as post, \
            pytest.raises(PermanentProviderError, match='from-number not allowed'):
        _send()
    post.assert_not_called()


@pytest.mark.parametrize('number, blocked', [(NOT_TREASURE_VALLEY, []), (OTHER_PRODUCT, [OTHER_PRODUCT]),
                                             (OURS, ['12345'])])
def test_twilio_voice_refuses_a_wrong_caller_id_before_any_http_call(twilio, number, blocked):
    from integrations.voice.twilio_voice import TwilioVoice
    from servers.callbridge.providers import CallingUnavailable
    twilio.TWILIO_VOICE_NUMBER = number
    twilio.TWILIO_BLOCKED_FROM_NUMBERS = blocked
    with mock.patch('integrations.voice.twilio_voice.requests.post') as post, \
            pytest.raises(CallingUnavailable) as exc:
        TwilioVoice()
    post.assert_not_called()
    assert 'from-number not allowed' in str(exc.value) and '555' not in str(exc.value)


def test_twilio_voice_accepts_our_208_number(twilio):
    from integrations.voice.twilio_voice import TwilioVoice
    twilio.TWILIO_VOICE_NUMBER = OURS
    assert TwilioVoice().number == OURS


@pytest.mark.parametrize('overrides', [
    {'TWILIO_FROM_NUMBER': OURS, 'TWILIO_BLOCKED_FROM_NUMBERS': '+1208555'},
    {'TWILIO_FROM_NUMBER': OTHER_PRODUCT, 'TWILIO_BLOCKED_FROM_NUMBERS': f'+15550000000\n{OTHER_PRODUCT}'},
    {'TWILIO_VOICE_NUMBER': NOT_TREASURE_VALLEY},
    {'TWILIO_VOICE_NUMBER': OTHER_PRODUCT, 'TWILIO_BLOCKED_FROM_NUMBERS': OTHER_PRODUCT},
    {'TWILIO_VOICE_NUMBER': None, 'CALL_BRIDGE_PROVIDERS': '{"US": "twilio"}'},
], ids=['malformed-blocked', 'newline-blocked', 'voice-not-208', 'voice-blocked', 'voice-routed-no-number'])
def test_production_boot_catches_the_review_cases(overrides):
    rc, out = _boot(**overrides)
    assert rc != 0, 'production booted with a wrong Twilio number'
    assert 'Twilio from-number not' in out
    assert '5550100' not in out and '5550199' not in out


def test_production_boots_with_our_voice_number_and_padded_sms_number():
    rc, out = _boot(TWILIO_FROM_NUMBER=f' {OURS}\n', TWILIO_VOICE_NUMBER=OURS,
                    CALL_BRIDGE_PROVIDERS='{"US": "twilio"}', TWILIO_BLOCKED_FROM_NUMBERS=OTHER_PRODUCT)
    assert rc == 0 and 'BOOT_OK' in out, out[-3000:]
