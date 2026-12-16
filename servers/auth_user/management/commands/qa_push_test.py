"""QA only: send one test push, synchronously, to each given user's stored device token.

Proves the Firebase key and a device's registration end to end. Prints one line per user:
id, role and the outcome (or the error class), never the token or any personal data."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from integrations.push import fcm_direct


class Command(BaseCommand):
    help = 'QA: send a test push to the given user ids (outcome per user only).'

    def add_arguments(self, parser):
        parser.add_argument('--user-id', type=int, nargs='+', required=True, dest='user_ids')

    def handle(self, *args, user_ids, **opts):
        from django.contrib.auth import get_user_model

        if settings.IS_PRODUCTION:
            raise CommandError('QA only.')
        fcm_direct.ensure_initialised()
        if not fcm_direct.is_initialised():
            raise CommandError('Firebase is not initialised (no usable credentials).')
        User = get_user_model()
        for uid in user_ids[:5]:
            user = User.objects.filter(pk=uid).only('id', 'role', 'fcm_token').first()
            if user is None:
                outcome = 'no such user'
            elif not user.fcm_token:
                outcome = 'no device token'
            else:
                try:
                    fcm_direct.send(user.fcm_token, 'SaaradhiGo test',
                                    'QA push test. You can ignore this.', {'type': 'qa_push_test'})
                    outcome = 'sent'
                except Exception as exc:  # noqa: BLE001 -- class name only, never the token
                    outcome = f'failed ({type(exc).__name__})'
            role = getattr(user, 'role', '-')
            self.stdout.write(f'qa_push_test: user id={uid} role={role} {outcome}')
