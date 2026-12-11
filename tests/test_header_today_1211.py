"""11 Dec (AWS QA review): the All-countries header read "2 requests today" while the country cards
read India 3 + United States 2. Each country counts its own local today (IST, America/Boise or
Chicago), the header adds counts only, never money across currencies, and the rollups behind the
header are recounted over every city's today, not only the last two hours."""
from datetime import timedelta

import pytest
from django.utils import timezone

from servers.admin_access.models import GeoNode
from servers.command_centre import rollups
from servers.command_centre.models import CityRollup
from servers.ride.models import Trip
from test_command_centre import _no_cache_no_presence, world  # noqa: F401
from test_sos_support_zones_matrix import geo, operator  # noqa: F401

pytestmark = pytest.mark.django_db

PLACES = '/api/v1/command-centre/admin/places/'
TODAY = '/api/v1/command-centre/admin/today/'


def _live():
    GeoNode.objects.filter(code__in=('IN-TG-HYD', 'US-TX-AUS')).update(status='active')


def _header_and_cards(client):
    places = client.get(PLACES).json()['data']
    today = client.get(TODAY).json()['data']
    return places['totals'], {c['code']: c for c in today['countries']}


def test_the_header_is_the_sum_of_the_country_cards(geo, world):
    _live()
    rollups.refresh_today()
    sa, _ = operator('super_admin', geo)
    totals, cards = _header_and_cards(sa)
    assert totals['requests'] == sum(c['requests'] for c in cards.values())
    assert totals['completed'] == sum(c['completed'] for c in cards.values())


def test_the_header_never_adds_two_currencies(geo, world):
    _live()
    rollups.refresh_today()
    sa, _ = operator('super_admin', geo)
    totals, _cards = _header_and_cards(sa)
    money = totals.get('collected_minor')
    assert money is None or (isinstance(money, dict) and set(money) <= {'INR', 'USD'})
    assert 'revenue_minor' not in totals


def test_stale_buckets_older_than_two_hours_are_recounted(geo, world):
    _live()
    now = timezone.now()
    hyd = geo['IN-TG-HYD']
    # A rule change (or a late row) leaves buckets older than the minute task's window stale.
    old = Trip.objects.filter(zone__geo_node=hyd).first()
    Trip.objects.filter(pk=old.pk).update(requested_at=now - timedelta(hours=5))
    CityRollup.objects.all().delete()
    rollups.refresh_recent(now)
    stale = rollups.totals({hyd.id: (now - timedelta(hours=20), now)})[hyd.id]['requested']
    rollups.refresh_today(now)
    fresh = rollups.totals({hyd.id: (now - timedelta(hours=20), now)})[hyd.id]['requested']
    assert stale < fresh
    assert fresh == Trip.objects.filter(zone__geo_node=hyd, requested_at__gte=now - timedelta(hours=20)).count()


def test_the_quarter_hour_recount_is_scheduled():
    from django.conf import settings
    beat = settings.CELERY_BEAT_SCHEDULE['command-centre-city-rollups-today']
    assert beat['task'] == 'command_centre.refresh_city_rollups_today'
