"""16 Dec (owner): India OTP on its DLT-registered MSG91 template, on-call SOS pages in India by push and
email, and the Android notification channel on every push."""

from unittest import mock

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from base import sms_templates
from test_safety_module import age, raise_sos, seed_config, world  # noqa: F401 - fixtures
from test_sos_support_zones_matrix import geo  # noqa: F401 - fixtures

OTP_REGISTERED = ('##otp## is your OTP to sign in to SaaradhiGo. Valid for 10 minutes. '
                  'Do not share it with anyone.')
CONTACT_REGISTERED = ('##name## added you as a trusted contact on SaaradhiGo. You will get a message only '
                      'when they share a trip or press SOS.')


def _registered(text, **values):
    for name, value in values.items():
        text = text.replace(f'##{name}##', value)
    return text


# --- 1. India OTP on the registered template --------------------------------------------------------

def test_india_otp_and_contact_added_render_the_registered_text_exactly():
    assert sms_templates.render('otp_in', otp='482913') == _registered(OTP_REGISTERED, otp='482913')
    assert sms_templates.variables('otp_in') == ['otp']
    assert sms_templates.render('contact_added_in', name='Asha') == _registered(CONTACT_REGISTERED, name='Asha')
    assert sms_templates.variables('contact_added_in') == ['name']
    assert sms_templates.otp_kind('+919812345670') == 'otp_in'
    assert sms_templates.otp_kind('+12125550142') == 'otp'


def _request_code(phone):
    from servers.notifications.direct import sms as direct_sms

    with mock.patch.object(direct_sms.send_sms_task, 'delay') as delay:
        r = APIClient().post('/api/v1/auth/otp/', {'phone_number': phone, 'role': 'rider'}, format='json')
    assert r.status_code == 200, r.content
    (to, ref), _ = delay.call_args
    return to, ref, cache.get(f'otp_role_{phone}')['otp']


@pytest.mark.django_db
def test_india_sign_in_code_goes_to_msg91_on_the_otp_template(settings):
    from servers.notifications.direct import sms as direct_sms

    settings.TEST_PHONE_NUMBERS = {}
    settings.MSG91_AUTH_KEY = 'test-key'
    settings.MSG91_FLOW_IDS = {'otp_in': '6b22f2f4aa64a2205f0b53a3'}
    settings.MSG91_DLT_TEMPLATE_IDS = {'otp_in': '1777179741890937377'}
    to, ref, otp = _request_code('+919812345671')
    with mock.patch('integrations.sms.msg91._post', return_value={'message': 'r-1'}) as post:
        result = direct_sms.send_sms_task.run(to, ref)
    assert result == {'success': True, 'message_id': 'r-1'}
    body = post.call_args.args[1]
    assert body['template_id'] == '6b22f2f4aa64a2205f0b53a3'
    assert body['recipients'] == [{'mobiles': '919812345671', 'otp': otp}]


@pytest.mark.django_db
def test_us_sign_in_code_is_unchanged(settings):
    from servers.notifications.direct import sms as direct_sms

    settings.TEST_PHONE_NUMBERS = {}
    settings.SMS_DIRECT_PROVIDERS = {'IN': 'msg91', 'US': 'twilio'}
    settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN = 'ACtest', 'test-token'
    settings.TWILIO_MESSAGING_SERVICE_SID = 'MGtest'
    settings.TWILIO_FROM_NUMBER = '+12085550100'
    to, ref, otp = _request_code('+12125550142')
    with mock.patch('integrations.sms.twilio.requests.post') as post:
        post.return_value = mock.Mock(status_code=201, json=lambda: {'sid': 'SM1', 'status': 'queued'})
        direct_sms.send_sms_task.run(to, ref)
    assert post.call_args.kwargs['data']['Body'] == (
        f'Your OTP for SaaradhiGo is {otp}. It will expire in 10 minutes.')


def test_production_needs_the_india_otp_ids(settings):
    from integrations.sms.direct import production_sms_missing

    settings.IS_PRODUCTION = True
    settings.MSG91_AUTH_KEY = 'test-key'
    settings.MSG91_FLOW_IDS = {'otp': 'old'}
    settings.MSG91_DLT_TEMPLATE_IDS = {'otp': 'old'}
    assert production_sms_missing('+919812345670') is True
    settings.MSG91_FLOW_IDS = {'otp_in': '6b22f2f4aa64a2205f0b53a3'}
    settings.MSG91_DLT_TEMPLATE_IDS = {'otp_in': '1777179741890937377'}
    assert production_sms_missing('+919812345670') is False


# --- 3. on-call pages: India by push + email --------------------------------------------------------

def _rota(geo, primary='+919800000101', backup='+919800000102'):
    from servers.safety.models import OnCallRota, SafetyCountryConfig

    seed_config('IN')
    SafetyCountryConfig.objects.filter(country='IN').update(sos_ack_minutes=2)
    OnCallRota.objects.create(city=geo['IN-TG-HYD'], primary_name='Ravi', primary_phone=primary,
                              backup_name='Sita', backup_phone=backup, head_name='Head', head_phone=backup)


def _sweep(event, minutes, pushed=True):
    from servers.safety import escalation

    age(event, minutes)
    with mock.patch('servers.callbridge.providers.FakeProvider.page', return_value=None), \
            mock.patch('servers.notifications.direct.push.send_push_notification', return_value=pushed) as push, \
            mock.patch('servers.notifications.direct.email.send_email', return_value=(True, '')) as email:
        escalation.sweep()
    pages = [c for c in push.call_args_list if (c.args[3] or {}).get('type') == 'sos_oncall_page']
    return pages, email


@pytest.mark.django_db
def test_india_no_call_pages_the_staff_account_by_push_and_email(world, geo, django_user_model):
    from servers.safety.models import SOSPage

    _rota(geo)
    staff = django_user_model.objects.create_user(phone_number='+919800000101', role='admin', is_staff=True,
                                                  email='ravi@example.com')
    event = raise_sos(world['hyd_rider'], trip_id=world['hyd_trip'].id)
    pages, email = _sweep(event, 2)
    assert [c.args[0] for c in pages] == [staff]
    ref = pages[0].args[3]['ref']
    assert ref in pages[0].args[2] and 'console' in pages[0].args[2]
    sent = [c for c in email.call_args_list if c.kwargs['to'] == 'ravi@example.com']
    assert len(sent) == 1 and ref in sent[0].kwargs['body'] and 'Hyd Rider' not in sent[0].kwargs['body']
    page = SOSPage.objects.get(sos=event)
    assert (page.channel, page.outcome, page.provider) == ('push', 'sent', 'push+email')
    assert 'sent a push and email to the on-call primary (Ravi)' in event.updates.last().note


@pytest.mark.django_db
def test_india_operator_without_a_push_token_is_emailed_and_the_note_says_so(world, geo, django_user_model):
    from servers.safety.models import SOSPage

    _rota(geo)
    django_user_model.objects.create_user(phone_number='+919800000101', role='admin', is_staff=True,
                                          email='ravi@example.com')
    event = raise_sos(world['hyd_rider'], trip_id=world['hyd_trip'].id)
    _sweep(event, 2, pushed=False)
    page = SOSPage.objects.get(sos=event)
    assert (page.channel, page.outcome, page.provider) == ('push', 'sent', 'email')
    note = event.updates.last().note
    assert 'emailed the on-call primary (Ravi)' in note and 'push' not in note


@pytest.mark.django_db
def test_a_rider_holding_the_rota_number_is_not_paged(world, geo, django_user_model):
    from servers.safety.models import SOSPage

    _rota(geo)
    django_user_model.objects.create_user(phone_number='+919800000101', role='rider', email='r@example.com')
    event = raise_sos(world['hyd_rider'], trip_id=world['hyd_trip'].id)
    pages, email = _sweep(event, 2)
    assert pages == [] and not [c for c in email.call_args_list if c.kwargs['to'] == 'r@example.com']
    page = SOSPage.objects.get(sos=event)
    assert (page.outcome, page.provider) == ('failed', 'no_staff_user')


@pytest.mark.django_db
def test_india_no_staff_account_is_failed_and_the_chain_goes_on(world, geo):
    from servers.safety.models import SOSPage

    _rota(geo)
    event = raise_sos(world['hyd_rider'], trip_id=world['hyd_trip'].id)
    pages, _ = _sweep(event, 2)
    _sweep(event, 4)
    assert pages == []
    rows = list(SOSPage.objects.filter(sos=event).values_list('target', 'channel', 'outcome', 'provider'))
    assert rows == [('primary', 'push', 'failed', 'no_staff_user'), ('backup', 'push', 'failed', 'no_staff_user')]


@pytest.mark.django_db
def test_us_numbers_keep_the_sms_fallback(world, geo, settings):
    from servers.safety.models import SOSPage

    settings.SHARING_SMS_MODE = 'sink'
    _rota(geo, primary='+12085550101')
    event = raise_sos(world['hyd_rider'], trip_id=world['hyd_trip'].id)
    pages, _ = _sweep(event, 2)
    assert pages == []
    page = SOSPage.objects.get(sos=event)
    assert (page.channel, page.outcome, page.provider) == ('sms', 'sent', 'sms-sink')


@pytest.mark.django_db
def test_india_sms_fallback_returns_behind_the_setting(world, geo, settings):
    from servers.safety.models import SOSPage

    settings.SHARING_SMS_MODE = 'sink'
    settings.ONCALL_PUSH_EMAIL_COUNTRIES = []
    _rota(geo)
    event = raise_sos(world['hyd_rider'], trip_id=world['hyd_trip'].id)
    _sweep(event, 2)
    assert SOSPage.objects.get(sos=event).channel == 'sms'


# --- 4. Android notification channels ---------------------------------------------------------------

@pytest.mark.parametrize('kind,channel', [
    ('sos', 'safety'), ('sos_escalation', 'safety'), ('sos_oncall_page', 'safety'),
    ('incident_escalation', 'safety'), ('safety.check_in', 'safety'),
    ('payout.missing_details', 'payments'), ('ride.receipt', 'payments'), ('cash_payment_confirmed', 'payments'),
    ('wallet_topup', 'payments'), ('refund_issued', 'payments'),
    ('ride_accepted', 'rides'), ('commission.increase_notice', 'rides'), ('', 'rides'), (None, 'rides'),
])
def test_android_channel_by_type(kind, channel):
    from integrations.push.fcm_direct import android_channel

    assert android_channel(kind) == channel


def test_direct_push_sets_the_android_channel():
    from integrations.push import fcm_direct

    with mock.patch('firebase_admin.messaging.send', return_value='m-1') as send:
        fcm_direct.send('device-token', 'T', 'B', {'type': 'sos', 'sos_id': '1'})
    assert send.call_args.args[0].android.notification.channel_id == 'safety'


def test_pipeline_push_sets_the_android_channel_from_the_template_key(settings):
    from integrations.push.fcm import FcmPush
    from servers.notifications.providers.base import Outbound

    with mock.patch('firebase_admin._apps', {'[DEFAULT]': object()}), \
            mock.patch('integrations.push.fcm_direct.ensure_initialised'):
        adapter = FcmPush()
    outbound = Outbound(message_id=1, channel='push', category='transactional', country='IN', user_id=1,
                        push_token='device-token', title='T', body='B',
                        data={'variable_names': [], 'template_key': 'payout.missing_details'})
    with mock.patch('firebase_admin.messaging.send', return_value='m-1') as send:
        adapter.send(outbound)
    message = send.call_args.args[0]
    assert message.android.notification.channel_id == 'payments' and 'template_key' not in message.data
