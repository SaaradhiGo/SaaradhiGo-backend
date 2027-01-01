"""QA only (round 22): set a Play driver tester's vehicle insurance to expire in N days (default 20),
then run the daily expiry reminder, so the document expiry warning can be seen on the phone. Prints
the previous date so it can be put back with --restore. Ids and dates only; fails closed outside QA.

    manage.py qa_tester_doc_expiry --country IN --days 20
    manage.py qa_tester_doc_expiry --country IN --restore 2027-02-17
"""
from datetime import date, timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from servers.driver.management.commands.qa_drivers_nearby import TESTER_PREFIX

CALLING = {'IN': '+91', 'US': '+1'}


class Command(BaseCommand):
    help = "QA only: move a Play driver tester's insurance expiry close, to show the expiry warning."

    def add_arguments(self, parser):
        parser.add_argument('--country', required=True, choices=sorted(CALLING))
        parser.add_argument('--days', type=int, default=20)
        parser.add_argument('--restore', default='', help='YYYY-MM-DD: put this date back')
        parser.add_argument('--driver-id', type=int, default=None)

    def handle(self, *args, country, days, restore='', driver_id=None, **opts):
        if settings.IS_PRODUCTION or (settings.ENVIRONMENT or '').strip().lower() != 'qa':
            raise CommandError('QA only.')
        if not 1 <= days <= 60:
            raise CommandError('--days: 1 to 60')
        from servers.driver.models import Driver, Vehicle
        from servers.driver.tasks import remind_expiring_documents

        testers = (Driver.objects.filter(user_id__email__istartswith=TESTER_PREFIX,
                                         user_id__phone_number__startswith=CALLING[country],
                                         active_vehicle__isnull=False).order_by('id'))
        if driver_id is not None:
            testers = testers.filter(pk=driver_id)
        found = list(testers[:3])
        if len(found) != 1:
            raise CommandError(f'expected one {country} driver tester with a vehicle, found {len(found)}; '
                               'pass --driver-id')
        driver = found[0]
        vehicle = Vehicle.objects.get(pk=driver.active_vehicle_id)
        before = vehicle.insurance_expiry
        new = date.fromisoformat(restore) if restore else timezone.localdate() + timedelta(days=days)
        Vehicle.objects.filter(pk=vehicle.pk).update(insurance_expiry=new)
        self.stdout.write(f'qa_tester_doc_expiry: driver {driver.id} vehicle {vehicle.id} insurance expiry '
                          f'{before} -> {new}')
        if not restore:
            self.stdout.write(f'qa_tester_doc_expiry: reminders queued {remind_expiring_documents()}')
