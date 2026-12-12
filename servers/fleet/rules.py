"""Fleet rules that other modules ask (FLEET-MODEL.md §2): the online gate, the one-engagement rule,
the country switch and whether a car may be handed out until a given time."""
from django.utils import timezone

from .models import ACTIVE


class FleetRefusal(Exception):
    """A fleet rule said no. `code` is what the apps explain (§4); `status` is the HTTP status."""

    def __init__(self, code, message, status=409, field=None):
        super().__init__(message)
        self.code, self.message, self.status, self.field = code, message, status, field


# Codes the apps explain (§4). The two one-engagement codes are distinct on purpose.
ENGAGED_NO_OWN_CAR = 'FLEET_ENGAGED_NO_OWN_CAR'
OWN_CAR_ACTIVE = 'FLEET_OWN_CAR_ACTIVE'
FLEET_DISABLED = 'FLEET_DISABLED'


def fleet_enabled(country):
    from servers.pricing.regulation_models import MarketRegulation

    return MarketRegulation.objects.filter(country=(country or '').upper(), state_code='',
                                           fleet_enabled=True).exists()


def active_engagement(driver):
    from .models import DriverEngagement

    if driver is None:
        return None
    return (DriverEngagement.objects.select_related('fleet_owner')
            .filter(driver=driver, status='active').first())


def active_shift(driver):
    from .models import Shift

    return Shift.objects.select_related('vehicle', 'engagement').filter(driver=driver, status=ACTIVE).first()


def has_own_active_car(driver):
    from servers.driver.models import Vehicle

    return Vehicle.objects.filter(driver_id=driver, owner_kind='driver', status='active').exists()


def refuse_own_car(driver):
    """A driver with an active engagement cannot add or activate their own car (§2)."""
    if active_engagement(driver) is not None:
        raise FleetRefusal(ENGAGED_NO_OWN_CAR, 'You drive for a fleet, so you cannot add or switch on '
                           'your own car. Ask your fleet to end the engagement first.')


def refuse_engagement(driver):
    """A driver with an active own car cannot be given an engagement until it is deactivated (§2)."""
    if has_own_active_car(driver):
        raise FleetRefusal(OWN_CAR_ACTIVE, 'This driver has their own active car. Deactivate it before '
                           'engaging them with a fleet.')


def _local_date(moment):
    return timezone.localtime(moment).date() if timezone.is_aware(moment) else moment.date()


def document_problems(vehicle, until):
    """Labels of the car's dated documents that lapse before `until` (or have no date where the
    market asks for them). Fleet cars only; driver-owned cars keep today's checks."""
    from servers.driver import requirements as req

    country = vehicle.fleet_owner.country if vehicle.fleet_owner_id else 'IN'
    items = req.resolve(country)['items']
    last_day = _local_date(until)
    out = []
    for key, column in req.EXPIRY_FOR.items():
        expiry = getattr(vehicle, column, None)
        needed = items.get(key, {}).get('need') == req.REQUIRED
        if expiry is None:
            if needed:
                out.append(f'{req.ITEMS[key][1]}: no expiry date on file')
        elif expiry < last_day:
            out.append(f'{req.ITEMS[key][1]} expires on {expiry.isoformat()}')
    return out


def vehicle_problems(vehicle, until):
    """Why this fleet car may not be driven until `until`: not approved, under maintenance, papers."""
    out = []
    if vehicle.approval_status != 'approved':
        out.append(f'The car is {vehicle.get_approval_status_display().lower()}, not approved')
    if vehicle.status != 'active':
        out.append('The car is under maintenance' if vehicle.status == 'under_maintenance'
                   else 'The car is not in service')
    return out + document_problems(vehicle, until)


def assigned_vehicle_unmet(driver):
    """The `assigned_vehicle` blocking item (§2): an engaged driver needs an active shift whose car
    is approved, has every paper valid to the planned end and is not under maintenance. Empty for
    a driver-owned driver, whose checks stay exactly as before."""
    if driver is None:
        return []
    engagement = active_engagement(driver)
    vehicle = getattr(driver, 'active_vehicle', None)
    if engagement is None:
        if vehicle is not None and vehicle.owner_kind == 'fleet':
            return ['Your fleet engagement has ended. Return the car.']
        return []
    if not fleet_enabled(engagement.fleet_owner.country):
        return ['Fleet driving is not switched on in your country yet']
    shift = active_shift(driver)
    if shift is None:
        return ['Start your shift to take your assigned car']
    if driver.active_vehicle_id != shift.vehicle_id:
        return ['Check out your assigned car again']
    return vehicle_problems(shift.vehicle, shift.planned_end)
