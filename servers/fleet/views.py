"""Fleet API: the driver's check-out and check-in, and the admin API behind the console's Fleet
section. GETs need fleet.read, writes fleet.manage, and every row passes `may` for its owner, so a
partner's fleet_manager (L6) sees only its own fleet and never a rider's personal data."""
from datetime import date

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated

from base.countries import currency_for
from base.utils import error_response, success_response
from servers.admin_audit.services import record_admin_action
from servers.auth_user.avatars import avatar_path
from servers.approvals.models import REQUESTED
from servers.approvals.service import ApprovalError
from servers.driver.models import Driver, Vehicle, VehicleType
from servers.driver.permissions import IsDriver
from servers.ride.admin_trips import charged_minor

from . import shifts as svc
from .access import FleetPermission, may
from .models import (ENGAGEMENT_TYPES, OWNER_KINDS, CashShortfall, DriverEngagement, FleetOwner, HandoverPhoto,
                     Shift)
from .rules import FleetRefusal, active_engagement

MANAGE = FleetPermission('fleet.manage', read='fleet.read')
READ = FleetPermission('fleet.read')
CASH = FleetPermission('fleet.cash_confirm')
UPLOADS = [MultiPartParser, FormParser, JSONParser]


def _refuse(exc):
    if isinstance(exc, ApprovalError):
        return exc.response()
    return error_response(code=exc.code, message=exc.message, field=exc.field or 'fleet', issue=exc.message,
                          status=exc.status)


def _bad(code, message, field):
    return _refuse(FleetRefusal(code, message, 400, field))


def _not_yours():
    return error_response(code='NOT_FOUND', message='Not found.', field='id', issue='not found',
                          status=status.HTTP_404_NOT_FOUND)


def _outcome(outcome):
    row = outcome.request
    body = {'approval_request': row.as_dict(), 'duplicate': outcome.duplicate,
            'state': 'pending_approval' if row.status == REQUESTED else row.status}
    return success_response(body, status.HTTP_202_ACCEPTED if row.status == REQUESTED else status.HTTP_200_OK)


def _owner_out(o):
    return {'id': o.id, 'kind': o.kind, 'legal_name': o.legal_name, 'trading_name': o.trading_name,
            'country': o.country, 'status': o.status, 'home_node': o.home_node.code if o.home_node_id else None,
            'overdue_alert_minutes': o.overdue_alert_minutes, 'cash_window_hours': o.cash_window_hours}


def _vehicle_out(v):
    return {'id': v.id, 'plate': v.vehicle_number, 'vehicle_type': v.vehicle_type_id.type, 'make': v.brand,
            'model': v.model, 'colour': v.color, 'fuel_type': v.fuel_type, 'battery_kwh': v.battery_kwh and
            str(v.battery_kwh), 'rated_range_km': v.rated_range_km, 'approval_status': v.approval_status,
            'status': v.status, 'fleet_owner_id': v.fleet_owner_id,
            'expiries': {c: getattr(v, c).isoformat() if getattr(v, c) else None for c in
                         ('insurance_expiry', 'permit_expiry', 'fitness_expiry', 'puc_expiry', 'registration_expiry')}}


def _engagement_out(e):
    return {'id': e.id, 'driver_id': e.driver_id, 'fleet_owner_id': e.fleet_owner_id,
            'fleet_owner_name': str(e.fleet_owner), 'type': e.type,
            'version': e.version, 'terms': e.terms, 'currency': e.currency, 'status': e.status,
            'starts_on': e.starts_on.isoformat(), 'ends_on': e.ends_on.isoformat() if e.ends_on else None}


def _shift_out(s, *, staff=False):
    v, owner = s.vehicle, s.vehicle.fleet_owner
    extra = {'vehicle': {'plate': v.vehicle_number, 'make': v.brand, 'model': v.model, 'colour': v.color,
                         'fuel_type': v.fuel_type, 'vehicle_type': v.vehicle_type_id.type if v.vehicle_type_id else None},
             'fleet_owner': {'id': owner.id, 'name': str(owner)} if owner else None,
             'currency': (currency_for(owner.country) or '') if owner else '',
             'cash_collected_minor': svc.cash_collected_minor(s) if s.checked_out_at else 0}
    if staff:
        user = s.driver.user_id
        extra['driver'] = {'id': s.driver_id, 'name': user.full_name if user else '', 'ref': s.driver.public_ref}
    return {**extra, **_shift_core(s)}


def _shift_core(s):
    return {'id': s.id, 'driver_id': s.driver_id, 'vehicle_id': s.vehicle_id, 'plate': s.vehicle.vehicle_number,
            'engagement_id': s.engagement_id, 'status': s.status, 'planned_start': s.planned_start.isoformat(),
            'planned_end': s.planned_end.isoformat(),
            'checked_out_at': s.checked_out_at.isoformat() if s.checked_out_at else None,
            'checked_in_at': s.checked_in_at.isoformat() if s.checked_in_at else None,
            'close_reason': s.close_reason,
            'handovers': [{'id': h.id, 'kind': h.kind, 'odometer_km': h.odometer_km, 'fuel_percent': h.fuel_percent,
                           'battery_percent': h.battery_percent, 'range_km': h.range_km, 'damage': h.damage,
                           'cash_expected_minor': h.cash_expected_minor, 'cash_handed_minor': h.cash_handed_minor,
                           'currency': h.currency, 'cash': svc.cash_state(h) if h.kind != 'check_out' else None,
                           'photos': [{'id': p.id, 'kind': p.kind, 'damage_ref': p.damage_ref}
                                      for p in h.photos.all()]}
                          for h in s.handovers.all()]}


def _readable(user, qs, owner_field):
    """Narrow to the fleets this user may read BEFORE slicing, so a small partner's rows are not
    cut off by other fleets' newer ones; `may` still checks every row afterwards."""
    ids = [o.pk for o in FleetOwner.objects.select_related('home_node') if may(user, 'fleet.read', o)]
    return qs.filter(**{f'{owner_field}__in': ids})


def _when(data, key):
    value = parse_datetime(str(data.get(key) or ''))
    if value is None:
        raise FleetRefusal('INVALID_DATETIME', f'{key} must be an ISO date and time.', 400, key)
    return value if timezone.is_aware(value) else timezone.make_aware(value)


# --- driver ------------------------------------------------------------------

@api_view(['GET'])
@permission_classes([IsDriver])
def my_shift(request):
    driver = request.user.driver
    engagement = active_engagement(driver)
    rows = (Shift.objects.select_related('vehicle__vehicle_type_id', 'vehicle__fleet_owner')
            .prefetch_related('handovers__photos').filter(driver=driver, status__in=('planned', 'active')).order_by('planned_start'))
    return success_response({'engagement': _engagement_out(engagement) if engagement else None,
                             'shifts': [_shift_out(s) for s in rows]}, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsDriver])
@parser_classes(UPLOADS)
def check_out(request):
    try:
        shift = svc.check_out(request.user.driver, request.data, shift_id=request.data.get('shift_id') or None,
                              request=request)
    except FleetRefusal as exc:
        return _refuse(exc)
    return success_response(_shift_out(shift), status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsDriver])
@parser_classes(UPLOADS)
def check_in(request):
    try:
        shift = svc.check_in(request.user.driver, request.data, request=request)
    except FleetRefusal as exc:
        return _refuse(exc)
    return success_response(_shift_out(shift), status.HTTP_200_OK)


# --- admin: owners and cars --------------------------------------------------------

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, MANAGE])
def owners(request):
    if request.method == 'GET':
        rows = [o for o in FleetOwner.objects.select_related('home_node').order_by('id')
                if may(request.user, 'fleet.read', o)]
        return success_response([_owner_out(o) for o in rows], status.HTTP_200_OK)
    from servers.admin_access.models import GeoNode

    d = request.data
    kind, country = str(d.get('kind') or ''), str(d.get('country') or '').upper()
    if kind not in dict(OWNER_KINDS):
        return _bad('INVALID_KIND', 'kind is saaradhigo or partner.', 'kind')
    if country not in ('IN', 'US'):
        return _bad('INVALID_COUNTRY', 'country is IN or US.', 'country')
    if not str(d.get('legal_name') or '').strip():
        return _bad('FIELD_REQUIRED', 'legal_name is required.', 'legal_name')
    node = GeoNode.objects.filter(code=d.get('home_node')).first() if d.get('home_node') else None
    owner = FleetOwner(kind=kind, country=country, legal_name=str(d['legal_name']).strip()[:200],
                       trading_name=str(d.get('trading_name') or '')[:200], home_node=node,
                       contact_email=str(d.get('contact_email') or '')[:254], tax_ids=d.get('tax_ids') or {},
                       status=d.get('status') if d.get('status') in ('onboarding', 'active') else 'onboarding')
    for field in ('overdue_alert_minutes', 'cash_window_hours'):
        if d.get(field) not in (None, ''):
            setattr(owner, field, max(1, int(d[field])))
    if not may(request.user, 'fleet.manage', owner):
        return _not_yours()
    if kind == 'saaradhigo' and FleetOwner.objects.filter(kind='saaradhigo', country=country).exists():
        return _refuse(FleetRefusal('FLEET_OWNER_EXISTS', 'SaaradhiGo already has a fleet row in this country.'))
    with transaction.atomic():
        owner.save()
        record_admin_action(request, action='fleet_owner_created', target_type='fleet_owner', target_id=owner.id,
                            after=_owner_out(owner), reason='fleet owner')
    return success_response(_owner_out(owner), status.HTTP_201_CREATED)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, MANAGE])
def vehicles(request):
    if request.method == 'GET':
        rows = [v for v in Vehicle.objects.select_related('vehicle_type_id', 'fleet_owner')
                .filter(owner_kind='fleet').order_by('id') if may(request.user, 'fleet.read', v.fleet_owner)]
        return success_response([_vehicle_out(v) for v in rows], status.HTTP_200_OK)
    d = request.data
    owner = FleetOwner.objects.filter(pk=d.get('fleet_owner_id')).first()
    if owner is None or not may(request.user, 'fleet.manage', owner):
        return _not_yours()
    vt = VehicleType.objects.filter(type=str(d.get('vehicle_type') or '')).first()
    if vt is None:
        return _bad('INVALID_VEHICLE_TYPE', 'That is not a vehicle class.', 'vehicle_type')
    fuel = str(d.get('fuel_type') or '')
    if fuel not in ('petrol', 'diesel', 'cng', 'electric'):
        return _bad('FUEL_TYPE_REQUIRED', 'fuel_type is petrol, diesel, cng or electric.', 'fuel_type')
    plate = str(d.get('plate') or '').strip()[:20]
    if not plate:
        return _bad('FIELD_REQUIRED', 'plate is required.', 'plate')
    vehicle = Vehicle(owner_kind='fleet', fleet_owner=owner, vehicle_type_id=vt, vehicle_number=plate,
                      brand=str(d.get('make') or '')[:100], model=str(d.get('model') or '')[:100],
                      color=str(d.get('colour') or '')[:50], year=d.get('year') or None,
                      capacity=int(d.get('capacity') or 4), fuel_type=fuel, approval_status='pending',
                      battery_kwh=d.get('battery_kwh') or None, rated_range_km=d.get('rated_range_km') or None)
    for column in ('insurance_expiry', 'permit_expiry', 'fitness_expiry', 'puc_expiry', 'registration_expiry'):
        if d.get(column):
            try:
                setattr(vehicle, column, date.fromisoformat(str(d[column])))
            except ValueError:
                return _bad('INVALID_DATE', f'{column} must be YYYY-MM-DD.', column)
    from django.db import IntegrityError

    try:
        with transaction.atomic():
            vehicle.save()
            record_admin_action(request, action='fleet_vehicle_created', target_type='fleet_vehicle',
                                target_id=vehicle.id, after={'plate': plate, 'fleet_owner_id': owner.id,
                                                             'fuel_type': fuel}, reason='fleet car')
    except IntegrityError:
        return _refuse(FleetRefusal('PLATE_TAKEN', 'That number plate is on another active vehicle.'))
    return success_response(_vehicle_out(vehicle), status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated, MANAGE])
def vehicle_approval(request, vehicle_id):
    """Fleet cars are approved per vehicle (§1.2): pending, approved, rejected or suspended."""
    vehicle = Vehicle.objects.select_related('fleet_owner', 'vehicle_type_id').filter(
        pk=vehicle_id, owner_kind='fleet').first()
    if vehicle is None or not may(request.user, 'fleet.manage', vehicle.fleet_owner):
        return _not_yours()
    wanted, reason = str(request.data.get('approval_status') or ''), str(request.data.get('reason') or '').strip()
    if wanted not in ('pending', 'approved', 'rejected', 'suspended'):
        return _bad('INVALID_STATUS', 'approval_status is pending, approved, rejected or suspended.', 'approval_status')
    if len(reason) < 5:
        return _bad('REASON_REQUIRED', 'Say why (at least 5 characters).', 'reason')
    with transaction.atomic():
        before = vehicle.approval_status
        vehicle.approval_status = wanted
        vehicle.save(update_fields=['approval_status'])
        record_admin_action(request, action='fleet_vehicle_approval', target_type='fleet_vehicle',
                            target_id=vehicle.id, before={'approval_status': before},
                            after={'approval_status': wanted}, reason=reason)
    return success_response(_vehicle_out(vehicle), status.HTTP_200_OK)


# --- admin: engagements and shifts ------------------------------------------------------

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, MANAGE])
def engagements(request):
    if request.method == 'GET':
        rows = [e for e in _readable(request.user, DriverEngagement.objects.select_related('fleet_owner'),
                                       'fleet_owner_id').order_by('-id')[:500]
                if may(request.user, 'fleet.read', e.fleet_owner)]
        return success_response([_engagement_out(e) for e in rows], status.HTTP_200_OK)
    d = request.data
    owner = FleetOwner.objects.filter(pk=d.get('fleet_owner_id')).first()
    if owner is None or not may(request.user, 'fleet.manage', owner):
        return _not_yours()
    driver = Driver.objects.filter(pk=d.get('driver_id')).first()
    if driver is None:
        return _bad('DRIVER_NOT_FOUND', 'No such driver.', 'driver_id')
    kind = str(d.get('type') or '')
    if kind not in dict(ENGAGEMENT_TYPES):
        return _bad('INVALID_TYPE', 'type is employee, contractor or renter.', 'type')
    if not isinstance(d.get('terms'), dict) or not d.get('terms'):
        return _bad('TERMS_REQUIRED', 'terms is required.', 'terms')
    try:
        starts = date.fromisoformat(str(d.get('starts_on') or timezone.localdate().isoformat()))
        row = svc.engage(request.user, driver=driver, owner=owner, kind=kind, terms=d['terms'], starts_on=starts,
                         agreement_version=str(d.get('agreement_version') or '')[:32], request=request)
    except ValueError:
        return _bad('INVALID_DATE', 'starts_on must be YYYY-MM-DD.', 'starts_on')
    except FleetRefusal as exc:
        return _refuse(exc)
    return success_response(_engagement_out(row), status.HTTP_201_CREATED)


def _engagement_for(request, engagement_id):
    row = DriverEngagement.objects.select_related('fleet_owner').filter(pk=engagement_id).first()
    return row if row is not None and may(request.user, 'fleet.manage', row.fleet_owner) else None


@api_view(['POST'])
@permission_classes([IsAuthenticated, MANAGE])
def engagement_terms(request, engagement_id):
    row = _engagement_for(request, engagement_id)
    if row is None:
        return _not_yours()
    if not isinstance(request.data.get('terms'), dict) or not request.data.get('terms'):
        return _bad('TERMS_REQUIRED', 'terms is required.', 'terms')
    try:
        new = svc.new_terms(request.user, row, terms=request.data['terms'], request=request)
    except FleetRefusal as exc:
        return _refuse(exc)
    return success_response(_engagement_out(new), status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated, MANAGE])
def engagement_end(request, engagement_id):
    row = _engagement_for(request, engagement_id)
    if row is None:
        return _not_yours()
    reason = str(request.data.get('reason') or '').strip()
    if len(reason) < 5:
        return _bad('REASON_REQUIRED', 'Say why (at least 5 characters).', 'reason')
    try:
        row = svc.end_engagement(request.user, row, reason=reason, request=request)
    except FleetRefusal as exc:
        return _refuse(exc)
    return success_response(_engagement_out(row), status.HTTP_200_OK)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, MANAGE])
def shifts(request):
    if request.method == 'GET':
        qs = (Shift.objects.select_related('vehicle__fleet_owner', 'vehicle__vehicle_type_id', 'driver__user_id')
              .prefetch_related('handovers__photos').order_by('-planned_start'))
        if request.query_params.get('status'):
            qs = qs.filter(status=request.query_params['status'])
        rows = [s for s in _readable(request.user, qs, 'vehicle__fleet_owner_id')[:200] if may(request.user, 'fleet.read', s.vehicle.fleet_owner)]
        return success_response([_shift_out(s, staff=True) for s in rows], status.HTTP_200_OK)
    d = request.data
    engagement = _engagement_for(request, d.get('engagement_id'))
    vehicle = Vehicle.objects.filter(pk=d.get('vehicle_id')).first()
    if engagement is None or vehicle is None:
        return _not_yours()
    try:
        row = svc.plan_shift(request.user, engagement=engagement, vehicle=vehicle,
                             planned_start=_when(d, 'planned_start'), planned_end=_when(d, 'planned_end'),
                             request=request)
    except FleetRefusal as exc:
        return _refuse(exc)
    return success_response(_shift_out(row), status.HTTP_201_CREATED)


def _shift_for(request, shift_id):
    row = Shift.objects.select_related('vehicle__fleet_owner').filter(pk=shift_id).first()
    return row if row is not None and may(request.user, 'fleet.manage', row.vehicle.fleet_owner) else None


@api_view(['POST'])
@permission_classes([IsAuthenticated, MANAGE])
@parser_classes(UPLOADS)
def shift_close(request, shift_id):
    """Ops close an unclosed shift (§2.1): odometer, fuel or battery %, and a reason."""
    row = _shift_for(request, shift_id)
    if row is None:
        return _not_yours()
    try:
        row = svc.ops_close(request.user, row, request.data, request=request)
    except FleetRefusal as exc:
        return _refuse(exc)
    return success_response(_shift_out(row), status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, READ])
def shift_detail(request, shift_id):
    """One shift with its trips by reference and amount: no pickup, drop or rider (L6)."""
    row = Shift.objects.select_related('vehicle__fleet_owner').filter(pk=shift_id).first()
    if row is None or not may(request.user, 'fleet.read', row.vehicle.fleet_owner):
        return _not_yours()
    return success_response(_shift_detail_body(shift_id), status.HTTP_200_OK)


def _shift_detail_body(shift_id):
    row = (Shift.objects.select_related('vehicle__fleet_owner', 'vehicle__vehicle_type_id', 'driver__user_id')
           .prefetch_related('handovers__photos', 'handovers__cash_received_by').get(pk=shift_id))
    body = _shift_out(row, staff=True)
    body['trips'] = [{'ref': t.public_ref, 'status': t.status_id.status_code if t.status_id_id else None,
                      'payment_method': t.payment_method, 'fare_minor': charged_minor(t),
                      'completed_at': t.completed_at.isoformat() if t.completed_at else None}
                     for t in row.trips.select_related('status_id').order_by('id')]
    return body


@api_view(['GET'])
@permission_classes([IsAuthenticated, READ])
def drivers(request):
    """Drivers engaged by fleets the caller may read: name, photo, document status (L6)."""
    rows = (DriverEngagement.objects.select_related('fleet_owner', 'driver__user_id')
            .exclude(status='superseded').order_by('-id'))
    rows = _readable(request.user, rows, 'fleet_owner_id')[:500]
    out, seen = [], set()
    for e in rows:
        key = (e.driver_id, e.fleet_owner_id)
        if key in seen or not may(request.user, 'fleet.read', e.fleet_owner):
            continue
        seen.add(key)
        d, user = e.driver, e.driver.user_id
        out.append({'id': d.id, 'ref': d.public_ref, 'name': (user.full_name or '').strip(),
                    # An ended engagement keeps the row (history) but not the photo.
                    'photo_url': avatar_path(user) if e.status == 'active' else None, 'fleet_owner_id': e.fleet_owner_id,
                    'engagement_id': e.id, 'engagement_type': e.type, 'engagement_status': e.status,
                    'documents': {'status': d.doc_status,
                                  'licence_expiry': d.license_expiry.isoformat() if d.license_expiry else None}})
    return success_response(out, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated, CASH])
def shift_cash(request, shift_id):
    """The receiver confirms the cash received at check-in (staff, or the fleet's partner user)."""
    row = Shift.objects.select_related('vehicle__fleet_owner', 'driver').filter(pk=shift_id).first()
    if row is None or not may(request.user, 'fleet.cash_confirm', row.vehicle.fleet_owner):
        return _not_yours()
    raw = request.data.get('received_minor', request.data.get('amount_minor'))
    try:
        if isinstance(raw, (bool, float)) or not str(raw).strip().isdigit():
            raise ValueError
        amount = int(str(raw).strip())
    except (TypeError, ValueError):
        return _bad('INVALID_AMOUNT', 'received_minor is a whole number, 0 or more.', 'received_minor')
    try:
        svc.confirm_cash(request.user, row, amount, request=request)
    except FleetRefusal as exc:
        return _refuse(exc)
    return success_response(_shift_detail_body(shift_id), status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, MANAGE])
def shortfalls(request):
    rows = [s for s in _readable(request.user, CashShortfall.objects.select_related('fleet_owner'),
                                    'fleet_owner_id').order_by('-id')[:200]
            if may(request.user, 'fleet.read', s.fleet_owner)]
    return success_response([{'id': s.id, 'shift_id': s.shift_id, 'driver_id': s.driver_id,
                              'fleet_owner_id': s.fleet_owner_id, 'amount_minor': s.amount_minor,
                              'currency': s.currency, 'status': s.status,
                              'approval_request_id': s.approval_request_id} for s in rows], status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated, MANAGE])
def shortfall_decide(request, shortfall_id):
    """Propose confirm or waive; a different person with fleet.manage approves it in Approvals."""
    from .workflows import propose_shortfall_decision

    row = CashShortfall.objects.select_related('fleet_owner').filter(pk=shortfall_id).first()
    if row is None or not may(request.user, 'fleet.manage', row.fleet_owner):
        return _not_yours()
    try:
        outcome = propose_shortfall_decision(request.user, row, decision=str(request.data.get('decision') or ''),
                                             reason=str(request.data.get('reason') or ''), http_request=request)
    except ApprovalError as exc:
        return _refuse(exc)
    return _outcome(outcome)


@api_view(['POST'])
@permission_classes([IsAuthenticated, MANAGE])
def fleet_toggle(request, country):
    """Propose switching fleet cars on or off in a country (§6.1); a second person approves."""
    from .workflows import propose_toggle

    raw = request.data.get('enabled')
    if not isinstance(raw, bool):
        return _bad('INVALID_ENABLED', 'enabled is true or false.', 'enabled')
    try:
        outcome = propose_toggle(request.user, country=country, enabled=raw,
                                 reason=str(request.data.get('reason') or ''), http_request=request)
    except ApprovalError as exc:
        return _refuse(exc)
    return _outcome(outcome)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def photo_file(request, photo_id):
    """One handover photo's bytes, for whoever may read that fleet (staff at its place, or its partner
    users); anyone else gets 404. 24 Dec (owner): streamed by the API like driver documents, never a
    storage link. The view is audited first; if the row cannot be written the photo is not opened."""
    from servers.driver.document_access import file_response

    from .photos import may_view

    photo = get_object_or_404(HandoverPhoto.objects.select_related('handover__shift__vehicle__fleet_owner'),
                              pk=photo_id)
    if not may_view(request.user, photo):
        return _not_yours()
    if record_admin_action(request, action='fleet_photo_viewed', target_type='fleet_photo', target_id=photo.id,
                           after={'shift_id': photo.handover.shift_id, 'kind': photo.kind},
                           reason='opened') is None:
        return error_response(code='AUDIT_UNAVAILABLE', message='The photo cannot be opened right now.',
                              field='photo', issue='audit write failed', status=status.HTTP_503_SERVICE_UNAVAILABLE)
    response = file_response(photo.file)
    if response is None:
        return error_response(code='DOCUMENT_UNAVAILABLE', message='The photo cannot be opened right now.',
                              field='photo', issue='file unreadable', status=status.HTTP_503_SERVICE_UNAVAILABLE)
    return response
