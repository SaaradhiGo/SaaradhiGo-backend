"""Write the Telangana gig-worker database for a period (docs/telangana-gig-worker-export.md).

    python manage.py export_gig_workers [--period 2026-W51|2026-Q4|2026-11] [--rebuild] --actor-email <operator>
    python manage.py export_gig_workers --dry-run    # counts and columns only; writes nothing
"""

from django.core.management.base import BaseCommand, CommandError

from servers.admin_audit.actor_option import add_actor_argument, actor_label, attributed, require_actor
from servers.driver import gig_export

COMMAND = 'export_gig_workers'


class Command(BaseCommand):
    help = 'Store the Telangana gig-worker database for one period in the private bucket (idempotent).'

    def add_arguments(self, parser):
        parser.add_argument('--period', help='2026-W51, 2026-Q4 or 2026-11 (default: the last completed week)')
        parser.add_argument('--rebuild', action='store_true', help='replace the stored file for the period')
        parser.add_argument('--dry-run', action='store_true', help='print counts and columns; write nothing')
        add_actor_argument(parser)

    def handle(self, *args, **options):
        try:
            period = (gig_export.parse_period(options['period']) if options.get('period')
                      else gig_export.last_completed_week())
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if options['dry_run']:
            counts = gig_export.build(period)[1]
            for line in gig_export.summary_lines(period, counts):
                self.stdout.write(line)
            self.stdout.write('gig export: dry run, nothing stored')
            return
        try:
            gig_export.require_complete(period)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        actor = require_actor(options, COMMAND)
        with attributed(actor, COMMAND, reason=f'Gig-worker export {period.label}'):
            row, written = gig_export.run(period, actor_label=actor_label(actor, COMMAND),
                                          rebuild=options['rebuild'])
        for line in gig_export.summary_lines(period, row.counts):
            self.stdout.write(line)
        self.stdout.write(f'gig export: {"stored" if written else "already stored, unchanged"} '
                          f'(export #{row.pk}, sha256 {row.sha256[:12]})')
