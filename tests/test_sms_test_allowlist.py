"""Outside production a direct SMS reaches only a test number (18 Dec, before MSG91 goes live on QA).

Same idea as AUTH_EMAIL_ALLOWLIST: QA holds real-looking numbers, so a QA sign-in code or trip
share must never text a stranger. Fake numbers and fake ids only.
"""

from unittest import mock

import pytest

from base import sms_templates
from servers.notifications.direct import sms as direct_sms

ALLOWED = '+919888000401'
STRANGER = '+919888000402'


@pytest.fixture
def qa(settings):
    settings.SMS_TEST_ALLOWLIST_ENFORCED = True
    settings.NOTIFY_TEST_RECIPIENTS = []
    settings.SMS_TEST_RECIPIENTS = [ALLOWED]
    settings.SMS_DIRECT_PROVIDERS = {}
    settings.MSG91_AUTH_KEY = 'test-key'
    settings.MSG91_FLOW_IDS = {'otp': 'flow-otp'}
    settings.MSG91_DLT_TEMPLATE_IDS = {'otp': '1707000000000000001'}
    return settings


def _send(phone):
    ref = direct_sms.stash_sms_message(sms_templates.render('otp', otp='111222'), kind='otp',
                                       values={'otp': '111222'})
    client = mock.Mock()
    client.publish.return_value = {'MessageId': 'm-1'}
    with mock.patch.object(direct_sms, 'get_sns_client', return_value=client), \
            mock.patch('integrations.sms.msg91._post', return_value={'message': 'r-1'}) as post:
        result = direct_sms.send_sms_task.run(phone, ref)
    return result, client, post, ref


def test_a_number_not_on_the_list_is_never_texted(qa, caplog):
    with caplog.at_level('WARNING'):
        result, client, post, ref = _send(STRANGER)
    assert result == {'success': False, 'error': 'not on test allowlist', 'terminal': True}
    post.assert_not_called()
    client.publish.assert_not_called()
    assert direct_sms.cache.get(f'{direct_sms.SMS_MESSAGE_CACHE_PREFIX}{ref}') is None
    assert '9888000402' not in caplog.text and '111222' not in caplog.text


def test_a_us_number_not_on_the_list_never_reaches_sns(qa):
    result, client, post, _ = _send('+12125550401')
    assert result['error'] == 'not on test allowlist'
    client.publish.assert_not_called()


@pytest.mark.parametrize('listed', ['SMS_TEST_RECIPIENTS', 'NOTIFY_TEST_RECIPIENTS'])
def test_a_listed_number_is_texted(qa, listed):
    qa.SMS_TEST_RECIPIENTS = []
    setattr(qa, listed, ['+91 98880 00401'])  # spaces are normalised away
    result, _, post, _ = _send(ALLOWED)
    assert result == {'success': True, 'message_id': 'r-1'}
    post.assert_called_once()


def test_an_empty_list_texts_nobody(qa):
    qa.SMS_TEST_RECIPIENTS = []
    result, _, post, _ = _send(ALLOWED)
    assert result['error'] == 'not on test allowlist'
    post.assert_not_called()


def test_production_texts_anyone(qa):
    qa.SMS_TEST_ALLOWLIST_ENFORCED = False
    result, _, post, _ = _send(STRANGER)
    assert result['success'] is True
    post.assert_called_once()


def test_the_gate_is_on_unless_production():
    import pathlib
    source = (pathlib.Path(__file__).resolve().parent.parent / 'base' / 'settings.py').read_text('utf-8')
    assert 'SMS_TEST_ALLOWLIST_ENFORCED = not IS_PRODUCTION' in source


def test_the_gate_is_on_when_the_setting_is_missing(qa):
    del qa.SMS_TEST_ALLOWLIST_ENFORCED
    result, _, post, _ = _send(STRANGER)
    assert result['error'] == 'not on test allowlist'
    post.assert_not_called()


def test_an_entry_with_no_digits_allows_nothing(qa):
    qa.SMS_TEST_RECIPIENTS = ['n/a']
    from servers.notifications.config import test_recipients
    assert test_recipients() == set()
