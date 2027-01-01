"""Transactional email templates (12 Dec): every template renders for India and the USA with the
market's entity, currency and dates, both parts, no full phone number, and leaves through
send_message so the QA allowlist still applies. Fake data only."""
import re
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from django.core import mail

from base.auth_email import with_entity_footer
from base.emails import Money, Phone, render
from base.emails.catalog import CATALOG

SMTP = 'django.core.mail.backends.smtp.EmailBackend'
LOCMEM = 'django.core.mail.backends.locmem.EmailBackend'
FULL_PHONE = re.compile(r'\+?\d[\d\s-]{8,}\d')
KEYS = sorted(CATALOG)


def _full(key, market, language='en', facts=None):
    r = render(key, country=market, language=language, facts=CATALOG[key].sample(market) if facts is None else facts)
    body, html = with_entity_footer(r.text, r.html, market)
    return r, body, html


@pytest.mark.django_db
@pytest.mark.parametrize('key', KEYS)
@pytest.mark.parametrize('market,entity,symbol,other,day', [
    ('IN', 'DeepTrics Software Solutions Pvt Ltd', '₹', '$', '30 Nov 2027'),
    ('US', 'DeepTrics LLC', '$', '₹', 'Nov 30, 2027'),
])
def test_every_template_renders_for_its_market(key, market, entity, symbol, other, day):
    facts = CATALOG[key].sample(market)
    r, text, html = _full(key, market)
    assert r.subject and text.strip() and '<html' in html, 'both parts, and a subject'
    assert 'color-scheme' in html and '<!--footer-->' not in html
    assert entity in text and entity in html
    assert '<' not in text, 'the plain part has no markup'
    for part in (text, html):
        assert not FULL_PHONE.search(part.replace('2027', '')), 'a full phone number is in the email'
        assert other not in part, f'the other market\'s currency leaked into {key}'
    if any(isinstance(v, Money) for v in facts.values()) or key == 'ride.receipt':
        assert symbol in text and symbol in html
    if any(isinstance(v, datetime) for v in facts.values()) or 'date' in facts:
        assert day in text


@pytest.mark.django_db
def test_india_money_is_whole_rupees_and_us_money_has_cents():
    _, text, _ = _full('payout.withdrawal_paid', 'IN', facts={
        'amount': Money(Decimal('2000.40'), 'INR'), 'net': Money(Decimal('2000.40'), 'INR'),
        'method': 'upi', 'when': datetime(2027, 11, 30, 9, tzinfo=timezone.utc)})
    assert '₹2,000.40' in text and 'UPI ID' in text   # paise are never rounded away
    _, text, _ = _full('payout.withdrawal_paid', 'US', facts={
        'amount': Money(Decimal('23.65'), 'USD'), 'net': Money(Decimal('23.65'), 'USD'), 'method': 'bank',
        'when': datetime(2027, 11, 30, 9, tzinfo=timezone.utc)})
    assert '$23.65' in text and 'bank account' in text


@pytest.mark.django_db
def test_tips_show_in_the_usa_only():
    us = render('driver.statement', country='US', facts=CATALOG['driver.statement'].sample('US'))
    india = render('driver.statement', country='IN', facts={**CATALOG['driver.statement'].sample('IN'),
                                                             'tips': Money(Decimal('50'), 'INR')})
    assert 'Tips' in us.text and 'Tips' in us.html
    assert 'Tips' not in india.text and 'Tips' not in india.html
    assert 'Tip (100% to your driver)' in render('ride.receipt', country='US',
                                                 facts=CATALOG['ride.receipt'].sample('US')).html
    assert 'Tip' not in render('ride.receipt', country='IN', facts=CATALOG['ride.receipt'].sample('IN')).html


@pytest.mark.django_db
def test_riders_and_drivers_are_told_to_reply_not_given_an_address(settings):
    settings.LEGAL_ENTITIES_JSON = '{"IN": {"support_email": "help-in@example.com"}}'
    text = _full('driver.kyc_approved', 'IN')[1]
    assert 'Reply to this email' in text and 'help-in@example.com' not in text


@pytest.mark.django_db
def test_language_follows_the_preference_and_falls_back_to_english():
    assert render('driver.kyc_approved', country='IN', language='hi').subject.startswith('आप')
    assert 'ఆమోదించబడింది' in render('driver.kyc_approved', country='IN', language='te').text
    assert render('driver.kyc_approved', country='IN', language='xx').subject.startswith("You're approved")
    # Console emails are English only; a Hindi preference gets English, not a blank.
    assert render('approvals.waiting', country='IN', language='hi',
                  facts=CATALOG['approvals.waiting'].sample('IN')).subject.startswith('Approval waiting')


@pytest.mark.django_db
def test_a_phone_is_masked_to_its_last_four_and_text_is_escaped():
    r = render('auth.staff_invite', country='US', facts={
        'link': 'https://app.example.com/x?a=1&b=2', 'role': '<b>Agent</b>', 'invited_by': Phone('+15550000123')})
    assert '•••• 0123' in r.text and '+15550000123' not in r.text + r.html
    assert '&lt;b&gt;Agent&lt;/b&gt;' in r.html and 'a=1&amp;b=2' in r.html


@pytest.mark.django_db
def test_no_link_means_text_only_with_the_raw_values(settings):
    from base.auth_email import send_password_reset

    class _User:
        email, country, pk = 'qa@example.com', 'IN', 1

    settings.FRONTEND_URL = ''
    settings.EMAIL_BACKEND = LOCMEM
    mail.outbox = []
    assert send_password_reset(user=_User(), uid='u1', token='t1') is True
    message = mail.outbox[0]
    assert 'uid:   u1' in message.body and not message.alternatives


@pytest.mark.django_db
class TestSendersKeepTheAllowlist:
    @pytest.fixture(autouse=True)
    def _qa(self, settings):
        settings.ENVIRONMENT = 'qa'
        settings.EMAIL_BACKEND = SMTP
        settings.EMAIL_HOST = 'smtp.example.com'
        settings.AUTH_EMAIL_ALLOWLIST = ['qa@example.com']
        settings.FRONTEND_URL = 'https://app.example.com'
        mail.outbox = []

    @pytest.mark.parametrize('sender', ['send_password_reset', 'send_email_verification', 'send_account_invite'])
    def test_auth_emails_are_refused_off_the_allowlist(self, sender, monkeypatch):
        import base.auth_email as auth_email

        calls = []
        real = auth_email.send_message
        monkeypatch.setattr(auth_email, 'send_message', lambda **kw: calls.append(kw) or real(**kw))

        class _User:
            email, country, pk = 'someone@example.org', 'US', 1

        extra = {'role_label': 'Support agent', 'invited_by': 'Ops'} if sender == 'send_account_invite' else {}
        assert getattr(auth_email, sender)(user=_User(), uid='u', token='t', **extra) is False
        assert len(calls) == 1 and calls[0]['html'] and 'https://www.qa.saaradhigo.com/' in calls[0]['body']
        assert mail.outbox == []

    def test_a_new_alert_goes_through_send_message_and_its_allowlist(self, django_capture_on_commit_callbacks):
        from base.emails import send_after_commit

        class _User:
            email, country, pk = 'someone@example.org', 'IN', 1

        with django_capture_on_commit_callbacks(execute=True):
            send_after_commit('security.password_changed', _User(), {'when': datetime.now(timezone.utc)})
        assert mail.outbox == []


@pytest.mark.django_db
def test_a_withdrawal_paid_or_failed_emails_the_driver_after_commit(settings, django_capture_on_commit_callbacks):
    from django.contrib.auth import get_user_model

    from servers.driver.models import Driver, WithdrawalRequest

    settings.EMAIL_BACKEND = LOCMEM
    user = get_user_model().objects.create(phone_number='+910000000101', email='driver1@example.com',
                                           full_name='Test Driver')
    driver = Driver.objects.create(user_id=user)
    w = WithdrawalRequest.objects.create(driver=driver, amount_minor=200000, status='processed', currency='INR')
    mail.outbox = []
    with django_capture_on_commit_callbacks(execute=True):
        w.status = 'completed'
        w.save(update_fields=['status'])
        w.save()  # unchanged status: no second email
    assert len(mail.outbox) == 1
    assert '₹2,000' in mail.outbox[0].subject and mail.outbox[0].to == ['driver1@example.com']
    with django_capture_on_commit_callbacks(execute=True):
        WithdrawalRequest.objects.filter(pk=w.pk).update(status='processed')
        w.refresh_from_db()
        w.status = 'failed'
        w.save(update_fields=['status'])
    assert len(mail.outbox) == 2 and "didn't go through" in mail.outbox[1].subject


@pytest.mark.django_db
def test_render_email_samples_writes_both_markets(tmp_path):
    from django.core.management import call_command

    call_command('render_email_samples', '--out', str(tmp_path))
    for key in KEYS:
        for market in ('in', 'us'):
            assert (tmp_path / f'{key}.{market}.html').exists() and (tmp_path / f'{key}.{market}.txt').exists()


@pytest.mark.django_db
def test_kyc_decision_and_password_change_email_the_account_holder(settings, django_capture_on_commit_callbacks):
    from django.contrib.auth import get_user_model
    from rest_framework.test import APIClient

    from servers.driver.kyc_emails import send_kyc_decision
    from servers.driver.models import Driver

    settings.EMAIL_BACKEND = LOCMEM
    from django.utils import timezone as tz
    user = get_user_model().objects.create(phone_number='+15550000102', email='driver2@example.com',
                                           email_verified_at=tz.now())
    user.set_password('battery-staple-11')
    user.save()
    driver = Driver.objects.create(user_id=user)
    driver.doc_status, driver.doc_rejection_reason = 'rejected', 'Licence photo is blurred.'
    mail.outbox = []
    with django_capture_on_commit_callbacks(execute=True):
        send_kyc_decision(driver)
    assert 'Licence photo is blurred.' in mail.outbox[0].body and 'DeepTrics LLC' in mail.outbox[0].body

    client = APIClient()
    client.force_authenticate(user)
    with django_capture_on_commit_callbacks(execute=True):
        res = client.post('/api/v1/auth/password/change/', {
            'current_password': 'battery-staple-11', 'new_password': 'battery-staple-22'}, format='json')
    assert res.status_code == 200, res.content
    assert mail.outbox[-1].subject == 'Your SaaradhiGo password was changed'


def test_the_password_changed_alert_skips_an_unverified_address(monkeypatch):
    from servers.auth_user import password_views
    sent = []
    monkeypatch.setattr('base.emails.send_after_commit', lambda *a, **k: sent.append(a))
    monkeypatch.setattr(password_views, 'email_is_verified', lambda user: False)
    password_views._security_alert(object())
    assert sent == []
    monkeypatch.setattr(password_views, 'email_is_verified', lambda user: True)
    password_views._security_alert(object())
    assert len(sent) == 1


@pytest.mark.django_db
def test_one_checkers_failed_email_never_skips_the_others(monkeypatch, django_capture_on_commit_callbacks):
    from types import SimpleNamespace

    from servers.approvals import service
    checkers = [SimpleNamespace(pk=1), SimpleNamespace(pk=2), SimpleNamespace(pk=3)]
    tried = []

    def send(key, checker, facts, country):
        tried.append(checker.pk)
        if checker.pk == 1:
            raise RuntimeError('render failed')

    monkeypatch.setattr(service, '_possible_checkers', lambda row: checkers)
    monkeypatch.setattr('base.emails.send_to_user', send)
    monkeypatch.setattr('base.refs.approval_ref', lambda row: 'APR-1')
    monkeypatch.setattr(service, 'action_for', lambda key: SimpleNamespace(description='Pay out'))
    monkeypatch.setattr('servers.approvals.describe.place_name', lambda code: 'Hyderabad')
    row = SimpleNamespace(pk=9, action_key='x', scope_node=None, country='IN', amount=None, currency='',
                          requested_at=None)
    with django_capture_on_commit_callbacks(execute=True):
        service._email_checkers(row)
    assert tried == [1, 2, 3]


# --- 16 Dec (owner): warm, plain wording, greeted by first name --------------------------------
from string import Formatter  # noqa: E402

from base.emails.render import STAFF_KEYS, first_name  # noqa: E402
from base.emails.strings import LANGUAGES, STRINGS  # noqa: E402

GREETING = {'en': ('Hi Srini,', 'Hi there,'), 'hi': ('नमस्ते Srini,', 'नमस्ते,'), 'te': ('నమస్కారం Srini,', 'నమస్కారం,')}


@pytest.mark.parametrize('full,expected', [
    ('Srini Mekala', 'Srini'), ('  Asha  ', 'Asha'), ('', ''), (None, ''),
    ('rider@example.com', ''), ('+919000000001', ''),
])
def test_first_name_is_the_first_word_never_an_email_or_phone(full, expected):
    assert first_name(full) == expected


@pytest.mark.django_db
@pytest.mark.parametrize('language', LANGUAGES)
def test_customer_greeting_uses_the_first_name_with_a_fallback(language):
    named, anon = GREETING[language]
    facts = {**CATALOG['driver.kyc_approved'].sample('IN'), 'first_name': 'Srini Mekala'}
    r = render('driver.kyc_approved', country='IN', language=language, facts=facts)
    assert named in r.text and named in r.html and 'Mekala' not in r.text + r.html
    r = render('driver.kyc_approved', country='IN', language=language, facts={'first_name': ''})
    assert anon in r.text and anon in r.html


@pytest.mark.django_db
def test_send_to_user_greets_by_first_name(settings):
    from types import SimpleNamespace

    from base.emails import send_to_user
    settings.EMAIL_BACKEND = LOCMEM
    mail.outbox = []
    user = SimpleNamespace(email='qa@example.com', full_name='Srini Mekala', country='IN', pk=1)
    send_to_user('driver.kyc_approved', user, {})
    assert mail.outbox[0].body.split('\n')[2] == 'Hi Srini,'
    assert 'Mekala' not in mail.outbox[0].body


@pytest.mark.django_db
def test_password_reset_reads_exactly_as_the_owner_wrote_it(settings):
    from base.auth_email import send_password_reset

    class _User:
        email, country, pk, full_name = 'qa@example.com', 'IN', 1, 'Srini Mekala'

    settings.EMAIL_BACKEND = LOCMEM
    settings.FRONTEND_URL = 'https://app.example.com'
    settings.PASSWORD_RESET_TIMEOUT = 7200
    mail.outbox = []
    assert send_password_reset(user=_User(), uid='u1', token='t1') is True
    m = mail.outbox[0]
    assert m.subject == 'Reset your SaaradhiGo password'
    for line in ('Hi Srini,',
                 'We received a request to reset your SaaradhiGo password. Tap the button below to choose a new one.',
                 'This link works once and expires in 2 hours.',
                 "Didn't ask for this? You can ignore this email; your password stays the same."):
        assert line in m.body, line
    assert m.body.index('expires in 2 hours') < m.body.index("Didn't ask for this?")
    settings.PASSWORD_RESET_TIMEOUT = 1800
    send_password_reset(user=_User(), uid='u1', token='t1')
    assert 'expires in 30 minutes' in mail.outbox[1].body


def _placeholders(text):
    return {name for _, name, _, _ in Formatter().parse(text) if name}


@pytest.mark.parametrize('key', KEYS)
def test_every_language_has_every_string_and_every_placeholder_is_supplied(key):
    table = STRINGS[key]
    known = ({'brand', 'support', 'first_name'} | set(CATALOG[key].sample('IN')) | set(CATALOG[key].sample('US')))
    for language, words in table.items():
        if language != 'en' and set(words) != {'subject'}:
            assert set(words) == set(table['en']), (key, language)
        for name, text in words.items():
            assert _placeholders(text) <= known, (key, language, name)


@pytest.mark.django_db
@pytest.mark.parametrize('key', KEYS)
@pytest.mark.parametrize('language', LANGUAGES)
def test_every_key_renders_in_every_language_without_a_raw_placeholder(key, language):
    for market in ('IN', 'US'):
        r = render(key, country=market, language=language, facts=CATALOG[key].sample(market))
        for part in (r.subject, r.text):
            assert not re.search(r'\{\w+\}|\{\{|\}\}|\{%', part), (key, language, market, part)
        assert not re.search(r'\{[a-z_]+\}', r.html), (key, language, market)
        assert r.subject.strip() and r.text.strip()


def test_no_customer_email_says_someone_or_talks_like_a_system():
    for key, table in STRINGS.items():
        if key in STAFF_KEYS:
            continue
        for words in table.values():
            for text in words.values():
                for banned in ('Someone', 'account holder', 'the platform', 'transaction', 'values'):
                    assert banned.lower() not in text.lower(), (key, banned, text)


# 16 Dec: one button per customer email, the receipt subject's time, and a hostile first name.
@pytest.mark.django_db
@pytest.mark.parametrize('key', [k for k in KEYS if k not in STAFF_KEYS])
@pytest.mark.parametrize('language', LANGUAGES)
@pytest.mark.parametrize('market', ['IN', 'US'])
def test_a_customer_email_has_at_most_one_button(key, language, market):
    r = render(key, country=market, language=language, facts=CATALOG[key].sample(market))
    _, html = with_entity_footer(r.text, r.html, market)
    assert len(re.findall(r'<a\s', html)) <= 1, (key, language, market)


def test_the_receipt_subject_has_the_trips_local_time():
    from types import SimpleNamespace

    from servers.ride.receipts import _receipt_day

    when = datetime(2026, 12, 16, 10, 19, tzinfo=timezone.utc)  # 3:49 PM in India, 3:19 AM in Boise
    india = SimpleNamespace(zone=SimpleNamespace(country='IN', timezone_name='Asia/Kolkata'))
    usa = SimpleNamespace(zone=SimpleNamespace(country='US', timezone_name='America/Boise'))
    assert _receipt_day(india, when) == '16 Dec, 3:49 PM'
    assert _receipt_day(usa, when) == 'Dec 16, 3:19 AM'


@pytest.mark.django_db
@pytest.mark.parametrize('market,day', [('IN', '16 Dec, 3:49 PM'), ('US', 'Dec 16, 3:23 PM')])
def test_every_receipt_subject_keeps_the_date_and_time(market, day):
    facts = {**CATALOG['ride.receipt'].sample(market), 'day': day}
    assert render('ride.receipt', country=market, language='en', facts=facts).subject == f'Your SaaradhiGo receipt: {day}'
    for language in ('hi', 'te'):
        assert day in render('ride.receipt', country=market, language=language, facts=facts).subject


@pytest.mark.django_db
@pytest.mark.parametrize('market', ['IN', 'US'])
def test_the_receipt_body_opens_warmly_in_html_and_text(market):
    facts = {**CATALOG['ride.receipt'].sample(market), 'first_name': 'Asha Rao'}
    r = render('ride.receipt', country=market, facts=facts)
    import html as htmllib
    for part in (r.text, htmllib.unescape(r.html)):
        assert 'Hi Asha,' in part and "Thanks for riding with SaaradhiGo. Here's your receipt." in part
        assert 'Something not right with this fare?' in part
        assert 'Dear' not in part and 'Thank you for' not in part
    assert r.text.index('Hi Asha,') < r.text.index('Thanks for riding') < r.text.index('Something not right')

from tests.test_usa_payments_1114 import _trip, world  # noqa: E402,F401  (the US trip fixture)

HOSTILE = ['<b>x</b>', '<script>alert</script>']


@pytest.mark.django_db
@pytest.mark.parametrize('name', HOSTILE)
@pytest.mark.parametrize('key', [k for k in KEYS if k not in STAFF_KEYS])
def test_a_hostile_first_name_is_escaped_in_every_customer_html(key, name):
    r = render(key, country='IN', facts={**CATALOG[key].sample('IN'), 'first_name': name})
    assert '<script' not in r.html and '<b>x</b>' not in r.html


@pytest.mark.django_db
@pytest.mark.parametrize('name', HOSTILE)
def test_a_hostile_first_name_is_escaped_in_the_receipt_pdf(name, world):
    from unittest import mock

    import reportlab.platypus as platypus

    from servers.ride.models import Receipt
    from servers.ride.receipts import _build_receipt_pdf, _render_receipt_html

    w = world
    w['rider'].full_name = name
    w['rider'].save()
    trip = _trip(w)
    receipt = Receipt.objects.create(trip_id=trip, user_id=w['rider'], receipt_number='SG-TEST-9',
                                     total_fare=Decimal('18.40'), gst_amount=Decimal('0'), currency='USD',
                                     html_body='<p>x</p>')
    seen, real = [], platypus.Paragraph

    def spy(text, *args, **kwargs):
        seen.append(text)
        return real(text, *args, **kwargs)

    with mock.patch.object(platypus, 'Paragraph', spy):
        assert _build_receipt_pdf(receipt)
    greeting = next(t for t in seen if str(t).startswith('Hi '))
    assert '<script' not in greeting and '<b>' not in greeting and '&lt;' in greeting
    html = _render_receipt_html(trip, w['rider'], 'SG-TEST-9', Decimal('0'), Decimal('0'), None, currency='USD')
    assert '<script' not in html and '<b>x</b>' not in html
