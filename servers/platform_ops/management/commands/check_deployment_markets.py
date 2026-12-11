"""Fail the deploy when the database holds rows of a market this deployment does not serve.

Run by every deploy right after `migrate` (infra/qa/files/deploy.sh, the production job). Counts
cities, service zones, riders and drivers, and trips per other market; prints counts only, never
names or numbers. Exit code 1 stops the rollout.
"""
from django.core.management.base import BaseCommand, CommandError

from base.deployment_markets import markets
from base.countries import COUNTRIES


def foreign_counts():
    """{market: {kind: count}} for every market not served here, non-zero counts only."""
    from django.contrib.auth import get_user_model
    from servers.admin_access.models import CITY, GeoNode
    from servers.pricing.models import ServiceZone
    from servers.ride.models import Trip

    out = {}
    for code, country in COUNTRIES.items():
        if code in markets():
            continue
        counts = {
            'cities': GeoNode.objects.filter(kind=CITY, path__startswith=f'GLOBAL/{code}/').count(),
            'service_zones': ServiceZone.objects.filter(country__iexact=code).count(),
            'riders_and_drivers': get_user_model().objects.filter(
                role__in=('rider', 'driver'), phone_number__startswith=f'+{country.calling_code}').count(),
            'trips': Trip.objects.filter(zone__country__iexact=code).count(),
        }
        counts = {k: v for k, v in counts.items() if v}
        if counts:
            out[code] = counts
    return out


class Command(BaseCommand):
    help = "Fail when the database holds another market's rows (DEPLOYMENT_MARKETS)."

    def handle(self, *args, **options):
        from django.conf import settings
        if (getattr(settings, 'IS_PRODUCTION', False) and 'IN' in markets() and settings.EXOTEL_API_KEY
                and settings.EXOTEL_SUBDOMAIN != 'api.in.exotel.com'):
            raise CommandError('EXOTEL_SUBDOMAIN must be api.in.exotel.com: India call data stays in India.')
        found = foreign_counts()
        served = ','.join(markets())
        if found:
            detail = '; '.join(f'{code}: ' + ', '.join(f'{n} {k}' for k, n in kinds.items())
                               for code, kinds in found.items())
            raise CommandError(f'This deployment serves {served}, but the database holds {detail}. '
                               'Move or remove those rows before deploying here.')
        self.stdout.write(f'Deployment markets {served}: no other market\'s rows.')
