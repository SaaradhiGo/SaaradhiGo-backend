"""QA only: send one test push, synchronously, to each given user's stored device token.

Proves the Firebase key and a device's registration end to end. Prints one line per user:
id, role and the outcome (or the error class), never the token or any personal data."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from servers.notifications.direct.push import send_test_push


class Command(BaseCommand):
    help = 'QA: send a test push to the given user ids (outcome per user only).'

    def add_arguments(self, parser):
        parser.add_argument('--user-id', type=int, nargs='+', required=True, dest='user_ids')

    def handle(self, *args, user_ids, **opts):
        from django.contrib.auth import get_user_model

        if settings.IS_PRODUCTION:
            raise CommandError('QA only.')
        User = get_user_model()
        for uid in user_ids[:5]:
            user = User.objects.filter(pk=uid).only('id', 'role', 'fcm_token').first()
            outcome = send_test_push(user) if user else 'no such user'
            role = getattr(user, 'role', '-')
            self.stdout.write(f'qa_push_test: user id={uid} role={role} {outcome}')
