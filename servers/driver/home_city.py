"""A self-registered driver's home city, learnt from what they tell us (round 14, 24 Dec).

WHY
---
`Driver.home_city` decides which operations team sees a driver (admin scoping only). A driver who
signs up in the app never chose one, so only Global staff saw their application: a Hyderabad KYC
verifier never did, and the state's rules (`records.market_of`) could not apply. Found on QA with an
application stuck at 4 of 18.

RULES
-----
* We learn the city when the driver saves their current address (the city name, matched without
  case to a city node of their country, or to a service zone's name or city linked to one), else
  from where the driver is (`zones_containing_point`, the first zone linked to a city node).
* A home city that is already set is never changed: it was chosen by the driver or an operator.
  The write is a conditional update (`home_city IS NULL`), so a race cannot overwrite either.
* Archived places never match. Draft and paused cities do: they are real places with their own
  team, and a driver signs up before their city launches.
* Every assignment writes one audit row (`driver_home_city_assigned`), in the same transaction: an
  assignment that cannot be recorded is not kept.
"""

import json
import logging

from django.db import transaction

logger = logging.getLogger(__name__)

ASSIGNED_ACTION = 'driver_home_city_assigned'


class AssignmentNotAudited(RuntimeError):
    """The audit row could not be written, so the assignment was rolled back."""


def _cities(country):
    from servers.admin_access.models import ARCHIVED, CITY, GeoNode

    return GeoNode.objects.filter(kind=CITY, code__startswith=f'{country}-').exclude(status=ARCHIVED)


def _one(nodes, country, state_code):
    """The single candidate, preferring the address's state when several match."""
    nodes = list({n.pk: n for n in nodes}.values())
    if state_code and len(nodes) > 1:
        nodes = [n for n in nodes if n.code.upper().startswith(f'{country}-{state_code}-')] or nodes
    return nodes[0] if len(nodes) == 1 else None


def city_for_address(country, city_name, state_code=''):
    """The city node an address's city names, or None when nothing (or more than one) matches."""
    from servers.admin_access.models import CITY
    from servers.pricing.models import ServiceZone

    name = ' '.join(str(city_name or '').split())
    country = str(country or '').upper()
    state_code = str(state_code or '').upper()
    if not name or not country:
        return None
    cities = _cities(country)
    found = _one(cities.filter(name__iexact=name), country, state_code)
    if found is not None:
        return found
    zones = (ServiceZone.objects.filter(country=country, geo_node__kind=CITY, geo_node__in=cities)
             .filter(is_active=True).select_related('geo_node'))
    by_name = [z.geo_node for z in zones.filter(name__iexact=name)] or \
              [z.geo_node for z in zones.filter(city__iexact=name)]
    return _one(by_name, country, state_code)


def city_for_point(lat, lng):
    """The city node of the most specific zone around (lat, lng) linked to a city, or None."""
    from servers.admin_access.models import ARCHIVED, CITY
    from servers.pricing.services import zones_containing_point

    if lat is None or lng is None:
        return None
    for zone in zones_containing_point(lat, lng):
        node = zone.geo_node if zone.geo_node_id else None
        if node is not None and node.kind == CITY and node.status != ARCHIVED:
            return node
    return None


def assign(driver, node, source, detail=''):
    """Set `driver.home_city = node` if, and only if, it is still unset. True when it was set."""
    from servers.admin_audit.services import record_admin_action
    from servers.driver.models import Driver

    if node is None or driver is None or driver.home_city_id:
        return False
    with transaction.atomic():
        if not Driver.objects.filter(pk=driver.pk, home_city__isnull=True).update(home_city=node):
            return False
        row = record_admin_action(
            None, action=ASSIGNED_ACTION, target_type='driver', target_id=driver.pk,
            before={'home_city_id': None},
            after={'home_city_id': node.pk, 'home_city_code': node.code, 'source': source},
            reason=(f'Home city learnt from the driver\'s {source}{f" ({detail})" if detail else ""}. '
                    f'Admins scoped at {node.code} and above now see this driver.'),
        )
        if row is None:
            raise AssignmentNotAudited(f'audit row for driver {driver.pk} could not be written')
    driver.home_city = node
    return True


def _safely(fn, driver, *args):
    """Learning the city must never cost the driver the save that taught it."""
    try:
        return fn(driver, *args)
    except Exception:  # noqa: BLE001
        logger.exception('home city not assigned for driver %s', getattr(driver, 'pk', None))
        return False


def _from_address(driver, address):
    node = city_for_address(address.get('country'), address.get('city'), address.get('state_code'))
    return assign(driver, node, 'address', f'city "{str(address.get("city") or "")[:64]}"')


def _from_point(driver, lat, lng):
    return assign(driver, city_for_point(lat, lng), 'location')


def learn_from_address(driver, address):
    """After the driver saves an address dict (`city`, `state_code`, `country`)."""
    if driver is None or driver.home_city_id or not address:
        return False
    return _safely(_from_address, driver, address)


def learn_from_point(driver, lat, lng):
    """When the app reports where the driver is."""
    if driver is None or driver.home_city_id:
        return False
    return _safely(_from_point, driver, lat, lng)


def last_known_city(driver):
    """Where the driver was last seen: the live position (if fresh), else their newest trip's zone."""
    from servers.admin_access.models import ARCHIVED, CITY

    try:
        from servers.driver.utils import redis_client
        from servers.live_ops.config import LIVEPOS_PREFIX

        raw = redis_client.get(f'{LIVEPOS_PREFIX}{driver.pk}') if redis_client is not None else None
        if raw:
            lat, lng = json.loads(raw)[:2]
            node = city_for_point(lat, lng)
            if node is not None:
                return node
    except Exception:  # noqa: BLE001
        logger.debug('no live position for driver %s', driver.pk)
    from servers.ride.models import Trip

    trip = (Trip.objects.filter(driver_id=driver, zone__geo_node__kind=CITY)
            .exclude(zone__geo_node__status=ARCHIVED).select_related('zone__geo_node')
            .order_by('-id').first())
    return trip.zone.geo_node if trip is not None else None


def backfill(apply=False):
    """Every driver with no home city: the current address's city, else the last known location.

    Returns `{'unassigned', 'by_address', 'by_location', 'unmatched', 'applied'}`; with
    `apply=False` nothing is written. Idempotent: a second run finds nobody to assign.
    """
    from servers.driver.models import Driver, DriverAddress

    counts = {'unassigned': 0, 'by_address': 0, 'by_location': 0, 'unmatched': 0, 'applied': apply}
    for driver in Driver.objects.filter(home_city__isnull=True).select_related('user_id').order_by('pk'):
        counts['unassigned'] += 1
        address = DriverAddress.objects.filter(driver=driver, kind='current').first()
        node, source = None, ''
        if address is not None:
            node, source = city_for_address(address.country, address.city, address.state_code), 'address'
        if node is None:
            node, source = last_known_city(driver), 'location'
        if node is None:
            counts['unmatched'] += 1
            continue
        if apply and not assign(driver, node, f'{source} (backfill)'):
            continue
        counts[f'by_{source}'] += 1
    return counts
