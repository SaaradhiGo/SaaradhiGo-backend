"""Move photos still in the public bucket to the private one (rounds 14 and 15).

    python manage.py move_photos_private

Profile photos (User.avatar, Driver.photo_pending) and the five vehicle photos. Migrations
driver/0061 and driver/0062 do this on deploy, and the QA deploy re-runs it afterwards for photos
written by old containers during the deploy window. Idempotent; skipped when both stores are one
bucket. Counts only in the output.
"""
from django.apps import apps
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Move profile and vehicle photo objects from public to private storage.'

    def handle(self, *args, **options):
        from servers.auth_user.photo_storage import COLUMNS, VEHICLE_COLUMNS, run

        for label, columns in (('profile', COLUMNS), ('vehicle', VEHICLE_COLUMNS)):
            counts = run(apps.get_model, columns)
            self.stdout.write(f'move_photos_private {label}: ' + ' '.join(f'{k}={v}' for k, v in counts.items()))
