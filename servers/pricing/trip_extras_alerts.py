"""Two Command Centre alerts about tolls drivers pay (trip charges step 4, 30 Nov).

1. Toll claims waiting (`finance.toll_claim_waiting`, Finance): a claim filed or sent for approval more
   than 24 hours ago. A driver has paid a toll out of their own pocket and is waiting to be paid back,
   so it should not sit. One alert per city, cleared when no claim there is over 24 h.

2. Toll drift (`pricing.toll_drift`, City Ops): over the last 7 days, drivers in a city claimed tolls
   that were not in the fare worth 10% or more of the tolls riders were charged there (and at least 3
   claims), or claimed any while the fares charged no toll at all. Claims are the tolls the catalogue
   missed, so this is the sign that a plaza is missing or a price is out of date. One per city,
   cleared when it falls below.

Both run hourly from `evaluate_trip_extras_alerts` (Celery beat `pricing.trip_extras_alerts`). A city
that is not live raises nothing (`raise_alert`). Reads claims and fares; writes alerts only.
"""

import logging
from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Min, Sum
from django.utils import timezone

logger = logging.getLogger(__name__)

WAITING_AFTER = timedelta(hours=24)
DRIFT_WINDOW = timedelta(days=7)
DRIFT_RATIO = Decimal('0.10')
DRIFT_MIN_CLAIMS = 3

WAITING_SOURCE = 'toll_claims_waiting'
DRIFT_SOURCE = 'toll_drift'


def _cities(node_ids):
    """`{geo_node_id: city GeoNode}` for the zones' nodes (a node above a city has no city)."""
    from servers.admin_access.models import GeoNode
    from servers.pricing.commission import city_node_of

    out = {}
    for node in GeoNode.objects.filter(id__in=[n for n in node_ids if n]):
        city = city_node_of(node)
        if city is not None:
            out[node.id] = city
    return out


def _money(minor, currency):
    from . import fee_plans

    return fee_plans._money(int(minor), currency)


def _raise(kind, *, title, city, source_type, payload):
    """Raise one alert per city; while it is open, keep its title and numbers current."""
    from servers.command_centre.models import WARNING
    from servers.command_centre.services import raise_alert

    alert = raise_alert(kind, title=title, severity=WARNING, city=city, source_type=source_type,
                        source_id=city.code, payload=payload)
    current = (alert.payload or {}) if alert is not None else {}
    if alert is not None and (alert.title != title[:200] or any(current.get(k) != v for k, v in payload.items())):
        alert.title = title[:200]
        alert.payload = {**(alert.payload or {}), **payload}
        alert.save(update_fields=['title', 'payload'])
    return alert


def _clear_others(source_type, keep, note):
    from servers.command_centre.models import OperatorAlert
    from servers.command_centre.services import clear_alerts

    cleared = 0
    for source_id in (OperatorAlert.objects.filter(source_type=source_type, acknowledged_at__isnull=True)
                      .exclude(source_id__in=list(keep)).values_list('source_id', flat=True).distinct()):
        cleared += clear_alerts(source_type, source_id, note=note)
    return cleared


def _real_claims():
    from servers.driver.models import TollClaim
    from servers.reports.compute import _real

    return TollClaim.objects.filter(_real('trip__'))


def waiting_claims(now):
    """Raise or clear the 'toll claims waiting' alert of each city. Returns {city code: count}."""
    from servers.command_centre.alert_policy import human_age
    from servers.command_centre.models import FINANCE_TOLL_CLAIM_WAITING
    from servers.driver.models import TollClaim

    rows = list(_real_claims().filter(status__in=(TollClaim.SUBMITTED, TollClaim.SENT),
                                      created_at__lt=now - WAITING_AFTER)
                .values('trip__zone__geo_node_id').order_by()
                .annotate(n=Count('id'), oldest=Min('created_at')))
    cities = _cities([r['trip__zone__geo_node_id'] for r in rows])
    per_city = {}
    for r in rows:
        city = cities.get(r['trip__zone__geo_node_id'])
        if city is None:
            continue
        slot = per_city.setdefault(city.code, {'city': city, 'n': 0, 'oldest': r['oldest']})
        slot['n'] += r['n']
        slot['oldest'] = min(slot['oldest'], r['oldest'])
    for slot in per_city.values():
        n = slot['n']
        title = (f'{n} toll claim{"" if n == 1 else "s"} waiting over 24 h '
                 f'(oldest {human_age((now - slot["oldest"]).total_seconds())})')
        _raise(FINANCE_TOLL_CLAIM_WAITING, title=title, city=slot['city'], source_type=WAITING_SOURCE,
               payload={'waiting': n, 'oldest_at': slot['oldest'].isoformat()})
    _clear_others(WAITING_SOURCE, per_city, 'No toll claim is waiting over 24 h.')
    return {code: slot['n'] for code, slot in per_city.items()}


def _tolls_charged(city, since, now):
    """`{currency: minor}` of the tolls riders were charged in the city's fares over the window."""
    from servers.reports.compute import _trip_anchor, extras_bucket
    from servers.ride.models import FarePricing, Trip

    trips = dict(Trip.objects.filter(_trip_anchor(city), status_id__status_code='completed',
                                     completed_at__gte=since, completed_at__lt=now, trip_extras_minor__gt=0)
                 .values_list('id', 'currency'))
    out = defaultdict(int)
    for trip_id, lines in FarePricing.objects.filter(trip_id__in=list(trips)).values_list('trip_id', 'trip_extras'):
        for x in lines or []:
            if (x.get('who_pays') or 'rider') == 'rider' and extras_bucket(x.get('kind')) == 'tolls_minor':
                out[trips[trip_id]] += int(x.get('amount_minor') or 0)
    return out


def toll_drift(now):
    """Raise or clear the toll-drift alert of each city. Returns {city code: percent or None}."""
    from servers.command_centre.models import TOLL_DRIFT
    from servers.driver.models import TollClaim

    since = now - DRIFT_WINDOW
    rows = list(_real_claims().filter(status__in=(TollClaim.SUBMITTED, TollClaim.SENT, TollClaim.PAID),
                                      created_at__gte=since, created_at__lt=now)
                .values('trip__zone__geo_node_id', 'currency').order_by()
                .annotate(n=Count('id'), total=Sum('amount_minor')))
    cities = _cities([r['trip__zone__geo_node_id'] for r in rows])
    claims = defaultdict(lambda: defaultdict(lambda: [0, 0]))     # city code -> currency -> [n, minor]
    by_code = {}
    for r in rows:
        city = cities.get(r['trip__zone__geo_node_id'])
        if city is None:
            continue
        by_code[city.code] = city
        slot = claims[city.code][r['currency']]
        slot[0] += r['n']
        slot[1] += int(r['total'] or 0)

    raised = {}
    for code, per_currency in claims.items():
        city = by_code[code]
        charged = _tolls_charged(city, since, now)
        for currency, (n, claimed) in sorted(per_currency.items()):
            tolls = charged.get(currency, 0)
            if tolls:
                if n < DRIFT_MIN_CLAIMS or Decimal(claimed) < Decimal(tolls) * DRIFT_RATIO:
                    continue
                percent = int((Decimal(claimed) * 100 / Decimal(tolls)).quantize(Decimal('1'), ROUND_HALF_UP))
                share = f'{percent}% of tolls charged'
            elif claimed:
                percent, share = None, 'no tolls charged in fares'
            else:
                continue
            title = (f'Drivers claimed {_money(claimed, currency)} in tolls not in fares in {city.name} over '
                     f'7 days ({share}): the catalogue may be missing a plaza or out of date')
            _raise(TOLL_DRIFT, title=title, city=city, source_type=DRIFT_SOURCE,
                   payload={'claims': n, 'claimed_minor': claimed, 'tolls_charged_minor': tolls,
                            'currency': currency, 'percent': percent})
            raised[code] = percent
            break
    _clear_others(DRIFT_SOURCE, raised, 'Toll claims are back under 10% of the tolls charged.')
    return raised


def evaluate_trip_extras_alerts(now=None):
    """Both checks, each on its own so one failing does not stop the other."""
    now = now or timezone.now()
    out = {}
    for name, check in (('waiting', waiting_claims), ('drift', toll_drift)):
        try:
            out[name] = check(now)
        except Exception:  # noqa: BLE001 - an alert sweep, never a control
            logger.exception('trip extras alerts: %s failed', name)
            out[name] = None
    return out
