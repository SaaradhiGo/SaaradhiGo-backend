"""Console search: find a trip, a driver, a rider or a vehicle from one box.

  GET /api/v1/search/admin/trips/?q=     trip.read
  GET /api/v1/search/admin/drivers/?q=   driver.read
  GET /api/v1/search/admin/riders/?q=    rider.read
  GET /api/v1/search/admin/vehicles/?q=  driver.read

FOUR ROUTES, NOT ONE
--------------------
`ScopedPermission` carries ONE capability, and the structural guard
(`tests/test_admin_namespace_is_gated.py`) requires every admin route to
carry exactly that. A single `/search/` answering four result types would
have to be gated on one of them and leak the other three to whoever holds
it. So each type is its own route behind its own capability, and the
console calls the four in parallel and hides a group that answers 403.

SCOPED THE SAME WAY AS THE LISTS
--------------------------------
Each queryset goes through `scoped_to_request`, the same helper the list
endpoints use, with the same `SCOPE_PATHS` anchors: a trip by its pickup
zone, a driver by their home city, a vehicle through its driver. A row the
operator could not open from the list does not appear here either -- there
is no "found but not permitted" state, because that is the enumeration
leak this module exists not to add. Riders follow the one rider rule
(`servers/rider/scope.py`: trip cities in the window, home city, else phone
country), the same one the rider page uses, so every rider found opens.

A KYC-only operator (`driver.kyc` without `driver.write` or `trip.read`)
sees drivers still in KYC and nothing else, by the same predicate the
driver list uses (`driver.admin_views.kyc_only` / `IN_KYC`, imported, not
copied).

WHAT LEAVES THE SERVER
----------------------
Ids, status, city code, a name and a MASKED phone. The phone is masked for
every caller regardless of `pii.view`: search is for finding the record,
and the record's own page is where a reveal happens and is logged. Email
addresses and documents are never in a search result. Names follow the
project rule (`masking.mask_for`): first name plus initial unless the
operator holds `pii.view`.

SEARCHING BY PHONE NEEDS `search.phone`
---------------------------------------
A phone lookup confirms whose number it is, so it runs only where the caller
holds `search.phone` (`payments.scope.paths_for`), inside their read scope. Without
it the rest of the term still searches and the answer says
`phone_search_status: "not_permitted"`. A PARTIAL number also needs `pii.view`
(else `"full_number_required"`): prefixes plus the masked last four would spell
whole numbers out one step at a time.

AUDITED, WITHOUT THE TERM
-------------------------
Every search, refused ones included (bad term, scope not held), writes one
`records_searched` audit row (route, kind, length, results, outcome, scope) and a keyed HMAC of the normalised term (`term_digest`), so
"who looked up this number" is answerable without storing the number. App
logs carry the length and kind only. Rate-limited per operator per route.
Results are paged (`limit`, `offset`, capped at `MAX_OFFSET`).
"""

import logging

from django.db.models import Max, Q
from django.utils.crypto import salted_hmac
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated

from base.db_indexes import phone_tail
from base.utils import error_response, success_response
from servers.admin_access.bridge import ScopedPermission, granted
from servers.admin_access.masking import mask_for, mask_phone
from servers.admin_access.scoping import ScopeNotHeld, market_node, scoped_to_request
from servers.admin_audit.services import record_admin_action
from servers.driver.admin_views import IN_KYC, for_kyc_view, kyc_only
from servers.driver.models import Driver, Vehicle
from servers.driver.plates import normalised_plate_expression
from servers.payments.scope import paths_for
from servers.ride.models import Trip
from servers.rider.models import Rider
from servers.rider.scope import riders_visible_to

from .terms import TermError, parse_term
from .throttles import AdminSearchThrottle

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 10
MAX_LIMIT = 25
#: Paging stops here: search finds a record, it is not a way to walk a table.
MAX_OFFSET = 100
AUDIT_ACTION = 'records_searched'
PHONE_PERMISSION = 'search.phone'
ALLOWED, NOT_PERMITTED, FULL_NUMBER_REQUIRED = 'allowed', 'not_permitted', 'full_number_required'


# ---------------------------------------------------------------------------
# Plumbing shared by the four routes
# ---------------------------------------------------------------------------

def _limit(request):
    raw = request.query_params.get('limit')
    try:
        value = int(raw) if raw is not None else DEFAULT_LIMIT
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


def _offset(request):
    try:
        value = int(request.query_params.get('offset') or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(value, MAX_OFFSET))


def _page(request, queryset, row):
    """`(rows, next_offset)` for one page; `next_offset` is None on the last."""
    limit, offset = _limit(request), _offset(request)
    found = list(queryset[offset:offset + limit + 1])
    more = len(found) > limit and offset + limit <= MAX_OFFSET
    return [row(item) for item in found[:limit]], (offset + limit if more else None)


def term_digest(term):
    """Keyed HMAC of the normalised term: one value for every spelling of a number."""
    if term.phone_tail:
        basis = f'phone:{term.phone_tail}'
    elif term.digits:
        basis = f'digits:{term.digits}'
    else:
        basis = f'{term.kind}:{" ".join(term.raw.split()).upper()}'
    return salted_hmac('servers.search.audit', basis).hexdigest()[:32]


def _held(request, permission):
    """`(allowed, paths)`: where this caller holds `permission`.

    `paths` None means wherever they may read; a list narrows matches to the
    places it is held, further narrowed by `?scope=`.
    """
    user = request.user
    if not granted(user, permission)[0]:
        return False, []
    paths = paths_for(user, permission)
    node = market_node(request)
    if node is not None:
        if paths is None or any(node.path.startswith(p) for p in paths):
            paths = [node.path]
        else:
            paths = [p for p in paths if p.startswith(node.path)]
    return paths is None or bool(paths), paths


def _phones(request, term, within):
    """`(Q or None, status)` for the phone part of `term`.

    A whole number needs `search.phone`; a partial one also needs `pii.view`, because
    stepping prefixes against masked last-four digits would otherwise spell numbers out.
    `within(paths)` turns held paths into a row filter.
    """
    if not term.searches_phones:
        return None, ALLOWED
    phone_shaped = term.kind == 'phone' or bool(term.phone_tail)
    full_ok, full_paths = _held(request, PHONE_PERMISSION)
    if not full_ok:
        # A short digit string is a trip id too; only say "no" to something phone-shaped.
        return None, (NOT_PERMITTED if phone_shaped else ALLOWED)
    q, status_ = None, ALLOWED
    exact = Q()
    if term.phone_e164:
        exact |= Q(user_id__phone_number=term.phone_e164)
    if term.phone_tail:
        exact |= Q(phone_tail=term.phone_tail)
    if exact:
        q = exact & within(full_paths)
    if term.phone_prefix:
        pii_ok, pii_paths = _held(request, 'pii.view')
        if pii_ok:
            partial = Q(phone_tail__startswith=term.phone_prefix) & within(full_paths) & within(pii_paths)
            q = partial if q is None else q | partial
        elif term.kind == 'phone':
            status_ = FULL_NUMBER_REQUIRED
    return q, status_


def _within(paths, field):
    """Rows anchored under `paths` (None: no narrowing)."""
    if paths is None:
        return Q()
    covered = Q(pk__in=[])
    for path in paths:
        covered |= Q(**{f'{field}__startswith': path})
    return covered


def _audit(request, what, after):
    record_admin_action(
        request, action=AUDIT_ACTION, target_type='search', target_id=what,
        after={'route': what, 'offset': _offset(request),
               'scope': request.query_params.get('scope') or '', **after},
    )


def _term_or_response(request, what):
    try:
        return parse_term(request.query_params.get('q')), None
    except TermError as exc:
        _audit(request, what, {'kind': 'invalid', 'outcome': exc.code,
                               'term_len': len((request.query_params.get('q') or '').strip())})
        return None, error_response(
            code=exc.code, message=str(exc), field='q', issue=str(exc),
            status=status.HTTP_400_BAD_REQUEST,
        )


def _scope_refused(request, what, term, exc):
    _audit(request, what, {'kind': term.kind, 'term_len': term.length,
                           'term_digest': term_digest(term), 'outcome': 'SCOPE_NOT_HELD'})
    return error_response(
        code='SCOPE_NOT_HELD', message=str(exc), field='scope',
        issue='Requested scope is outside your assignments',
        status=status.HTTP_403_FORBIDDEN,
    )


def _answer(request, term, what, rows, next_offset=None, phone_status=None):
    """The envelope every route returns. Logs and audits length, kind and a digest, never the term."""
    logger.info(
        'admin_search: %s term_len=%d kind=%s results=%d user=%s',
        what, term.length, term.kind, len(rows), getattr(request.user, 'id', None),
    )
    phone_status = phone_status or ALLOWED
    _audit(request, what, {
        'kind': term.kind, 'term_len': term.length, 'term_digest': term_digest(term),
        'results': len(rows), 'outcome': 'ok', 'phone_search_status': phone_status,
    })
    body = {
        'kind': term.kind,
        'results': mask_for(request.user, rows),
        'next_offset': next_offset,
        'phone_search_status': phone_status,
    }
    return success_response(body, status.HTTP_200_OK)


def _person(user):
    """The fields of a person a search row may carry. No email, ever."""
    if user is None:
        return None
    return {
        'id': user.id,
        'full_name': user.full_name or '',
        # Masked for EVERY caller; `mask_for` is not consulted for this.
        'phone': mask_phone(user.phone_number),
    }


def _city_code(node):
    return node.code if node is not None else None


# ---------------------------------------------------------------------------
# Trips: by id
# ---------------------------------------------------------------------------

@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('trip.read')])
@throttle_classes([AdminSearchThrottle])
def admin_search_trips(request):
    term, refused = _term_or_response(request, 'trips')
    if refused:
        return refused
    try:
        trips = scoped_to_request(request, Trip.objects.select_related(
            'status_id', 'zone__geo_node', 'user_id', 'driver_id__user_id',
        ))
        phone_q, phone_status = _phones(request, term, lambda p: _within(p, 'zone__geo_node__path'))
    except ScopeNotHeld as exc:
        return _scope_refused(request, 'trips', term, exc)
    rows, next_offset = [], None
    if term.trip_id is not None and _offset(request) == 0:
        trip = trips.filter(pk=term.trip_id).first()
        if trip is not None:
            rows.append(_trip_row(trip))
    q = None
    if term.trip_ref_prefix:
        q = Q(public_ref__startswith=term.trip_ref_prefix)
    elif phone_q is not None:
        # A rider's phone finds their latest trips (owner task: "find a trip by
        # rider phone"), where the caller holds search.phone; phones stay masked.
        q = phone_q
    if q is not None:
        seen = {r['id'] for r in rows}
        found = (trips.annotate(phone_tail=phone_tail('user_id__phone_number'))
                 .filter(q).exclude(pk__in=seen).order_by('-requested_at', '-id'))
        more, next_offset = _page(request, found, _trip_row)
        rows.extend(more)
    return _answer(request, term, 'trips', rows, next_offset, phone_status)


def _trip_row(trip):
    zone = trip.zone
    return {
        'type': 'trip',
        'id': trip.id,
        'ref': trip.public_ref or f'T-{trip.id}',
        'status': trip.status_id.status_code if trip.status_id else 'pending',
        'city_code': _city_code(zone.geo_node if zone else None),
        'requested_at': trip.requested_at.isoformat() if trip.requested_at else None,
        'rider': _person(trip.user_id),
        'driver': _person(trip.driver_id.user_id) if trip.driver_id else None,
    }


# ---------------------------------------------------------------------------
# Drivers: by phone or name
# ---------------------------------------------------------------------------

@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.read')])
@throttle_classes([AdminSearchThrottle])
def admin_search_drivers(request):
    term, refused = _term_or_response(request, 'drivers')
    if refused:
        return refused
    try:
        phone_q, phone_status = _phones(request, term, lambda p: _within(p, 'home_city__path'))
    except ScopeNotHeld as exc:
        return _scope_refused(request, 'drivers', term, exc)
    rows, next_offset = [], None
    q = Q()
    if phone_q is not None:
        q |= phone_q
    if term.name:
        q |= Q(user_id__full_name__icontains=term.name)
    if term.ref_kind == 'driver':
        q |= Q(pk=term.ref_id)
    if q:
        try:
            drivers = for_kyc_view(request.user, scoped_to_request(
                request, Driver.objects.select_related('user_id', 'home_city'),
            ))
        except ScopeNotHeld as exc:
            return _scope_refused(request, 'drivers', term, exc)
        drivers = (
            drivers.annotate(phone_tail=phone_tail('user_id__phone_number'))
            .filter(q).order_by('-id')
        )
        rows, next_offset = _page(request, drivers, _driver_row)
    return _answer(request, term, 'drivers', rows, next_offset, phone_status)


def _driver_row(driver):
    return {
        'type': 'driver',
        'id': driver.id,
        'ref': driver.public_ref or f'D-{driver.id}',
        'status': driver.status,
        'approved': driver.approved,
        'doc_status': driver.doc_status,
        'city_code': _city_code(driver.home_city),
        'user': _person(driver.user_id),
    }


# ---------------------------------------------------------------------------
# Riders: by phone or name. Global by design; see the module docstring.
# ---------------------------------------------------------------------------

@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('rider.read')])
@throttle_classes([AdminSearchThrottle])
def admin_search_riders(request):
    term, refused = _term_or_response(request, 'riders')
    if refused:
        return refused
    try:
        node = market_node(request)
        phone_q, phone_status = _phones(request, term, lambda p: _riders_within(request, p))
    except ScopeNotHeld as exc:
        return _scope_refused(request, 'riders', term, exc)
    rows, next_offset = [], None
    q = Q()
    if phone_q is not None:
        q |= phone_q
    if term.name:
        q |= Q(user_id__full_name__icontains=term.name)
    if term.ref_kind == 'rider':
        # R- is the rider's account id (the console's /riders/<id> key).
        q |= Q(user_id_id=term.ref_id)
    if q:
        riders = (
            riders_visible_to(request.user, node)
            .annotate(phone_tail=phone_tail('user_id__phone_number'))
            .filter(q)
            # Only riders the caller can open: the same rule as the rider
            # page (`rider.scope`), so no result ever leads to a 404.
            .annotate(last_trip_id=Max('user_id__trips__id'))
            .order_by('-id')
        )
        rows, next_offset = _page(request, riders, _rider_row)
    return _answer(request, term, 'riders', rows, next_offset, phone_status)


def _riders_within(request, paths):
    """Riders anchored under `paths` by the rider rule (None: no narrowing)."""
    if paths is None:
        return Q()
    return Q(pk__in=riders_visible_to(request.user, None, Rider.objects.all(), paths=paths).values('pk'))


def _rider_row(rider):
    return {
        'type': 'rider',
        'id': rider.id,
        'status': 'flagged' if rider.flagged_for_review else 'active',
        'city_code': None,
        'last_trip_id': rider.last_trip_id,
        'user': _person(rider.user_id),
    }


# ---------------------------------------------------------------------------
# Vehicles: by plate. Scoped through the driver.
# ---------------------------------------------------------------------------

@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.read')])
@throttle_classes([AdminSearchThrottle])
def admin_search_vehicles(request):
    term, refused = _term_or_response(request, 'vehicles')
    if refused:
        return refused
    rows, next_offset = [], None
    if term.plate:
        try:
            vehicles = scoped_to_request(request, Vehicle.objects.select_related(
                'driver_id__user_id', 'driver_id__home_city',
            ))
        except ScopeNotHeld as exc:
            return _scope_refused(request, 'vehicles', term, exc)
        if kyc_only(request.user):
            # The same queue the driver list shows a KYC Verifier.
            vehicles = vehicles.filter(driver_id__in=Driver.objects.filter(IN_KYC))
        vehicles = (
            vehicles.annotate(plate_norm=normalised_plate_expression())
            .filter(Q(plate_norm=term.plate) | Q(plate_norm__startswith=term.plate))
            .order_by('-id')
        )
        rows, next_offset = _page(request, vehicles, _vehicle_row)
    return _answer(request, term, 'vehicles', rows, next_offset)


def _vehicle_row(vehicle):
    driver = vehicle.driver_id
    return {
        'type': 'vehicle',
        'id': vehicle.id,
        'plate': vehicle.vehicle_number,
        'status': vehicle.status,
        'make': ' '.join(part for part in (vehicle.brand, vehicle.model) if part),
        'city_code': _city_code(driver.home_city) if driver else None,
        'driver_id': driver.id if driver else None,
        'driver': _person(driver.user_id) if driver else None,
    }
