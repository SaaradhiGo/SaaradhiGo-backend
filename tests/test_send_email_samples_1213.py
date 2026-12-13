"""send_email_samples: every template once per market to the exact allowlisted inbox, subject
"[QA] <template> <IN|US>"; refused in production; no address in its output."""
from io import StringIO

import pytest
from django.core import mail
from django.core.management import CommandError, call_command

from base.emails.catalog import CATALOG

INBOX = 'qa-inbox@example.com'


def test_every_template_once_per_market(settings):
    settings.IS_PRODUCTION = False
    settings.AUTH_EMAIL_ALLOWLIST = [INBOX, '@example.org']
    out = StringIO()
    call_command('send_email_samples', stdout=out)
    subjects = sorted(m.subject for m in mail.outbox)
    assert subjects == sorted(f'[QA] {k} {m}' for k in CATALOG for m in ('IN', 'US'))
    assert all(m.to == [INBOX] for m in mail.outbox)
    assert INBOX not in out.getvalue() and f'{2 * len(CATALOG)} sent' in out.getvalue()


def test_refused_in_production(settings):
    settings.IS_PRODUCTION = True
    settings.AUTH_EMAIL_ALLOWLIST = [INBOX]
    with pytest.raises(CommandError):
        call_command('send_email_samples')
    assert mail.outbox == []


def test_needs_an_exact_address(settings):
    settings.IS_PRODUCTION = False
    settings.AUTH_EMAIL_ALLOWLIST = ['@example.org']
    with pytest.raises(CommandError):
        call_command('send_email_samples')
