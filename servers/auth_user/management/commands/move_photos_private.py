"""Move profile photos still in the public bucket to the private one (round 14).

    python manage.py move_photos_private

The migration driver/0061 does this on deploy; this re-runs it (idempotent) if any object failed.
Counts only in the output.
"""
from django.apps import apps
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Move User.avatar and Driver.photo_pending objects from public to private storage.'

    def handle(self, *args, **options):
        from servers.auth_user.photo_storage import run

        counts = run(apps.get_model)
        self.stdout.write('move_photos_private: ' + ' '.join(f'{k}={v}' for k, v in counts.items()))
