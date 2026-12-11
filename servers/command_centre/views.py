"""The Command Centre's operator API.

  GET  /api/v1/command-centre/admin/overview/?scope=&window=   report.read, scoped
  GET  /api/v1/command-centre/admin/alerts/?city=&kind=&open=1 report.read, city rows scoped
  POST /api/v1/command-centre/admin/alerts/<id>/acknowledge/   safety.respond | trip.write | finance.read, then the kind's own
  GET  /api/v1/command-centre/admin/thresholds/?city=          report.read, scoped
  POST /api/v1/command-centre/admin/thresholds/change/         platform.settings -> 202, a checker decides

All under `admin/` so the structural guard (`tests/test_admin_namespace_is_gated`)
finds them by path.

SCOPE
-----
The overview lists the cities the caller holds (`scoping.scoped_to_request`
over `GeoNode`), narrowed further by `?scope=`; a Super Admin sees every
active city plus any paused city that has data. Money (`collected`,
pending payout sums) is withheld unless the caller holds `finance.read`,
as the shared dashboard already does: the keys are removed, not zeroed.

Alerts anchored to a city are narrowed to the caller's scope; an alert
with no city (an SOS nobody could place) stays visible to every
`report.read` holder, which is the point of it.

ACKNOWLEDGING
-------------
The route admits anyone holding one of the acknowledging capabilities
(`safety.respond`, `trip.write`, `finance.read`); the kind's OWN permission
(`ACK_PERMISSION`) is asked inside, at the alert's city when it has one. So a City Ops Manager (`trip.write`) takes a
rate alert for their city, Finance (`finance.read`) takes a payout-age
alert, Safety (`safety.respond`) takes an SOS alert, and an Analyst who may
only list takes nothing. Every acknowledgement is audited.
"""

import hashlib
import logging

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated

from base.utils import error_response, success_response
from servers.admin_access.access import scope_paths
from servers.admin_access.bridge import AnyOfScopedPermission, ScopedPermission, granted
from servers.admin_access.models import ACTIVE, CITY, PAUSED, GeoNode
from servers.admin_access.scoping import ScopeNotHeld, requested_node, scoped_to_request
from servers.admin_audit.services import record_admin_action
from servers.approvals.service import ApprovalError

from .metrics import METRICS, OVERVIEW_WINDOWS, describe
from .models import (
    ACK_ALSO, ACK_PERMISSION, FINANCE_ALERT_KINDS, FRAUD_ALERT_KINDS, PLATFORM_ALERT_KINDS,
    OperatorAlert,
)
from .overview import build_overview, has_data
from .services import acknowledge
from .thresholds import active_thresholds, propose_threshold_change

from .alert_policy import describe as describe_alert  # noqa: E402

logger = logging.getLogger(__name__)

STATUSES = ('open', 'acknowledged', 'all')


ACK_GATE = AnyOfScopedPermission(*sorted(
    set(ACK_PERMISSION.values()) | {p for extra in ACK_ALSO.values() for p in extra}))


def _serialize(alert):
    return {
        'id': alert.id,
        'kind': alert.kind,
        'severity': alert.severity,
        'title': alert.title,
        'payload': alert.payload,
        'source_type': alert.source_type,
        'source_id': alert.source_id,
        'city': alert.city.code if alert.city_id else None,
        'city_name': alert.city.name if alert.city_id else None,
        'created_at': alert.created_at.isoformat(),
        'acknowledged_at': alert.acknowledged_at.isoformat() if alert.acknowledged_at else None,
        'acknowledged_by': alert.acknowledged_by_id,
        'acknowledged_note': alert.acknowledged_note,
        'ack_permission': ACK_PERMISSION.get(alert.kind),
        # 22 Nov (owner): who owns it, how old it is in words, and what to do next.
        **describe_alert(alert),
    }


def _scope_refused(exc):
    return error_response(
        code='SCOPE_NOT_HELD', message=str(exc), field='scope', issue=str(exc),
        status=status.HTTP_403_FORBIDDEN,
    )


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------

def _cities_for(request):
    """The city nodes this caller may see, narrowed by `?scope=`."""
    cities = scoped_to_request(request, GeoNode.objects.filter(kind=CITY)).order_by('path')
    return list(cities), requested_node(request)


def _cache_key(request, window, include_money, node, include_sos=True, finance_codes=()):
    paths = scope_paths(request.user)
    digest = hashlib.sha256(repr((
        sorted(paths) if paths is not None else '*',
        node.code if node is not None else '',
        window, include_money, include_sos, tuple(finance_codes),
    )).encode()).hexdigest()[:32]
    return f'command_centre:overview:{digest}'


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('report.read')])
def admin_overview(request):
    """Per-city rows with last-week deltas. `?window=today|24h|7d` (default
    `today`), `?scope=<node code>` to narrow. Cached for
    `COMMAND_CENTRE_OVERVIEW_CACHE_SECONDS` per (caller's scope, node,
    window, money visibility)."""
    window = (request.query_params.get('window') or 'today').strip()
    if window not in OVERVIEW_WINDOWS:
        return error_response(
            code='INVALID_WINDOW', message=f'window must be one of: {", ".join(OVERVIEW_WINDOWS)}',
            field='window', issue=f'Got {window!r}', status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        cities, node = _cities_for(request)
    except ScopeNotHeld as exc:
        return _scope_refused(exc)

    include_money, _how = granted(request.user, 'finance.read')
    include_sos = sees_live_sos(request.user)
    # Aggregate money tiles (finance.aggregate): city totals only, in the places
    # that capability is held. Never a per-driver figure.
    from servers.payments.aggregates import cities_with_aggregate, finance_aggregates

    finance_cities = cities_with_aggregate(request.user, cities)
    ttl = int(getattr(settings, 'COMMAND_CENTRE_OVERVIEW_CACHE_SECONDS', 30) or 0)
    key = _cache_key(request, window, include_money, node, include_sos,
                     [c.code for c in finance_cities] + [f'recon:{include_money}'])
    if ttl:
        cached = cache.get(key)
        if cached is not None:
            return success_response({**cached, 'cached': True}, status.HTTP_200_OK)

    payload = build_overview(cities, window, include_money=include_money,
                             include_sos=include_sos, scope_code=node.code if node is not None else None)
    payload['finance'] = {
        'visible': bool(finance_cities),
        'tiles': list(finance_aggregates(finance_cities, window).values()) if finance_cities else [],
        # The reconciliation page needs finance.read; the tile shows the count
        # to every holder but links only for those who can open the page.
        'reconciliation_link': bool(include_money),
    }
    # On an UNRESTRICTED board (Super Admin) a DRAFT city (never launched) with nothing in it is
    # noise, while a PAUSED city (it was live; module 15) is always a row: an operator paused it
    # and the board must say so, empty or not. A draft with trips is a row too. An operator scoped to a city always gets that
    # city's row, paused or not: an empty board that says "no requests in
    # this window" is their truth, and "no cities in your scope" is not.
    if scope_paths(request.user) is None:
        by_code = {c.code: c for c in cities}
        payload['cities'] = [
            row for row in payload['cities']
            if by_code[row['code']].status in (ACTIVE, PAUSED) or has_data(row)
        ]
    payload['cached'] = False
    if ttl:
        cache.set(key, payload, ttl)
    return success_response(payload, status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------

#: Who sees LIVE SOS (owner ruling 2026-10-30): the responders
#: (`safety.respond`: Safety, Super Admin) and City Ops (`trip.write`),
#: each within their scope. Marketing and Analyst hold `report.read` and see
#: the rest of the board; SOS history for analysis belongs in Reports.
LIVE_SOS_CAPABILITIES = ('safety.respond', 'trip.write')
#: Alert kinds that are live SOS: the ones Safety acknowledges.
SOS_ALERT_KINDS = frozenset(k for k, cap in ACK_PERMISSION.items() if cap == 'safety.respond')


def sees_live_sos(user):
    return any(granted(user, cap)[0] for cap in LIVE_SOS_CAPABILITIES)


def _visible_alerts(user):
    """City-anchored alerts within the caller's scope, plus every alert
    that has no city at all; live SOS alerts only for `sees_live_sos`."""
    from django.db.models import Q

    from servers.admin_access.bridge import is_migrated, strict_mode

    everything = OperatorAlert.objects.select_related('city')
    # System checks are Engineering's (22 Nov): never in ops lists, the live map or the
    # dashboard, for anyone. They are on `admin/engineering/` and in Sentry.
    qs = everything.exclude(kind__in=FINANCE_ALERT_KINDS | FRAUD_ALERT_KINDS | PLATFORM_ALERT_KINDS)
    if not sees_live_sos(user):
        qs = qs.exclude(kind__in=SOS_ALERT_KINDS)
    finance = _visible_finance_alerts(user, everything) | _visible_fraud_alerts(user, everything)
    if not strict_mode() and not is_migrated(user):
        return qs | finance  # unmigrated accounts are unscoped everywhere, until strict mode
    paths = scope_paths(user)
    if paths is None:
        return qs | finance
    covered = Q(city__isnull=True)
    for path in paths:
        covered |= Q(city__path__startswith=path)
    return qs.filter(covered) | finance


def _visible_fraud_alerts(user, everything):
    """Fraud alerts (`FRAUD_ALERT_KINDS`): only holders of `fraud.read`, and only for the cities
    in their scope. An alert with no city is for unrestricted callers only."""
    from servers.admin_access.access import scope_paths as _paths

    from servers.payments.scope import paths_for

    from .models import FRAUD_PAYOUT_HOLD_EXPIRED

    qs = everything.filter(kind__in=FRAUD_ALERT_KINDS)
    out = qs.none()
    if granted(user, 'fraud.read')[0]:
        paths = _paths(user)
        if paths is None:
            out = qs
        else:
            covered = Q(pk__in=[])
            for path in paths:
                covered |= Q(city__path__startswith=path)
            out = qs.filter(covered)
    # A payout hold that ran out is also Finance's: finance.read, in the cities where it is held.
    if granted(user, 'finance.read')[0]:
        hold = everything.filter(kind=FRAUD_PAYOUT_HOLD_EXPIRED)
        fpaths = paths_for(user, 'finance.read')
        if fpaths is None:
            out = out | hold
        else:
            covered = Q(pk__in=[])
            for path in fpaths:
                covered |= Q(city__path__startswith=path)
            out = out | hold.filter(covered)
    return out


def _visible_finance_alerts(user, everything):
    """Money alerts (`FINANCE_ALERT_KINDS`): only holders of `finance.read`, and only for
    the cities where THAT capability is held. An alert with no city is for unrestricted
    callers only (the finance rule: what cannot be placed is not shown to a city)."""
    from servers.payments.scope import paths_for

    qs = everything.filter(kind__in=FINANCE_ALERT_KINDS)
    if not granted(user, 'finance.read')[0]:
        return qs.none()
    paths = paths_for(user, 'finance.read')
    if paths is None:
        return qs
    covered = Q(pk__in=[])
    for path in paths:
        covered |= Q(city__path__startswith=path)
    return qs.filter(covered)


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('report.read')])
def admin_list_alerts(request):
    """Query params: status=open|acknowledged|all (default open), open=1
    (same as status=open), city=<node code> (that node and everything under
    it), kind=<alert kind>, limit, offset."""
    wanted = (request.query_params.get('status') or 'open').strip()
    if request.query_params.get('open') in ('1', 'true'):
        wanted = 'open'
    if wanted not in STATUSES:
        return error_response(
            code='INVALID_STATUS', message=f'status must be one of: {", ".join(STATUSES)}',
            field='status', issue=f'Got {wanted!r}', status=status.HTTP_400_BAD_REQUEST,
        )
    from servers.platform_ops.scheduler_watch import check_on_read

    check_on_read()
    qs = _visible_alerts(request.user)
    if wanted == 'open':
        qs = qs.filter(acknowledged_at__isnull=True)
    elif wanted == 'acknowledged':
        qs = qs.filter(acknowledged_at__isnull=False)

    city_code = (request.query_params.get('city') or '').strip()
    if city_code:
        node = GeoNode.objects.filter(code=city_code).first()
        if node is None:
            return error_response(
                code='NOT_FOUND', message='No such city', field='city',
                issue=f'No node {city_code!r}', status=status.HTTP_404_NOT_FOUND,
            )
        qs = qs.filter(city__path__startswith=node.path)

    kind = (request.query_params.get('kind') or '').strip()
    if kind:
        qs = qs.filter(kind=kind)

    try:
        limit = min(int(request.query_params.get('limit', 50)), 200)
        offset = max(int(request.query_params.get('offset', 0)), 0)
    except (TypeError, ValueError):
        limit, offset = 50, 0

    return success_response(
        {
            'count': qs.count(),
            'open_count': _visible_alerts(request.user).filter(acknowledged_at__isnull=True).count(),
            'limit': limit,
            'offset': offset,
            'results': [_serialize(a) for a in qs[offset:offset + limit]],
        },
        status.HTTP_200_OK,
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated, ACK_GATE])
def acknowledge_alert(request, alert_id):
    """Body: {"note": "..."} optional. Idempotent: a second ack is a 200 no-op.

    Taking an alert is for the people who can act on what it points at:
    the kind's own permission (`ACK_PERMISSION`) is required, at the
    alert's city when it has one. A kind that is not listed cannot be
    acknowledged over the API at all. An alert outside the caller's scope
    answers 404, like every out-of-scope object.
    """
    alert = _visible_alerts(request.user).filter(id=alert_id).first()
    if alert is None and granted(request.user, 'platform.settings')[0]:
        # System checks are off the ops lists (22 Nov) but Engineering still takes them.
        alert = OperatorAlert.objects.filter(id=alert_id, kind__in=PLATFORM_ALERT_KINDS).first()
    if alert is None:
        return error_response(
            code='NOT_FOUND', message='Alert not found', field='alert_id',
            issue=f'No alert {alert_id}', status=status.HTTP_404_NOT_FOUND,
        )

    needed = ACK_PERMISSION.get(alert.kind)
    allowed = needed is not None and any(
        granted(request.user, cap, alert.city)[0] for cap in (needed, *ACK_ALSO.get(alert.kind, ())))
    if not allowed:
        return error_response(
            code='FORBIDDEN',
            message='You do not hold the capability that owns this alert.',
            field='alert_id',
            issue=f'{alert.kind} is acknowledged by holders of {needed or "(no capability: not acknowledgeable)"}',
            status=status.HTTP_403_FORBIDDEN,
        )

    note = (request.data.get('note') or '') if hasattr(request, 'data') else ''
    changed = acknowledge(alert, by=request.user, note=note)
    if changed:
        record_admin_action(
            request, action='operator_alert_acknowledged',
            target_type='operator_alert', target_id=alert.id,
            before={'acknowledged': False},
            after={'acknowledged': True, 'kind': alert.kind, 'city': alert.city.code if alert.city_id else None,
                   'source_type': alert.source_type, 'source_id': alert.source_id},
            reason=note,
        )
    return success_response(_serialize(alert), status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('report.read')])
def list_thresholds(request):
    """The active threshold of every (city, metric) in the caller's scope,
    narrowed by `?city=` / `?scope=`, plus the metric catalogue."""
    try:
        cities, _node = _cities_for(request)
    except ScopeNotHeld as exc:
        return _scope_refused(exc)
    city_code = (request.query_params.get('city') or '').strip()
    if city_code:
        cities = [c for c in cities if c.code == city_code or c.path.startswith(f'{city_code}/')
                  or f'/{city_code}/' in c.path]
    rows = active_thresholds(cities).order_by('city__path', 'metric')
    return success_response({
        'metrics': [describe(m) for m in METRICS.values()],
        'results': [t.as_dict() for t in rows],
        'count': rows.count(),
    }, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('platform.settings')])
def change_threshold(request):
    """Propose a threshold. Body: city (node code), metric, warn_value,
    critical_value (numbers or null; at least one), window (rates only),
    reason (required).

    Returns 202 with the `command_centre.threshold_change` request a
    second `platform.settings` holder over that city must approve. Nothing
    is written until then.
    """
    data = request.data or {}
    city = GeoNode.objects.filter(code=str(data.get('city') or ''), kind=CITY).first()
    if city is None:
        return error_response(
            code='NOT_FOUND', message='No such city', field='city',
            issue=f'No city {data.get("city")!r}', status=status.HTTP_404_NOT_FOUND,
        )
    try:
        outcome = propose_threshold_change(
            request.user, city=city, metric=str(data.get('metric') or ''),
            warn_value=data.get('warn_value'), critical_value=data.get('critical_value'),
            window=str(data.get('window') or ''), reason=str(data.get('reason') or ''),
            http_request=request,
        )
    except ApprovalError as exc:
        return exc.response()
    return success_response(
        {'approval_request': outcome.request.as_dict(), 'duplicate': outcome.duplicate},
        status.HTTP_202_ACCEPTED,
    )


# ---------------------------------------------------------------------------
# Workspaces (owner, 2026-11-03): places, needs action, a city's pulse, viewers
# ---------------------------------------------------------------------------

#: Anyone who works in the console reads the workspaces; each part inside asks
#: its own capability (`workspace.needs_action`), so the gate only says "an operator".
WORKSPACE_GATE = AnyOfScopedPermission(
    'report.read', 'trip.read', 'driver.read', 'rider.read', 'support.read', 'safety.read',
    'safety.respond', 'finance.read', 'promo.read', 'zone.read')


def _window(request):
    window = (request.query_params.get('window') or 'today').strip()
    if window not in OVERVIEW_WINDOWS:
        raise ValueError(window)
    return window


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('report.read')])
def admin_places(request):
    """GET admin/places/?scope=&window=  One row per child of the place, from
    the five-minute rollups; quiet places folded; every city's health square.
    Money only for `finance.read`. Cached 20 s per (caller's scope, node, window)."""
    from .workspace import places

    try:
        window = _window(request)
        cities, node = _cities_for(request)
    except ValueError:
        return error_response(code='INVALID_WINDOW', message='window must be today, 24h or 7d',
                              field='window', issue='bad window', status=status.HTTP_400_BAD_REQUEST)
    except ScopeNotHeld as exc:
        return _scope_refused(exc)
    include_money, _how = granted(request.user, 'finance.read')
    key = _cache_key(request, f'places:{window}', include_money, node)
    body = cache.get(key)
    if body is None:
        body = places(request.user, cities, node, window, include_money=include_money)
        cache.set(key, body, getattr(settings, 'COMMAND_CENTRE_PLACES_CACHE_SECONDS', 20))
    return success_response(body, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, WORKSPACE_GATE])
def admin_needs_action(request):
    """GET admin/needs-action/?scope=&limit=  What needs a person, worst first."""
    from .workspace import needs_action

    try:
        limit = max(1, min(int(request.query_params.get('limit') or 50), 200))
        body = needs_action(request, limit=limit)
    except ScopeNotHeld as exc:
        return _scope_refused(exc)
    except ValueError:
        return error_response(code='INVALID_LIMIT', message='limit must be a number',
                              field='limit', issue='bad limit', status=status.HTTP_400_BAD_REQUEST)
    return success_response(body, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('report.read')])
def admin_pulse(request):
    """GET admin/pulse/?scope=<city or wider>  The last hour against the same
    hour on the last four weekdays like today, and today's hourly line."""
    from .workspace import sparkline, usual_range

    try:
        cities, node = _cities_for(request)
    except ScopeNotHeld as exc:
        return _scope_refused(exc)
    if node is not None:
        cities = [c for c in cities if str(c.path).startswith(node.path)]
    ids = [c.id for c in cities]
    from .overview import city_contexts

    ctx = city_contexts(cities[:1]) if cities else {}
    tz = next(iter(ctx.values())).tz if ctx else None
    body = {'scope': node.code if node else None, **usual_range(ids)}
    body['timezone'] = str(tz) if tz else None
    body['hourly'] = sparkline(ids, tz) if tz else []
    return success_response(body, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated, WORKSPACE_GATE])
def admin_viewing(request):
    """POST admin/viewing/ {path}  "I have this record open", renewed every 30 s,
    so the next person sees who is already on it. Returns the others."""
    from .workspace import mark_viewing, viewing_now

    path = str(request.data.get('path') or '')[:200]
    if not path.startswith('/'):
        return error_response(code='INVALID_PATH', message='path must be a console path',
                              field='path', issue='bad path', status=status.HTTP_400_BAD_REQUEST)
    mark_viewing(path, request.user)
    return success_response({'path': path, 'others': viewing_now([path], request.user).get(path, [])},
                            status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('platform.settings')])
def admin_engineering_health(request):
    """GET admin/engineering/  System checks, for Engineering (22 Nov): open platform alerts with
    owner, age and next step; the latest integrity scan; whether the audit chain verifies."""
    from servers.admin_audit.hashchain import inspect_chain
    from servers.admin_audit.models import AdminAuditLog

    rows = (OperatorAlert.objects.filter(kind__in=PLATFORM_ALERT_KINDS, acknowledged_at__isnull=True)
            .select_related('city').order_by('-created_at')[:100])
    chain = inspect_chain(AdminAuditLog.objects.all())
    issues = {}
    for p in chain['problems']:
        issues[p['issue']] = issues.get(p['issue'], 0) + 1
    return success_response({
        'alerts': [_serialize(a) for a in rows],
        'audit_chain': {'rows': chain['checked'], 'problems': len(chain['problems']), 'by_issue': issues,
                        'verifies': not chain['problems']},
    }, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('report.read')])
def admin_today(request):
    """GET admin/today/?scope=&date_from=&date_to=  Per country and per live city, what needs
    action (22 Nov); the counts cover today, or the chosen local days (23 Nov, at most 366)."""
    from datetime import date as _date

    from .today import today

    try:
        cities, _node = _cities_for(request)
    except ScopeNotHeld as exc:
        return _scope_refused(exc)
    raw_from, raw_to = request.query_params.get('date_from'), request.query_params.get('date_to')
    date_range = None
    if raw_from or raw_to:
        try:
            first, last = _date.fromisoformat(raw_from or ''), _date.fromisoformat(raw_to or '')
        except ValueError:
            return error_response(code='INVALID_RANGE', message='Give date_from and date_to as YYYY-MM-DD.',
                                  field='date_from', issue='Not a date', status=status.HTTP_400_BAD_REQUEST)
        if last < first or (last - first).days + 1 > 366:
            return error_response(code='INVALID_RANGE', message='The range is ordered and at most 12 months.',
                                  field='date_to', issue='Out of order or too long', status=status.HTTP_400_BAD_REQUEST)
        date_range = (first, last)
    # Phase 3: only an unrestricted caller on "All countries" sees other deployments' totals.
    remote = scope_paths(request.user) is None and (_node is None or _node.kind == 'global')
    return success_response(today(request.user, cities, date_range=date_range, remote=remote), status.HTTP_200_OK)


@api_view(['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([])
def federation_totals(request):
    """GET federation/totals/?date_from=&date_to=  This deployment's markets' totals, for another
    deployment's "All countries" tiles (Phase 3). Signed with the service key; counts and money
    totals only. Unsigned, stale or with no key configured: 404, so the route does not advertise."""
    from datetime import date as _date

    from .federation import local_totals, verify

    if request.method != 'GET' or not verify(request):
        return error_response(code='NOT_FOUND', message='Not found.', field='', issue='Not found',
                              status=status.HTTP_404_NOT_FOUND)
    raw_from, raw_to = request.query_params.get('date_from'), request.query_params.get('date_to')
    date_range = None
    if raw_from and raw_to:
        try:
            date_range = (_date.fromisoformat(raw_from), _date.fromisoformat(raw_to))
        except ValueError:
            return error_response(code='INVALID_RANGE', message='Give date_from and date_to as YYYY-MM-DD.',
                                  field='date_from', issue='Not a date', status=status.HTTP_400_BAD_REQUEST)
        if date_range[1] < date_range[0] or (date_range[1] - date_range[0]).days + 1 > 366:
            return error_response(code='INVALID_RANGE', message='The range is ordered and at most 12 months.',
                                  field='date_to', issue='Out of order or too long', status=status.HTTP_400_BAD_REQUEST)
    from django.http import JsonResponse
    return JsonResponse({'markets': local_totals(date_range)})
