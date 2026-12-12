"""Fleet jobs: the daily expiry and photo retention runs, and the 5-minute shift sweep (§2, §2.1, §1.7)."""
import logging
from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import ACTIVE, CHECK_IN, OPS_CLOSE, CashShortfall, HandoverRecord, Shift

logger = logging.getLogger(__name__)

SHIFT_OVERDUE = 'fleet.shift_overdue'
CASH_SHORTFALL_PENDING = 'fleet.cash_shortfall'
DOCUMENT_EXPIRING = 'fleet.document_expiring'
NOTICE_DAYS = (30, 7, 1)
EXPIRY_COLUMNS = ('insurance_expiry', 'permit_expiry', 'fitness_expiry', 'puc_expiry', 'registration_expiry')


def _alert(kind, *, title, source_type, source_id, owner, payload):
    from servers.command_centre.services import raise_alert

    return raise_alert(kind, title=title, source_type=source_type, source_id=source_id,
                       city=owner.home_node if owner.home_node_id else None,
                       payload={'fleet_owner_id': owner.id, **payload})


def suspend_expired_vehicles(today=None):
    """A FLEET car with a lapsed paper is suspended (not its driver, who may take another car) and
    its shift ends after the current trip. Driver-owned cars keep the driver block in driver.tasks."""
    from servers.admin_audit.services import record_admin_action
    from servers.driver.models import Vehicle

    from .shifts import end_for_suspension

    today = today or timezone.localdate()
    lapsed = Q()
    for column in EXPIRY_COLUMNS:
        lapsed |= Q(**{f'{column}__lt': today})
    suspended = ended = later = 0
    for vehicle in Vehicle.objects.filter(lapsed, owner_kind='fleet').exclude(status='archived'):
        if vehicle.approval_status != 'suspended':
            before = vehicle.approval_status
            Vehicle.objects.filter(pk=vehicle.pk).update(approval_status='suspended')
            record_admin_action(None, action='fleet_vehicle_suspended', target_type='fleet_vehicle',
                                target_id=vehicle.id, before={'approval_status': before},
                                after={'approval_status': 'suspended'}, reason='a vehicle document expired')
            suspended += 1
        for shift in Shift.objects.filter(vehicle=vehicle, status=ACTIVE):
            outcome = end_for_suspension(shift)
            ended += outcome == 'ended'
            later += outcome == 'after_trip'
    return {'suspended': suspended, 'ended': ended, 'after_trip': later}


def notify_expiring(today=None):
    """Tell the fleet owner 30, 7 and 1 days before a fleet car's paper lapses (§2)."""
    from servers.driver.models import Vehicle

    today = today or timezone.localdate()
    raised = 0
    for days in NOTICE_DAYS:
        day = today + timedelta(days=days)
        due = Q()
        for column in EXPIRY_COLUMNS:
            due |= Q(**{column: day})
        for vehicle in (Vehicle.objects.select_related('fleet_owner').filter(due, owner_kind='fleet')
                        .exclude(status='archived')):
            _alert(DOCUMENT_EXPIRING, title=f'Fleet car {vehicle.vehicle_number}: a paper lapses in {days} '
                   f'day{"s" if days > 1 else ""}', source_type='fleet_vehicle_expiry',
                   source_id=f'{vehicle.id}:{day.isoformat()}:{days}', owner=vehicle.fleet_owner,
                   payload={'vehicle_id': vehicle.id, 'days': days})
            raised += 1
    return raised


def end_requested_shifts():
    """Shifts whose car was suspended mid-trip end once the trip is over."""
    from .shifts import end_for_suspension

    ended = 0
    for shift in Shift.objects.filter(status=ACTIVE).exclude(end_requested_reason=''):
        ended += end_for_suspension(shift, shift.end_requested_reason) == 'ended'
    return ended


def alert_overdue(now=None):
    """A shift still active `overdue_alert_minutes` after its planned end raises an ops alert (§2.1)."""
    now = now or timezone.now()
    raised = 0
    for shift in (Shift.objects.select_related('vehicle__fleet_owner').filter(status=ACTIVE, planned_end__lt=now)):
        owner = shift.vehicle.fleet_owner
        if shift.planned_end + timedelta(minutes=owner.overdue_alert_minutes) > now:
            continue
        late = int((now - shift.planned_end).total_seconds() // 60)
        _alert(SHIFT_OVERDUE, title=f'Fleet car {shift.vehicle.vehicle_number} not returned: {late} min '
               'past the shift end', source_type='fleet_shift', source_id=shift.id, owner=owner,
               payload={'shift_id': shift.id, 'vehicle_id': shift.vehicle_id, 'minutes_late': late})
        raised += 1
    return raised


def raise_cash_shortfalls(now=None):
    """Cash nobody confirmed receiving within `cash_window_hours` becomes a pending shortfall (all of it)."""
    now = now or timezone.now()
    raised = 0
    rows = (HandoverRecord.objects.select_related('shift__vehicle__fleet_owner', 'shift__driver')
            .filter(kind__in=(CHECK_IN, OPS_CLOSE), cash_expected_minor__gt=0, cash_received_at__isnull=True,
                    shift__cash_shortfall__isnull=True))
    for record in rows:
        owner = record.shift.vehicle.fleet_owner
        if record.created_at + timedelta(hours=owner.cash_window_hours) > now:
            continue
        short = record.cash_expected_minor   # nobody confirmed receiving any of it
        with transaction.atomic():
            # Same lock as confirm_cash: a confirmation that won the race leaves nothing to raise.
            locked = HandoverRecord.objects.select_for_update().filter(pk=record.pk,
                                                                       cash_received_at__isnull=True).first()
            if locked is None:
                continue
            shortfall, created = CashShortfall.objects.get_or_create(
                shift=record.shift, defaults={'driver': record.shift.driver, 'fleet_owner': owner,
                                              'currency': record.currency, 'amount_minor': short})
        if created:
            _alert(CASH_SHORTFALL_PENDING, title=f'Cash not handed over for shift {record.shift_id}',
                   source_type='fleet_cash_shortfall', source_id=shortfall.id, owner=owner,
                   payload={'shortfall_id': shortfall.id, 'shift_id': record.shift_id,
                            'amount_minor': short, 'currency': record.currency})
            raised += 1
    return raised


@shared_task(name='fleet.daily')
def fleet_daily():
    from .photos import purge_expired

    out = {'expiry': suspend_expired_vehicles(), 'notices': notify_expiring(), 'photos': purge_expired()}
    logger.info('fleet.daily %s', out)
    return out


@shared_task(name='fleet.sweep')
def fleet_sweep():
    out = {'ended': end_requested_shifts(), 'overdue': alert_overdue(), 'shortfalls': raise_cash_shortfalls()}
    if any(out.values()):
        logger.info('fleet.sweep %s', out)
    return out
