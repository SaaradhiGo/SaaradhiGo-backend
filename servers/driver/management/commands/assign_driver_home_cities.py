"""Give drivers with no home city the city we can tell them by (round 14, 24 Dec).

    python manage.py assign_driver_home_cities           # report: counts only, writes nothing
    python manage.py assign_driver_home_cities --apply   # assign, one audit row per driver

Same rules as the app path (`servers.driver.home_city`): the current address's city, else the last
known location; a home city already set is never changed. Idempotent. Counts only in the output,
never names or addresses. Run on QA through the qa-ops workflow (task driver_home_cities).
"""
from django.core.management.base import BaseCommand

from servers.admin_audit.context import audit_context

ACTOR_LABEL = 'assign_driver_home_cities'


class Command(BaseCommand):
    help = 'Assign a home city to drivers who have none, from their address or last location.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the assignments (default: report).')

    def handle(self, *args, apply=False, **options):
        from servers.driver.home_city import backfill

        with audit_context(actor_label=ACTOR_LABEL,
                           reason='Round 14: self-registered drivers placed in their own city'):
            counts = backfill(apply=apply)
        self.stdout.write('assign_driver_home_cities: ' + ' '.join(f'{k}={v}' for k, v in counts.items()))
