"""Every OTP, SMS, push and email leaves through servers/notifications (14 Dec).

A source guard (no sender outside the module), each rewired path keeping its text and queue, and
India SMS going through MSG91 only (never SNS, 14 Dec) while US SMS is unchanged. Fake numbers and fake ids only.
"""

import ast
import pathlib
from unittest import mock

import pytest
from django.core.cache import cache

from base import sms_templates
from servers.notifications.direct import sms as direct_sms

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODULE = ROOT / 'servers' / 'notifications'

#: Names only the notifications module may touch (the task, its helpers, the vendor senders).
FORBIDDEN_NAMES = frozenset({
    'send_otp_via_sns', 'send_sms_task', 'stash_sms_message', 'publish_otp', 'get_sns_client',
    'fcm_direct', 'EmailMultiAlternatives', 'EmailMessage', 'send_mail', 'send_mass_mail',
    'mail_admins', 'mail_managers',
})
FORBIDDEN_MODULES = ('integrations.sms', 'integrations.push', 'integrations.email', 'django.core.mail')
#: The Django mail backend IS the SES transport the email gate hands messages to.
ALLOWED = {('base/email/backend.py', 'integrations.email'), ('base/email/backend.py', 'django.core.mail')}


def _offences(path):
    rel = path.relative_to(ROOT).as_posix()
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=rel)
    for node in ast.walk(tree):
        names, modules = [], []
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.Import):
            modules += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            modules.append(node.module or '')
            names += [a.name for a in node.names]
        for name in names:
            if name in FORBIDDEN_NAMES:
                yield f'{rel}:{node.lineno}: {name}'
        for module in modules:
            hit = next((m for m in FORBIDDEN_MODULES if module == m or module.startswith(m + '.')), None)
            if hit and (rel, hit) not in ALLOWED:
                yield f'{rel}:{node.lineno}: import {module}'


def test_no_sms_push_or_email_sender_outside_the_notifications_module():
    offenders = []
    for top in ('base', 'servers'):
        for path in (ROOT / top).rglob('*.py'):
            if MODULE in path.parents or 'migrations' in path.parts:
                continue
            offenders += list(_offences(path))
    assert offenders == [], 'send through servers.notifications.direct instead:\n  ' + '\n  '.join(offenders)


# --- each rewired SMS path: same text, same queue --------------------------------------------

def _stashed(ref):
    return cache.get(f'{direct_sms.SMS_MESSAGE_CACHE_PREFIX}{ref}')


@pytest.mark.django_db
def test_otp_request_enqueues_the_same_text_on_the_routine_queue(settings):
    from rest_framework.test import APIClient

    settings.TEST_PHONE_NUMBERS = {}
    with mock.patch('servers.auth_user.views.generate_otp', return_value='482913'), \
            mock.patch.object(direct_sms.send_sms_task, 'delay', return_value='t-1') as delay, \
            mock.patch.object(direct_sms.send_sms_task, 'apply_async') as safety:
        response = APIClient().post('/api/v1/auth/otp/', {'phone_number': '+919888000301',
                                                          'role': 'rider'}, format='json')
    assert response.status_code == 200, response.content
    phone, ref = delay.call_args.args
    assert phone == '+919888000301' and '482913' not in ref
    assert _stashed(ref) == {'text': sms_templates.render('otp_in', otp='482913'), 'kind': 'otp_in',
                             'values': {'otp': '482913'}}
    safety.assert_not_called()


def test_test_phone_sends_nothing(settings, db):
    from rest_framework.test import APIClient

    settings.TEST_PHONE_NUMBERS = {'+919888000302': '123456'}
    with mock.patch.object(direct_sms.send_sms_task, 'delay') as delay:
        response = APIClient().post('/api/v1/auth/otp/', {'phone_number': '+919888000302',
                                                          'role': 'rider'}, format='json')
    assert response.status_code == 200 and response.json()['data']['task_id'] == 'test-phone-no-sms'
    delay.assert_not_called()


def test_oncall_page_goes_on_the_safety_queue(settings):
    from servers.safety import oncall

    settings.SHARING_SMS_MODE = 'live'
    text = sms_templates.render('oncall_page', ref='SOS-7')
    with mock.patch.object(direct_sms.send_sms_task, 'apply_async') as send:
        assert oncall._sms('+919888000303', text, 'SOS-7') == 'sms'
    (phone, ref), opts = send.call_args.args[0], send.call_args.kwargs
    assert phone == '+919888000303' and opts == {'queue': 'safety', 'priority': 0}
    assert _stashed(ref)['text'] == text and _stashed(ref)['kind'] == 'oncall_page'


@pytest.mark.django_db
@pytest.mark.parametrize('kind,safety', [('sos', True), ('added', False)])
def test_contact_sms_queue_follows_the_kind(settings, django_user_model, kind, safety):
    from servers.sharing import sms
    from servers.sharing.models import TrustedContact

    settings.SHARING_SMS_MODE = 'live'
    user = django_user_model.objects.create_user(phone_number='+919888000304', role='rider')
    contact = TrustedContact.objects.create(rider=user, name='A', phone='+919888000305')
    with mock.patch.object(direct_sms.send_sms_task, 'apply_async') as on_safety, \
            mock.patch.object(direct_sms.send_sms_task, 'delay') as routine:
        assert sms.send(user, contact, kind, 'words', template=('contact_added_in', {'name': 'A'}))
    used, unused = (on_safety, routine) if safety else (routine, on_safety)
    used.assert_called_once()
    unused.assert_not_called()
    if safety:
        assert on_safety.call_args.kwargs == {'queue': 'safety', 'priority': 0}


@pytest.mark.django_db
def test_sos_emergency_sms_goes_on_the_safety_queue(django_user_model):
    from servers.sos.models import SOSEvent
    from servers.sos.tasks import dispatch_sos

    user = django_user_model.objects.create_user(
        phone_number='+919888000306', role='rider', full_name='Asha Rao')
    user.emergency_contact = '+919888000307'
    user.save(update_fields=['emergency_contact'])
    event = SOSEvent.objects.create(user=user, user_label='Asha', initiated_by='rider',
                                    event_type='panic', status='open')
    with mock.patch.object(direct_sms.send_sms_task, 'apply_async') as send:
        dispatch_sos(event.id)
    (phone, ref), opts = send.call_args.args[0], send.call_args.kwargs
    assert phone == '+919888000307' and opts == {'queue': 'safety', 'priority': 0}
    assert _stashed(ref)['text'] == sms_templates.render('sos_emergency', name='Asha', sos_id=event.id)


# --- India: MSG91 only, never SNS (owner ruling, 14 Dec); the US is unchanged -----------------

@pytest.fixture
def dlt(settings):
    settings.SMS_DIRECT_PROVIDERS = {}
    settings.MSG91_AUTH_KEY = ''
    settings.MSG91_FLOW_IDS = {}
    settings.MSG91_DLT_TEMPLATE_IDS = {'otp': '1707000000000000001'}
    settings.AWS_SNS_SENDER_ID = 'SNSID'
    return settings


def _send(phone, kind='otp', **values):
    values = values or {'otp': '111222'}
    ref = direct_sms.stash_sms_message(sms_templates.render(kind, **values), kind=kind, values=values)
    client = mock.Mock()
    client.publish.return_value = {'MessageId': 'm-1'}
    with mock.patch.object(direct_sms, 'get_sns_client', return_value=client) as factory, \
            mock.patch('integrations.sms.msg91._post', return_value={'message': 'r-1'}) as post:
        result = direct_sms.send_sms_task.run(phone, ref)
    return result, factory, client, post


@pytest.mark.parametrize('table', [{}, {'IN': 'sns'}, {'IN': 'twilio'}])
def test_india_without_msg91_fails_terminal_and_never_calls_sns(dlt, caplog, table):
    dlt.SMS_DIRECT_PROVIDERS = table
    with caplog.at_level('WARNING'):
        result, factory, client, post = _send('+919888000308')
    assert result['success'] is False and result['terminal'] is True
    assert 'not configured' in result['error']
    factory.assert_not_called()
    client.publish.assert_not_called()
    post.assert_not_called()
    assert 'provider=msg91 kind=otp' in caplog.text
    assert '9888000308' not in caplog.text and '111222' not in caplog.text


def test_india_kind_without_dlt_template_fails_terminal(dlt, caplog):
    dlt.MSG91_AUTH_KEY = 'test-key'
    dlt.MSG91_FLOW_IDS = {'sos_emergency': 'flow-sos'}
    with caplog.at_level('WARNING'):
        result, factory, _, post = _send('+919888000309', 'sos_emergency', name='A', sos_id='1')
    assert result['terminal'] is True and 'not configured' in result['error']
    factory.assert_not_called()
    post.assert_not_called()
    assert 'sms_dlt_template_missing kind=sos_emergency' in caplog.text
    assert 'kind=sos_emergency' in caplog.text and '9888000309' not in caplog.text


def test_india_with_msg91_configured_sends_through_msg91(dlt):
    dlt.MSG91_AUTH_KEY = 'test-key'
    dlt.MSG91_FLOW_IDS = {'otp': 'flow-otp'}
    result, factory, _, post = _send('+919888000310')
    assert result == {'success': True, 'message_id': 'r-1'}
    assert post.call_args.args[1]['template_id'] == 'flow-otp'
    factory.assert_not_called()


def test_us_sns_sms_is_unchanged(dlt):
    result, factory, client, _ = _send('+12125550199')
    assert result == {'success': True, 'message_id': 'm-1'}
    assert client.publish.call_args.kwargs['MessageAttributes'] == {
        'AWS.SNS.SMS.SenderID': {'DataType': 'String', 'StringValue': 'SNSID'},
        'AWS.SNS.SMS.SMSType': {'DataType': 'String', 'StringValue': 'Transactional'}}


def test_dlt_registration_by_market(dlt):
    assert direct_sms.dlt_registration('+919888000309', 'otp') == {'dlt_template_id': '1707000000000000001'}
    assert direct_sms.dlt_registration('+12125550199', 'otp') == {}


def test_sns_publish_refuses_an_india_number():
    from integrations.sms.sns_otp import OtpTerminalError, publish_otp

    client = mock.Mock()
    with pytest.raises(OtpTerminalError):
        publish_otp(client, '+919888000311', 'text')
    client.publish.assert_not_called()


def test_msg91_refuses_an_india_kind_without_its_dlt_id(dlt):
    from integrations.sms import direct
    from servers.notifications.providers.base import PermanentProviderError

    dlt.MSG91_FLOW_IDS = {'otp': 'flow-otp', 'sos_emergency': 'flow-sos'}
    dlt.MSG91_AUTH_KEY = 'test-key'
    text = sms_templates.render('sos_emergency', name='A', sos_id='1')
    reg = direct_sms.dlt_registration('+919888000310', 'sos_emergency')
    with pytest.raises(PermanentProviderError):
        direct.send('+919888000310', text, 'sos_emergency', {'name': 'A', 'sos_id': '1'}, reg)
    with mock.patch('integrations.sms.msg91._post', return_value={'message': 'r-1'}) as post:
        assert direct.send('+919888000310', sms_templates.render('otp', otp='111222'), 'otp',
                           {'otp': '111222'}, direct_sms.dlt_registration('+919888000310', 'otp')) == 'r-1'
    assert post.call_args.args[1]['template_id'] == 'flow-otp'


@pytest.mark.django_db
def test_sos_push_still_goes_when_the_india_sms_is_not_configured(dlt, django_user_model, caplog):
    from servers.sos.models import SOSEvent
    from servers.sos.tasks import dispatch_sos

    user = django_user_model.objects.create_user(phone_number='+919888000313', role='rider')
    user.emergency_contact = '+919888000314'
    user.save(update_fields=['emergency_contact'])
    event = SOSEvent.objects.create(user=user, user_label='A', initiated_by='rider',
                                    event_type='panic', status='open')
    results = []
    run_inline = lambda args, **opts: results.append(direct_sms.send_sms_task.run(*args))  # noqa: E731
    with mock.patch.object(direct_sms.send_sms_task, 'apply_async', side_effect=run_inline), \
            mock.patch('servers.safety.scope.responders_for', return_value=[mock.Mock(fcm_token='t')]), \
            mock.patch('servers.auth_user.services.send_push_notification', return_value=True) as push, \
            mock.patch.object(direct_sms, 'get_sns_client') as sns, caplog.at_level('WARNING'):
        assert dispatch_sos(event.id) is True
    push.assert_called_once()
    sns.assert_not_called()
    assert results[0]['terminal'] is True and 'not configured' in results[0]['error']
    assert 'provider=msg91 kind=sos_emergency' in caplog.text and '9888000314' not in caplog.text


def test_pipeline_sns_refuses_india_and_keeps_the_us_unchanged(settings):
    from integrations.sms.sns import SnsSms
    from servers.notifications.providers.base import Outbound, PermanentProviderError

    settings.SNS_SMS_SENDER_ID = ''
    sent = []
    provider = SnsSms.__new__(SnsSms)
    provider._client = mock.Mock()
    with mock.patch('integrations.aws_sns.call',
                    side_effect=lambda fn, label, **kw: sent.append(kw) or {'MessageId': 'm'}):
        for country, phone in (('IN', '+919888000311'), ('US', '+919888000312')):
            with pytest.raises(PermanentProviderError):
                provider.send(Outbound(message_id=1, channel='sms', category='service', country=country,
                                       user_id=1, to_phone=phone, body='b',
                                       registration={'dlt_template_id': '1707000000000000002'}))
        assert sent == []
        provider.send(Outbound(message_id=2, channel='sms', category='service', country='US',
                               user_id=1, to_phone='+12125550198', body='b',
                               registration={'dlt_template_id': '1707000000000000002'}))
    assert sent[0]['MessageAttributes'] == {
        'AWS.SNS.SMS.SMSType': {'DataType': 'String', 'StringValue': 'Transactional'}}


# --- push and email ---------------------------------------------------------------------------

def test_push_names_are_the_notifications_module_objects():
    from servers.auth_user import services
    from servers.notifications.direct import push

    assert services.send_push_notification is push.send_push_notification
    assert services.send_push_notification_task is push.send_push_notification_task
    assert push.send_push_notification_task.name == 'auth_user.send_push_notification_task'


def test_push_enqueues_through_the_module():
    from servers.notifications.direct import push

    user = mock.Mock(id=5, fcm_token='tok')
    with mock.patch.object(push.send_push_notification_task, 'delay') as delay:
        assert push.send_push_notification(user, 'Call +91 98880 00312', 'b', {'k': 'v'}) is True
    delay.assert_called_once_with(5, 'Call a number', 'b', {'k': 'v'})


def test_auth_email_send_message_delegates_to_the_module():
    from base import auth_email

    with mock.patch('servers.notifications.direct.email.send_email',
                    return_value=(True, '')) as send:
        assert auth_email.send_message(to='a@example.test', subject='s', body='b') == (True, '')
    send.assert_called_once_with(to='a@example.test', subject='s', body='b', html=None,
                                 attachments=None, country=None, reply_to=None)
