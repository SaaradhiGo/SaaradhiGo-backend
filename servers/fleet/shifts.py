"""Engagements, shifts and handovers (FLEET-MODEL.md §1.3-1.4, §2, §2.1)."""
import json
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from base.countries import currency_for
from servers.admin_audit.services import record_admin_action

from .models import (ACTIVE, CANCELLED, CHECK_IN, CHECK_OUT, CLOSED, CLOSED_BY_OPS, OPS_CLOSE, PLANNED,
                     CashShortfall, DriverEngagement, HandoverRecord, Shift)
from .photos import save_photos
from .rules import (FLEET_DISABLED, FleetRefusal, active_engagement, document_problems, fleet_enabled,
                    refuse_engagement, vehicle_problems)

logger = logging.getLogger(__name__)


def snapshot(vehicle):
    """The car as it was at accept (§1.5): what fines and statements cite."""
    if vehicle is None:
        return None
    return {'plate': vehicle.vehicle_number, 'make': vehicle.brand or '', 'model': vehicle.model or '',
            'colour': vehicle.color or '', 'fuel_type': vehicle.fuel_type,
            'owner_kind': vehicle.owner_kind, 'fleet_owner_id': vehicle.fleet_owner_id}


def _country_on(owner):
    if not fleet_enabled(owner.country):
        raise FleetRefusal(FLEET_DISABLED, 'Fleet driving is not switched on in this country.')


# --- engagements -------------------------------------------------------------

def engage(actor, *, driver, owner, kind, terms, starts_on, agreement_version='', request=None):
    with transaction.atomic():
        from servers.driver.models import Driver

        from servers.driver.requirements import market_of

        driver = Driver.objects.select_for_update().get(pk=driver.pk)
        _country_on(owner)
        if (market_of(driver)[0] or 'IN') != owner.country:
            raise FleetRefusal('FLEET_OTHER_COUNTRY', 'The driver and the fleet are in different countries.')
        refuse_engagement(driver)
        if active_engagement(driver) is not None:
            raise FleetRefusal('FLEET_ALREADY_ENGAGED', 'This driver already has an active engagement.')
        try:
            with transaction.atomic():
                row = DriverEngagement.objects.create(
                    driver=driver, fleet_owner=owner, type=kind, terms=terms, starts_on=starts_on,
                    currency=currency_for(owner.country) or '', agreement_version=agreement_version,
                    created_by=actor)
        except IntegrityError:
            raise FleetRefusal('FLEET_ALREADY_ENGAGED', 'This driver already has an active engagement.')
        record_admin_action(request, action='fleet_engagement_created', target_type='fleet_engagement',
                            target_id=row.id, after={'driver_id': driver.id, 'fleet_owner_id': owner.id,
                                                     'type': kind, 'version': 1}, reason='engagement')
    return row


def new_terms(actor, engagement, *, terms, request=None):
    """Changing terms is a new version, never an edit (§1.3)."""
    with transaction.atomic():
        old = DriverEngagement.objects.select_for_update().get(pk=engagement.pk)
        if old.status != 'active':
            raise FleetRefusal('FLEET_ENGAGEMENT_NOT_ACTIVE', 'Only an active engagement can get new terms.')
        old.status = 'superseded'
        old.save(update_fields=['status'])
        row = DriverEngagement.objects.create(
            driver=old.driver, fleet_owner=old.fleet_owner, type=old.type, terms=terms, version=old.version + 1,
            previous=old, currency=old.currency, starts_on=timezone.localdate(), created_by=actor,
            agreement_version=old.agreement_version)
        Shift.objects.filter(engagement=old, status__in=(PLANNED, ACTIVE)).update(engagement=row)
        record_admin_action(request, action='fleet_engagement_terms_changed', target_type='fleet_engagement',
                            target_id=row.id, before={'version': old.version}, after={'version': row.version},
                            reason='new terms')
    return row


def end_engagement(actor, engagement, *, reason, request=None):
    with transaction.atomic():
        row = DriverEngagement.objects.select_for_update().get(pk=engagement.pk)
        if Shift.objects.filter(engagement=row, status=ACTIVE).exists():
            raise FleetRefusal('FLEET_SHIFT_OPEN', 'Close the driver\'s open shift first.')
        Shift.objects.filter(engagement=row, status=PLANNED).update(status=CANCELLED)
        row.status, row.ends_on = 'ended', timezone.localdate()
        row.save(update_fields=['status', 'ends_on'])
        record_admin_action(request, action='fleet_engagement_ended', target_type='fleet_engagement',
                            target_id=row.id, after={'status': 'ended'}, reason=reason)
    return row


# --- planning ----------------------------------------------------------------

def plan_shift(actor, *, engagement, vehicle, planned_start, planned_end, request=None):
    if planned_end <= planned_start:
        raise FleetRefusal('INVALID_SHIFT_TIMES', 'The shift must end after it starts.', 400, 'planned_end')
    if engagement.status != 'active':
        raise FleetRefusal('FLEET_ENGAGEMENT_NOT_ACTIVE', 'The engagement is not active.')
    if vehicle.owner_kind != 'fleet' or vehicle.fleet_owner_id != engagement.fleet_owner_id:
        raise FleetRefusal('FLEET_OWNER_MISMATCH', "A partner's car goes only to that partner's drivers.")
    _country_on(engagement.fleet_owner)
    row = Shift.objects.create(driver=engagement.driver, vehicle=vehicle, engagement=engagement,
                               planned_start=planned_start, planned_end=planned_end, created_by=actor)
    record_admin_action(request, action='fleet_shift_planned', target_type='fleet_shift', target_id=row.id,
                        after={'driver_id': row.driver_id, 'vehicle_id': vehicle.id,
                               'planned_end': planned_end.isoformat()}, reason='planned shift')
    return row


# --- handovers -----------------------------------------------------------------

def _int(data, key, *, required, low=0, high=None):
    raw = data.get(key)
    if raw in (None, ''):
        if required:
            raise FleetRefusal('FIELD_REQUIRED', f'{key} is required.', 400, key)
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise FleetRefusal('INVALID_NUMBER', f'{key} must be a whole number.', 400, key)
    if value < low or (high is not None and value > high):
        raise FleetRefusal('OUT_OF_RANGE', f'{key} is out of range.', 400, key)
    return value


def _json_field(data, key, default):
    """A JSON field, or its text in a multipart form (the app sends photos and these together)."""
    raw = data.get(key)
    if isinstance(raw, str):
        try:
            return json.loads(raw) if raw.strip() else default
        except ValueError:
            return raw
    return raw or default


def _damage(data):
    raw = _json_field(data, 'damage', [])
    if not isinstance(raw, list):
        raise FleetRefusal('INVALID_DAMAGE', 'damage is a list of {ref, notes}.', 400, 'damage')
    out = []
    for i, item in enumerate(raw):
        notes = str((item or {}).get('notes') or '').strip()[:1000] if isinstance(item, dict) else ''
        if not notes:
            raise FleetRefusal('INVALID_DAMAGE', 'Each damage item needs notes.', 400, 'damage')
        ref = str(item.get('ref') or f'd{i + 1}')[:16]
        out.append({'ref': ''.join(c for c in ref if c.isalnum()) or f'd{i + 1}', 'notes': notes})
    return out


def cash_collected_minor(shift):
    """Fares of completed cash trips in the shift: what the driver owes the fleet owner at check-in."""
    from django.db.models import Sum

    from base.money import charged_fare

    # The quote, or the promo fare when one applied: final_fare alone is NULL on ordinary trips.
    total = shift.trips.filter(payment_method='cash', status_id__status_code='completed').aggregate(
        t=Sum(charged_fare()))['t']
    return total or 0


def _handover(shift, kind, data, *, actor, request, previous_km=None):
    electric = shift.vehicle.fuel_type == 'electric'
    odometer = _int(data, 'odometer_km', required=True)
    if previous_km is not None and odometer < previous_km:
        raise FleetRefusal('ODOMETER_BACKWARDS', 'The odometer reads less than at check-out.', 400, 'odometer_km')
    fuel = _int(data, 'fuel_percent', required=not electric, high=100)
    battery = _int(data, 'battery_percent', required=electric, high=100)
    damage = _damage(data)
    checklist = _json_field(data, 'checklist', {})
    if not isinstance(checklist, dict):
        raise FleetRefusal('INVALID_CHECKLIST', 'checklist is {question: answer}.', 400, 'checklist')
    record = HandoverRecord.objects.create(
        shift=shift, kind=kind, odometer_km=odometer, fuel_percent=fuel, battery_percent=battery,
        range_km=_int(data, 'range_km', required=False), checklist=checklist, damage=damage,
        currency=currency_for(shift.vehicle.fleet_owner.country) or '',
        cash_expected_minor=cash_collected_minor(shift) if kind in (CHECK_IN, OPS_CLOSE) else None,
        cash_handed_minor=_int(data, 'cash_handed_minor', required=False) if kind != CHECK_OUT else None,
        recorded_by=actor)
    save_photos(request, record, damage)
    return record


def _after_vehicle_change(driver_id, *, offline=False):
    def run():
        try:
            from servers.redis_client import invalidate_driver_vehicle_type, remove_driver

            invalidate_driver_vehicle_type(driver_id)
            if offline:
                remove_driver(driver_id)
        except Exception:  # noqa: BLE001 - the database is the truth; the cache refills
            logger.warning('fleet: could not refresh the vehicle cache for driver %s', driver_id)
    transaction.on_commit(run)


def check_out(driver, data, *, shift_id=None, request=None):
    """The driver takes the car (§2): locks the car, refuses expiring papers, a switched-off country,
    a car that is out, an open shift or another owner's car; then sets `Driver.active_vehicle`."""
    from servers.driver.models import Driver, Vehicle

    with transaction.atomic():
        driver = Driver.objects.select_for_update().get(pk=driver.pk)
        shifts = Shift.objects.select_for_update().filter(driver=driver, status=PLANNED)
        shift = (shifts.filter(pk=shift_id) if shift_id else shifts.order_by('planned_start')).first()
        if shift is None:
            raise FleetRefusal('FLEET_NO_PLANNED_SHIFT', 'You have no planned shift to start.', 404)
        if Shift.objects.filter(driver=driver, status=ACTIVE).exists():
            raise FleetRefusal('FLEET_SHIFT_OPEN', 'End your open shift before starting another.')
        engagement = active_engagement(driver)
        if engagement is None or engagement.pk != shift.engagement_id:
            raise FleetRefusal('FLEET_ENGAGEMENT_NOT_ACTIVE', 'Your fleet engagement is not active.')
        vehicle = Vehicle.objects.select_for_update(of=('self',)).select_related('fleet_owner').get(pk=shift.vehicle_id)
        if vehicle.fleet_owner_id != engagement.fleet_owner_id:
            raise FleetRefusal('FLEET_OWNER_MISMATCH', "This car belongs to another fleet.")
        _country_on(engagement.fleet_owner)
        if Shift.objects.filter(vehicle=vehicle, status=ACTIVE).exists():
            raise FleetRefusal('FLEET_VEHICLE_OUT', 'This car is out with another driver.')
        papers = document_problems(vehicle, shift.planned_end)
        if papers:
            raise FleetRefusal('FLEET_DOCUMENT_EXPIRES', 'The car\'s papers lapse before your shift ends: '
                               + '; '.join(papers) + '.')
        problems = vehicle_problems(vehicle, shift.planned_end)
        if problems:
            raise FleetRefusal('FLEET_VEHICLE_NOT_READY', problems[0] + '.')
        shift.status, shift.checked_out_at = ACTIVE, timezone.now()
        try:
            with transaction.atomic():
                shift.save(update_fields=['status', 'checked_out_at'])
        except IntegrityError:
            raise FleetRefusal('FLEET_VEHICLE_OUT', 'This car is out with another driver.')
        shift.vehicle = vehicle
        _handover(shift, CHECK_OUT, data, actor=driver.user_id, request=request)
        driver.active_vehicle = vehicle
        driver.save(update_fields=['active_vehicle'])
        _after_vehicle_change(driver.id)
    return shift


def _release(shift, driver, *, status, actor=None, reason=''):
    from servers.driver.models import Driver

    shift.status, shift.checked_in_at = status, timezone.now()
    shift.closed_by, shift.close_reason = actor, reason
    shift.save(update_fields=['status', 'checked_in_at', 'closed_by', 'close_reason'])
    Driver.objects.filter(pk=driver.pk, active_vehicle_id=shift.vehicle_id).update(active_vehicle=None)
    _after_vehicle_change(driver.pk, offline=True)


def _on_trip(driver):
    from servers.ride.models import driver_active_trip_ids

    return bool(driver_active_trip_ids(driver))


def check_in(driver, data, *, request=None):
    """The driver returns the car: refused during a trip; clears `active_vehicle` and takes them offline."""
    from servers.driver.models import Driver

    with transaction.atomic():
        driver = Driver.objects.select_for_update().get(pk=driver.pk)
        shift = (Shift.objects.select_for_update(of=('self',)).select_related('vehicle__fleet_owner')
                 .filter(driver=driver, status=ACTIVE).first())
        if shift is None:
            raise FleetRefusal('FLEET_NO_OPEN_SHIFT', 'You have no open shift.', 404)
        if _on_trip(driver):
            raise FleetRefusal('FLEET_TRIP_IN_PROGRESS', 'Finish your trip before returning the car.')
        out = shift.handovers.filter(kind=CHECK_OUT).first()
        _handover(shift, CHECK_IN, data, actor=driver.user_id, request=request,
                  previous_km=out.odometer_km if out else None)
        _release(shift, driver, status=CLOSED)
    return shift


def ops_close(actor, shift, data, *, request=None):
    """Staff close an unclosed shift (§2.1): odometer and fuel or battery required, reason required,
    photos optional; recorded as closed_by_ops and audited."""
    reason = str(data.get('reason') or '').strip()
    if len(reason) < 5:
        raise FleetRefusal('REASON_REQUIRED', 'Say why the shift is closed (at least 5 characters).', 400, 'reason')
    from servers.driver.models import Driver

    with transaction.atomic():
        Driver.objects.select_for_update().filter(pk=shift.driver_id).first()   # same lock order as check_in
        shift = (Shift.objects.select_for_update(of=('self',)).select_related('vehicle__fleet_owner', 'driver')
                 .get(pk=shift.pk))
        if shift.status != ACTIVE:
            raise FleetRefusal('FLEET_SHIFT_NOT_ACTIVE', 'Only an active shift can be closed.')
        if _on_trip(shift.driver):
            raise FleetRefusal('FLEET_TRIP_IN_PROGRESS', 'The driver is on a trip; close it after the trip.')
        out = shift.handovers.filter(kind=CHECK_OUT).first()
        record = _handover(shift, OPS_CLOSE, data, actor=actor, request=request,
                           previous_km=out.odometer_km if out else None)
        _release(shift, shift.driver, status=CLOSED_BY_OPS, actor=actor, reason=reason)
        record_admin_action(request, action='fleet_shift_closed_by_ops', target_type='fleet_shift',
                            target_id=shift.id, before={'status': ACTIVE},
                            after={'status': CLOSED_BY_OPS, 'odometer_km': record.odometer_km,
                                   'fuel_percent': record.fuel_percent, 'battery_percent': record.battery_percent},
                            reason=reason)
    return shift


def end_for_suspension(shift, reason='vehicle_suspended'):
    """The expiry job suspended the car: end its shift now, or after the current trip (§2)."""
    with transaction.atomic():
        shift = Shift.objects.select_for_update(of=('self',)).select_related('driver').get(pk=shift.pk)
        if shift.status != ACTIVE:
            return 'not_active'
        if _on_trip(shift.driver):
            if shift.end_requested_reason != reason:
                shift.end_requested_reason = reason
                shift.save(update_fields=['end_requested_reason'])
            return 'after_trip'
        _release(shift, shift.driver, status=CLOSED_BY_OPS, reason=reason)
        record_admin_action(None, action='fleet_shift_ended_by_system', target_type='fleet_shift',
                            target_id=shift.id, after={'status': CLOSED_BY_OPS}, reason=reason)
    return 'ended'


def cash_state(record):
    """The cash line of a check-in or ops close: expected, what the driver says they handed over,
    and what the receiver confirmed. Until confirmed it is not received and all of it is pending."""
    expected = record.cash_expected_minor or 0
    received = record.cash_confirmed_minor
    if not expected and received is None:
        state = 'none'
    elif received is None:
        state = 'not_received'
    else:
        state = 'received' if received >= expected else 'short'
    return {'expected_minor': expected, 'declared_minor': record.cash_handed_minor, 'received_minor': received,
            'state': state, 'pending_shortfall_minor': max(expected - (received or 0), 0),
            'received_by': (record.cash_received_by.full_name or '').strip() if record.cash_received_by_id else None,
            'received_at': record.cash_received_at.isoformat() if record.cash_received_at else None,
            'currency': record.currency}


def _open_request(shortfall):
    from servers.approvals.models import REQUESTED, ApprovalRequest

    return bool(shortfall.approval_request_id) and ApprovalRequest.objects.filter(
        pk=shortfall.approval_request_id, status=REQUESTED).exists()


def confirm_cash(actor, shift, received_minor, *, request=None):
    """The receiver (staff or the fleet's partner user, never the driver) confirms the cash received,
    once. A difference becomes or updates the pending shortfall, which a checker decides (§2.1)."""
    from .tasks import CASH_SHORTFALL_PENDING, _alert

    if actor.pk == shift.driver.user_id_id:
        raise FleetRefusal('CASH_SELF_CONFIRM', 'The driver cannot confirm their own cash.', 403)
    with transaction.atomic():
        record = (HandoverRecord.objects.select_for_update(of=('self',)).select_related('shift__vehicle__fleet_owner')
                  .filter(shift=shift, kind__in=(CHECK_IN, OPS_CLOSE)).first())
        if record is None:
            raise FleetRefusal('FLEET_NOT_CHECKED_IN', 'The shift has not been checked in.')
        if record.cash_received_at is not None:
            raise FleetRefusal('CASH_ALREADY_CONFIRMED', 'The cash for this shift is already confirmed.')
        shortfall = CashShortfall.objects.select_for_update().filter(shift=shift).first()
        if shortfall is not None and (shortfall.status != 'pending' or _open_request(shortfall)):
            raise FleetRefusal('CASH_SHORTFALL_IN_REVIEW', 'The shortfall is already with a checker.')
        record.cash_confirmed_minor = received_minor
        record.cash_received_by, record.cash_received_at = actor, timezone.now()
        record.save(update_fields=['cash_confirmed_minor', 'cash_received_by', 'cash_received_at'])
        short = max((record.cash_expected_minor or 0) - received_minor, 0)
        owner = record.shift.vehicle.fleet_owner
        if shortfall is not None:
            shortfall.amount_minor = short
            shortfall.status = 'pending' if short else 'cleared'
            shortfall.approval_request_id = None   # any earlier request was rejected or expired
            shortfall.save(update_fields=['amount_minor', 'status', 'approval_request_id'])
        elif short:
            shortfall = CashShortfall.objects.create(shift=shift, driver_id=shift.driver_id, fleet_owner=owner,
                                                     currency=record.currency, amount_minor=short)
            _alert(CASH_SHORTFALL_PENDING, title=f'Cash short for shift {shift.id}', source_type='fleet_cash_shortfall',
                   source_id=shortfall.id, owner=owner,
                   payload={'shortfall_id': shortfall.id, 'shift_id': shift.id, 'amount_minor': short,
                            'currency': record.currency})
        record_admin_action(request, action='fleet_cash_confirmed', target_type='fleet_shift', target_id=shift.id,
                            before={'cash_expected_minor': record.cash_expected_minor,
                                    'cash_declared_minor': record.cash_handed_minor},
                            after={'cash_received_minor': received_minor, 'shortfall_minor': short,
                                   'currency': record.currency}, reason='cash received at check-in')
    return record
