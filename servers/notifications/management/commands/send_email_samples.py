"""Send every transactional email once for a sample India and US recipient (invented data) to the
exact addresses in AUTH_EMAIL_ALLOWLIST, subject "[<prefix>] <template> <IN|US>" (prefix QA by
default; --keys limits it to some templates). Never in production. Prints counts only, never an address."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from servers.notifications.direct.email import send_email
from base.emails.catalog import CATALOG
from base.emails.render import render


class Command(BaseCommand):
    help = 'Send every email template (IN and US samples) to the exact addresses in AUTH_EMAIL_ALLOWLIST.'

    def add_arguments(self, parser):
        parser.add_argument('--prefix', default='QA')
        parser.add_argument('--keys', default='', help='Comma-separated template keys; empty sends all.')

    def handle(self, *args, **options):
        prefix = options['prefix']
        keys = [k for k in options['keys'].split(',') if k]
        unknown = [k for k in keys if k not in CATALOG]
        if unknown or not prefix.isalnum():
            raise CommandError(f'Unknown template(s) {unknown} or a prefix that is not letters/digits.')
        if getattr(settings, 'IS_PRODUCTION', False):
            raise CommandError('Refused: samples are never sent from production.')
        inboxes = [a for a in getattr(settings, 'AUTH_EMAIL_ALLOWLIST', []) if '@' in a and not a.startswith('@')]
        if not inboxes:
            raise CommandError('No exact address in AUTH_EMAIL_ALLOWLIST.')
        sent = failed = 0
        for key, spec in sorted(CATALOG.items()):
            if keys and key not in keys:
                continue
            for market in ('IN', 'US'):
                r = render(key, country=market, language='en', facts=spec.sample(market))
                for to in inboxes:
                    ok, reason = send_email(to=to, subject=f'[{prefix}] {key} {market}', body=r.text,
                                            html=r.html, country=market)
                    sent, failed = sent + ok, failed + (not ok)
                    if not ok:
                        self.stderr.write(f'{key} {market}: not sent ({reason.split(":")[0]})')
        self.stdout.write(f'email samples: {sent} sent, {failed} failed, {len(inboxes)} inbox(es)')
        if failed:
            raise CommandError(f'{failed} sample(s) not sent')
