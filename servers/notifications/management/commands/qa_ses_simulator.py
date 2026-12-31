"""Round 19: prove SES events on QA with the SES mailbox simulator (never a real person).

  send    one email each to success@, bounce@ and complaint@simulator.amazonses.com
  report  per simulator address: the EmailEvents recorded (delivery/bounce/complaint), whether the
          address is now suppressed, and what a second send does (blocked once suppressed)

Prints simulator local parts, counts and outcomes only. Refuses production.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

SIMULATOR = ('success', 'bounce', 'complaint')


def _address(name):
    return f'{name}@simulator.amazonses.com'


class Command(BaseCommand):
    help = 'QA: SES mailbox simulator send / report (round 19).'

    def add_arguments(self, parser):
        parser.add_argument('mode', choices=['send', 'report'])

    def handle(self, *args, mode, **options):
        if str(getattr(settings, 'ENVIRONMENT', '')).lower() == 'production':
            raise CommandError('Refused: production.')
        from base.auth_email import email_suppressed
        from base.encrypted import fingerprint
        from servers.notifications.direct.email import send_email
        from servers.notifications.models import EmailEvent

        if mode == 'send':
            for name in SIMULATOR:
                sent, reason = send_email(to=_address(name), subject=f'[QA] SES simulator {name}',
                                          body='SaaradhiGo QA: SES event test. Nobody reads this.')
                self.stdout.write(f'ses simulator send {name}: {"sent" if sent else reason}')
            return
        for name in SIMULATOR:
            fp = fingerprint(_address(name))
            events = sorted(EmailEvent.objects.filter(recipient_fingerprint=fp)
                            .values_list('event', flat=True).distinct())
            suppressed = email_suppressed(_address(name))
            line = f'ses simulator {name}: events={",".join(events) or "none"} suppressed={suppressed}'
            if suppressed:
                sent, reason = send_email(to=_address(name), subject=f'[QA] SES simulator {name} again',
                                          body='SaaradhiGo QA: this second send should be blocked.')
                line += f' second_send={"sent" if sent else "blocked"}'
            self.stdout.write(line)
