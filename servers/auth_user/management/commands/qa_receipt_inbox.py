"""QA only: point one test rider per market at the allowlisted test inbox so receipts can be seen
arriving. One address can sit on one account (unique email), so it moves: run IN, trip, then US.
Prints ids and a masked old address, never the inbox."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

# QA riders (user ids): 69 Hyderabad, 71 Treasure Valley. 326 (qa.rider-receipt) and 57/58 are left alone.
RIDERS = {'IN': 69, 'US': 71}


def _mask(email):
    local, _, domain = (email or '').partition('@')
    return f'{local[:2]}***@{domain}' if domain else '(none)'


class Command(BaseCommand):
    help = 'QA: set the test rider of one market to the allowlisted inbox, verified.'

    def add_arguments(self, parser):
        parser.add_argument('--country', choices=sorted(RIDERS), required=True)

    def handle(self, *args, country, **opts):
        from django.contrib.auth import get_user_model

        if settings.IS_PRODUCTION:
            raise CommandError('QA only.')
        # An exact address, not a "@domain" rule.
        inbox = next((a.strip() for a in getattr(settings, 'AUTH_EMAIL_ALLOWLIST', []) if '@' in a.strip()[1:]), '')
        if not inbox:
            raise CommandError('AUTH_EMAIL_ALLOWLIST holds no exact address.')
        User = get_user_model()
        user = User.objects.filter(pk=RIDERS[country], role='rider').first()
        if user is None:
            raise CommandError(f'No rider {RIDERS[country]}.')
        # Free the address from the other market's rider (the only other holder this task creates).
        other = User.objects.filter(email__iexact=inbox).exclude(pk=user.pk).first()
        if other is not None:
            if other.pk not in RIDERS.values():
                raise CommandError(f'The inbox is already on another account (id={other.pk}, role={other.role}); not touching it.')
            User.objects.filter(pk=other.pk).update(email=None, email_verified_at=None)
        before = _mask(user.email)
        User.objects.filter(pk=user.pk).update(email=inbox, email_verified_at=timezone.now())
        self.stdout.write(f'qa_receipt_inbox: {country} rider id={user.pk} email {before} -> test inbox, verified')
