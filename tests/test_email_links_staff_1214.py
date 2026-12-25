"""14 Dec (owner, Gmail check of the samples): links use the recipient's market host, plain-text
money keeps thousands separators, the invite names the inviter (never a phone), and staff emails
name the internal support contact."""
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core import mail
from django.core.management import call_command

import base.auth_email as auth_email
from base.emails.catalog import CATALOG
from base.emails.render import STAFF_KEYS, render
from tests.notifications_support import geo  # noqa: F401 - fixture

HOSTS = {
    ('production', 'IN'): ('https://www.saaradhigo.com', 'https://admin.saaradhigo.com'),
    ('production', 'US'): ('https://www.us.saaradhigo.com', 'https://admin.us.saaradhigo.com'),
    ('qa', 'IN'): ('https://www.qa.saaradhigo.com', 'https://admin.qa.saaradhigo.com'),
    ('qa', 'US'): ('https://www.qa.saaradhigo.com', 'https://admin.qa.saaradhigo.com'),
}
CASES = list(HOSTS)


@pytest.fixture
def environment(settings):
    def _set(env):
        settings.ENVIRONMENT = env
        settings.IS_PRODUCTION = env == 'production'
        settings.MARKETS_DIRECTORY = ''
        settings.DEPLOYMENT_MARKETS = ''
        settings.DEPLOY_MARKET = '' if env == 'production' else 'IN'  # QA's infra sets IN
        settings.FRONTEND_URL = 'https://frontend.example.com'
    return _set


@pytest.fixture
def captured(monkeypatch):
    calls = []
    monkeypatch.setattr(auth_email, 'send_message', lambda **kw: calls.append(kw) or (True, ''))
    return calls


@pytest.mark.parametrize('env,market', CASES)
@pytest.mark.parametrize('sender,path', [('send_password_reset', '/reset-password'),
                                         ('send_email_verification', '/verify-email'),
                                         ('send_account_invite', '/reset-password')])
def test_auth_links_use_the_recipients_market_host(env, market, sender, path, environment, captured):
    environment(env)
    user = SimpleNamespace(email='person@example.com', country=market, pk=1)
    extra = {'role_label': 'an operator', 'invited_by': 'Priya S., Super admin'} if sender == 'send_account_invite' else {}
    assert getattr(auth_email, sender)(user=user, uid='u1', token='t1', **extra) is True
    web, _admin = HOSTS[(env, market)]
    assert f'{web}{path}?uid=u1&token=t1' in captured[0]['body']
    assert 'example.com' not in captured[0]['body'] + captured[0]['html']


def test_no_directory_falls_back_to_frontend_url(environment, captured):
    environment('development')
    user = SimpleNamespace(email='person@example.com', country='IN', pk=1)
    auth_email.send_password_reset(user=user, uid='u1', token='t1')
    assert 'https://frontend.example.com/reset-password?uid=u1&token=t1' in captured[0]['body']


@pytest.mark.django_db
@pytest.mark.parametrize('env,market', CASES)
def test_approval_email_links_to_the_markets_console(env, market, environment, monkeypatch,
                                                     django_capture_on_commit_callbacks):
    import base.refs
    import servers.approvals.describe as describe
    import servers.approvals.service as service

    environment(env)
    sent = []
    monkeypatch.setattr(base.refs, 'approval_ref', lambda row: 'APR-1')
    monkeypatch.setattr(service, 'action_for', lambda key: SimpleNamespace(description='Refund'))
    monkeypatch.setattr(describe, 'place_name', lambda code: 'Place')
    monkeypatch.setattr(service, '_possible_checkers', lambda row: [SimpleNamespace(pk=7)])
    monkeypatch.setattr('base.emails.send_to_user', lambda key, user, facts, country=None: sent.append(facts))
    row = SimpleNamespace(pk=1, action_key='x', scope_node=None, country=market, amount=Decimal('5'),
                          currency='USD' if market == 'US' else 'INR', requested_at=datetime.now(timezone.utc))
    with django_capture_on_commit_callbacks(execute=True):
        service._email_checkers(row)
    assert sent[0]['link'] == f'{HOSTS[(env, market)][1]}/ops/approvals'


def test_qa_samples_use_qa_hosts_and_formatted_money(environment, settings):
    environment('qa')
    settings.AUTH_EMAIL_ALLOWLIST = ['qa-inbox@example.com']
    mail.outbox = []
    keys = 'payout.withdrawal_paid,reports.city_ops_daily,approvals.waiting,auth.staff_invite'
    call_command('send_email_samples', prefix='QA2', keys=keys, stdout=StringIO())
    assert sorted(m.subject for m in mail.outbox) == sorted(
        f'[QA2] {k} {m}' for k in keys.split(',') for m in ('IN', 'US'))
    text = {m.subject: m.body for m in mail.outbox}
    for subject, body in text.items():
        assert 'example.com/' not in body, subject
    assert 'https://admin.qa.saaradhigo.com/ops/reports' in text['[QA2] reports.city_ops_daily IN']
    assert 'https://www.qa.saaradhigo.com/reset-password?' in text['[QA2] auth.staff_invite US']
    # Plain text uses the same money formatter as the HTML: thousands separators.
    assert '₹2,000' in text['[QA2] payout.withdrawal_paid IN']
    assert '₹21,400' in text['[QA2] reports.city_ops_daily IN']
    assert '$2,140.00' in text['[QA2] reports.city_ops_daily US']


def test_unknown_sample_key_is_refused(settings):
    from django.core.management import CommandError

    settings.IS_PRODUCTION = False
    with pytest.raises(CommandError):
        call_command('send_email_samples', keys='no.such', stdout=StringIO())


@pytest.mark.parametrize('market', ['IN', 'US'])
def test_staff_emails_name_the_internal_contact(market, settings):
    settings.INTERNAL_SUPPORT_CONTACT = 'ops-help@example.com'
    for key in STAFF_KEYS:
        r = render(key, country=market, facts=CATALOG[key].sample(market))
        assert 'ops-help@example.com' in r.text and 'Use Help' not in r.text + r.html, key
    rider = render('ride.receipt', country=market, facts=CATALOG['ride.receipt'].sample(market))
    assert 'ops-help@example.com' not in rider.text


@pytest.mark.django_db
def test_inviter_label_is_name_and_role_never_a_phone(geo):
    from tests.finance_world import operator
    from servers.auth_user.invite_views import inviter_label

    _client, actor = operator('super_admin', geo)
    actor.full_name = 'Priya S.'
    actor.save(update_fields=['full_name'])
    label = inviter_label(actor)
    assert label.startswith('Priya S., ') and len(label) > len('Priya S., ')
    actor.full_name = ''
    actor.save(update_fields=['full_name'])
    label = inviter_label(actor)
    assert actor.phone_number[-4:] not in label and 'administrator' in label


@pytest.mark.django_db
@pytest.mark.parametrize('deploy,phone', [('US', 'inv-abc123'), ('US', '+919810000001'),
                                          ('IN', '+12085550101'), ('IN', 'inv-def456')])
def test_a_single_market_deployment_links_to_its_own_host(deploy, phone, environment, captured, settings):
    """Review of #388: an email-only invite (placeholder phone) or a staff member with the other
    country's number still gets this deployment's host, where their token exists."""
    from django.contrib.auth import get_user_model

    environment('production')
    settings.DEPLOY_MARKET = deploy
    user = get_user_model().objects.create(phone_number=phone, username=phone, email='staff@example.com',
                                           role='admin', is_staff=True)
    auth_email.send_account_invite(user=user, uid='u1', token='t1', role_label='an operator', invited_by='P, R')
    web = HOSTS[('production', deploy)][0]
    assert f'{web}/reset-password?uid=u1&token=t1' in captured[0]['body']


@pytest.mark.django_db
def test_approval_with_no_country_links_to_the_deployments_console(environment, settings, monkeypatch,
                                                                    django_capture_on_commit_callbacks):
    import base.refs
    import servers.approvals.describe as describe
    import servers.approvals.service as service

    environment('production')
    settings.DEPLOY_MARKET = 'US'
    sent = []
    monkeypatch.setattr(base.refs, 'approval_ref', lambda row: 'APR-1')
    monkeypatch.setattr(service, 'action_for', lambda key: SimpleNamespace(description='Refund'))
    monkeypatch.setattr(describe, 'place_name', lambda code: 'Place')
    monkeypatch.setattr(service, '_possible_checkers', lambda row: [SimpleNamespace(pk=7)])
    monkeypatch.setattr('base.emails.send_to_user', lambda key, user, facts, country=None: sent.append(facts))
    row = SimpleNamespace(pk=1, action_key='x', scope_node=None, country='', amount=None, currency='',
                          requested_at=datetime.now(timezone.utc))
    with django_capture_on_commit_callbacks(execute=True):
        service._email_checkers(row)
    assert sent[0]['link'] == 'https://admin.us.saaradhigo.com/ops/approvals'
