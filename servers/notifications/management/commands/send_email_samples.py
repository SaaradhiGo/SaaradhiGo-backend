"""Send every transactional email once for a sample India and US recipient (invented data) to the
exact addresses in AUTH_EMAIL_ALLOWLIST, subject "[QA] <template> <IN|US>". Never in production.
Prints counts only, never an address."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from base.auth_email import send_message
from base.emails.catalog import CATALOG
from base.emails.render import render


class Command(BaseCommand):
    help = 'Send every email template (IN and US samples) to the exact addresses in AUTH_EMAIL_ALLOWLIST.'

    def handle(self, *args, **options):
        if getattr(settings, 'IS_PRODUCTION', False):
            raise CommandError('Refused: samples are never sent from production.')
        inboxes = [a for a in getattr(settings, 'AUTH_EMAIL_ALLOWLIST', []) if '@' in a and not a.startswith('@')]
        if not inboxes:
            raise CommandError('No exact address in AUTH_EMAIL_ALLOWLIST.')
        sent = failed = 0
        for key, spec in sorted(CATALOG.items()):
            for market in ('IN', 'US'):
                r = render(key, country=market, language='en', facts=spec.sample(market))
                for to in inboxes:
                    ok, reason = send_message(to=to, subject=f'[QA] {key} {market}', body=r.text,
                                              html=r.html, country=market)
                    sent, failed = sent + ok, failed + (not ok)
                    if not ok:
                        self.stderr.write(f'{key} {market}: not sent ({reason.split(":")[0]})')
        self.stdout.write(f'email samples: {sent} sent, {failed} failed, {len(inboxes)} inbox(es)')
        if failed:
            raise CommandError(f'{failed} sample(s) not sent')
