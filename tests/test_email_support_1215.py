"""15 Dec email review: Reply-To, the reply footer, the grievance officer line, no [QA prefix on
real sends, and the Analyst role without whole-phone search."""
from types import SimpleNamespace

import pytest
from django.core import mail

from base.emails import render, send
from base.emails.catalog import CATALOG
from base.emails.render import STAFF_KEYS
from base.legal_entity import grievance_line, receipt_blocked

LOCMEM = 'django.core.mail.backends.locmem.EmailBackend'


@pytest.fixture
def outbox(settings):
    settings.EMAIL_BACKEND = LOCMEM
    settings.DEFAULT_FROM_EMAIL = 'SaaradhiGo <no-reply@qa.saaradhigo.com>'
    settings.AUTH_EMAIL_ALLOWLIST = ['person@example.com']
    mail.outbox = []
    return mail.outbox


@pytest.mark.django_db
def test_rider_and_driver_emails_reply_to_the_markets_support_and_staff_emails_do_not(outbox):
    for key in CATALOG:
        for market, expected in (('IN', 'support@saaradhigo.in'), ('US', 'support@saaradhigo.com')):
            send(key, to='person@example.com', country=market, facts=CATALOG[key].sample(market))
            msg = outbox[-1]
            assert msg.reply_to == ([] if key in STAFF_KEYS else [expected]), (key, market)
    assert 'fleet.partner_invite' in STAFF_KEYS


@pytest.mark.django_db
def test_reply_footer_for_riders_and_drivers_and_internal_contact_for_staff(settings):
    settings.INTERNAL_SUPPORT_CONTACT = 'ops@example.com'
    line = 'Questions? Reply to this email or use Help in the SaaradhiGo app.'
    r = render('driver.kyc_approved', country='IN', facts={})
    assert line in r.text and line in r.html
    assert 'Reply to this email' not in render('approvals.waiting', country='IN',
                                               facts=CATALOG['approvals.waiting'].sample('IN')).text
    assert 'ईमेल का जवाब दें' in render('driver.kyc_approved', country='IN', language='hi', facts={}).text
    assert 'రిప్లై' in render('driver.kyc_approved', country='IN', language='te', facts={}).text


@pytest.mark.django_db
def test_grievance_line_is_india_driver_only_and_hidden_when_blank(settings):
    settings.GRIEVANCE_OFFICER_NAME = 'A. Officer'
    settings.GRIEVANCE_OFFICER_EMAIL = 'grievance@example.com'
    driver_in = render('driver.statement', country='IN', facts=CATALOG['driver.statement'].sample('IN'))
    assert 'Grievance officer: A. Officer, grievance@example.com' in driver_in.text + driver_in.html
    driver_us = render('driver.statement', country='US', facts=CATALOG['driver.statement'].sample('US'))
    assert 'Grievance' not in driver_us.text
    assert 'Grievance' not in render('auth.password_reset', country='IN',
                                     facts=CATALOG['auth.password_reset'].sample('IN')).text
    settings.GRIEVANCE_OFFICER_EMAIL = ''
    assert grievance_line('IN') == ''
    assert 'Grievance' not in render('driver.statement', country='IN',
                                     facts=CATALOG['driver.statement'].sample('IN')).text


def test_receipt_aggregator_line_carries_the_grievance_officer(settings):
    from servers.ride.receipts import aggregator_line

    settings.GRIEVANCE_OFFICER_NAME = 'A. Officer'
    settings.GRIEVANCE_OFFICER_EMAIL = 'grievance@example.com'
    assert aggregator_line(None).endswith('Grievance officer: A. Officer, grievance@example.com.')
    settings.GRIEVANCE_OFFICER_NAME = ''
    assert 'Grievance' not in aggregator_line(None)


def test_production_refuses_india_receipts_without_a_grievance_officer(settings):
    settings.LEGAL_ENTITIES_JSON = '{"IN": {"aggregator_licence_number": "TG-AGG-7"}}'
    settings.GRIEVANCE_OFFICER_NAME = settings.GRIEVANCE_OFFICER_EMAIL = ''
    settings.IS_PRODUCTION = False
    assert receipt_blocked('IN') == ''  # QA keeps working with both blank
    settings.IS_PRODUCTION = True
    assert receipt_blocked('IN') == 'grievance_officer_missing:IN'
    assert receipt_blocked('US') == ''
    settings.GRIEVANCE_OFFICER_NAME, settings.GRIEVANCE_OFFICER_EMAIL = 'A. Officer', 'g@example.com'
    assert receipt_blocked('IN') == ''


@pytest.mark.django_db
def test_normal_sends_never_carry_a_qa_prefix(outbox, settings):
    from base.auth_email import send_password_reset

    settings.IS_PRODUCTION = False
    settings.DEPLOY_MARKET = 'IN'
    settings.QA = True
    user = SimpleNamespace(email='person@example.com', country='IN', pk=1)
    send_password_reset(user=user, uid='u1', token='t1')
    for key in CATALOG:
        send(key, to='person@example.com', country='US', facts=CATALOG[key].sample('US'))
    assert len(outbox) == len(CATALOG) + 1
    assert not any('[QA' in m.subject for m in outbox)
    assert all(m.from_email == 'SaaradhiGo <no-reply@qa.saaradhigo.com>' for m in outbox)


def test_analyst_template_has_no_phone_search():
    from servers.admin_access.roles import ROLE_TEMPLATES

    analyst = next(t for t in ROLE_TEMPLATES if t['code'] == 'analyst')
    assert 'search.phone' not in analyst['permissions']


def test_round10_defaults_and_receipt_subject_in_hindi_and_telugu(settings):
    from django.conf import settings as live
    assert live.GRIEVANCE_OFFICER_EMAIL == 'grievanceofficer@saaradhigo.in'
    assert live.SUPPORT_EMAIL_BY_COUNTRY['IN'] == 'support@saaradhigo.in'
    assert live.SUPPORT_EMAIL_BY_COUNTRY['US'] == 'support@saaradhigo.com'
    settings.GRIEVANCE_OFFICER_NAME = ''
    assert grievance_line('IN') == ''  # no name, no line
    facts = CATALOG['ride.receipt'].sample('IN')
    en = render('ride.receipt', country='IN', facts=facts, language='en').subject
    for lang in ('hi', 'te'):
        subject = render('ride.receipt', country='IN', facts=facts, language=lang).subject
        assert subject != en and facts['receipt_number'] in subject
