"""Phase 3 item 4: Sentry gets no phone, name, address or document; push text carries
no names, places or phones."""
import json
import re
from unittest import mock

import pytest

from base.sentry_scrub import before_breadcrumb, before_send
from notifications_support import geo  # noqa: F401
from servers.auth_user.services import push_safe, send_push_notification
from servers.notifications import seed_data
from servers.notifications.template_workflow import PUSH_PLACE_VARIABLES

PHONE = '+919876543210'
NAME = 'Lakshmi Prasanna'
ADDRESS = '12 Banjara Hills Road'
DOCUMENT = 'TS09AB1234'


def _event():
    return {
        'message': f'Driver lookup failed for {PHONE}',
        'request': {'data': {'first_name': 'Lakshmi', 'last_name': 'Prasanna',
                             'full_name': NAME, 'phone_number': PHONE,
                             'pickup_address': ADDRESS, 'home_address': ADDRESS,
                             'license_number': DOCUMENT, 'plate': DOCUMENT,
                             'document_number': DOCUMENT, 'passport_number': DOCUMENT}},
        'extra': {'celery-job': {'args': [PHONE, NAME], 'kwargs': {'driver_label': NAME}},
                  'user_label': NAME, 'public_name': NAME, 'vehicle_number': DOCUMENT},
        'exception': {'values': [{'type': 'ValueError',
                                  'value': f'no driver for {PHONE}',
                                  'stacktrace': {'frames': [{'vars': {
                                      'display_name': NAME, 'address': ADDRESS,
                                      'rider_phone': PHONE}}]}}]},
    }


def test_sentry_event_carries_no_phone_name_address_or_document():
    sent = json.dumps(before_send(_event(), {}))
    for secret in (PHONE, '9876543210', NAME, 'Lakshmi', 'Prasanna', ADDRESS, DOCUMENT):
        assert secret not in sent, secret
    assert 'Driver lookup failed' in sent


def test_sentry_breadcrumb_carries_no_phone_or_name():
    crumb = before_breadcrumb({'message': f'otp sent to {PHONE}',
                               'data': {'full_name': NAME, 'address': ADDRESS}}, {})
    text = json.dumps(crumb)
    assert PHONE not in text and NAME not in text and ADDRESS not in text


def test_runtime_and_sdk_names_survive_scrubbing():
    event = before_send({'contexts': {'runtime': {'name': 'CPython'}},
                         'sdk': {'name': 'sentry.python'}}, {})
    assert event['sdk']['name'] == 'sentry.python'
    assert event['contexts']['runtime']['name'] == 'CPython'


@pytest.mark.parametrize('text,expected', [
    (f'Call {PHONE} now', 'Call a number now'),
    ('Call +91 98765 43210', 'Call a number'),
    ('Call 9876543210', 'Call a number'),
    ('From 2026-12-11 the fee is 12%', 'From 2026-12-11 the fee is 12%'),
    ('Trip TRP-HYD-4821 was cancelled', 'Trip TRP-HYD-4821 was cancelled'),
])
def test_push_text_never_carries_a_phone(text, expected):
    assert push_safe(text) == expected


def test_send_push_masks_phone_before_enqueue():
    user = mock.Mock(id=7, fcm_token='t')
    with mock.patch('servers.notifications.direct.push.send_push_notification_task') as task:
        send_push_notification(user, f'Rider {PHONE}', f'Call {PHONE}')
    args = task.delay.call_args.args
    assert PHONE not in args[1] and PHONE not in args[2]


def test_templated_push_copy_uses_no_personal_or_place_variables():
    for (key, channel), copy in seed_data.COPY.items():
        if channel != 'push':
            continue
        used = set(re.findall(r'\{(\w+)\}', f"{copy.get('title', '')} {copy.get('body', '')}"))
        banned = used & (set(copy.get('personal_variables') or ()) | PUSH_PLACE_VARIABLES)
        assert not banned, (key, banned)


@pytest.mark.parametrize('path,needle', [
    ('servers/consumers.py', 'public_name} has accepted'),
    ('servers/sos/tasks.py', 'by {event.user_label'),
    ('servers/sos/tasks.py', 'Loc: '),
])
def test_known_push_call_sites_carry_no_name_or_place(path, needle):
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    assert needle not in (root / path).read_text(encoding='utf-8')


@pytest.mark.django_db
def test_push_template_with_a_place_cannot_be_activated():
    from servers.notifications.template_workflow import activation_problems
    template = mock.MagicMock(channel='push', title='Fee change', body='Fee for {scope} changes',
                              subject='', variables=['scope'], personal_variables=[],
                              category='transactional', country='IN')
    template.registrations.all.return_value = []
    with mock.patch('servers.notifications.template_workflow.templating.validate',
                    return_value=[]), \
            mock.patch('servers.notifications.template_workflow.registration_problems',
                       return_value=[]):
        problems = activation_problems(template)
    assert any('{scope}' in p['message'] for p in problems)


def test_the_driver_offer_push_names_no_rider():
    from servers.ride import dispatch
    from pathlib import Path
    assert 'request from {rider_name}' not in Path(dispatch.__file__).read_text(encoding='utf-8')


@pytest.mark.parametrize('text', ['Call 98765 43210', 'Call +91 98765 43210'])
def test_indian_spacing_is_masked(text):
    assert '43210' not in push_safe(text)


@pytest.mark.django_db
def test_a_saved_push_template_with_a_place_never_shows_it(geo):
    from notifications_support import make_rider_user, make_template
    from servers.notifications import dispatcher
    template = make_template(geo, channel='push', title='Fee change', variables=('scope', 'rate'),
                             body='The fee for {scope} is {rate}. Call +919876543210.')
    message = dispatcher.enqueue(make_rider_user(geo), template, {'scope': 'Hyderabad', 'rate': '10%'},
                                 idempotency_key='t-1', source='test')
    assert message.body == 'The fee for your area is 10%. Call a number.'


@pytest.mark.django_db
@pytest.mark.parametrize('phone', ['', 'invite-abc', 'inv-abc', 'email-abc'])
def test_placeholders_and_empty_phones_are_not_refused_when_markets_are_set(settings, phone):
    from base.deployment_markets import require_phone
    settings.DEPLOYMENT_MARKETS = 'IN'
    require_phone(phone)
