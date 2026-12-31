"""Round 19: who the live map's dots are -- name, vehicle (plate, type) and status.

The dot stream stays whitelist-only (dots.py). This list is a separate, read-only call for
holders of `liveops.read`, limited to the drivers the caller's own snapshot shows (same scope,
same city filter). Names and plates are shown in full only where the caller holds `pii.view` at
the driver's home city (the masking layer's TRUSTED policy); everyone else gets "Ravi K." and a plate with the middle hidden.
"""

from servers.admin_access.masking import TRUSTED, mask_name, policy_for

ROSTER_KEYS = frozenset({'driver_id', 'status', 'name', 'plate', 'vehicle_type', 'city'})


def mask_plate(plate):
    text = ''.join(str(plate or '').split())
    if len(text) <= 4:
        return '••' if text else ''
    return f'{text[:2]}••{text[-2:]}'


def roster_rows(user, dots):
    from servers.driver.models import Driver

    policies = {}

    def full_for(city):
        # pii.view must cover this driver's city, not just exist somewhere.
        if city is None:
            return False  # no city, no node to check: masked
        if city not in policies:
            policies[city] = policy_for(user, city) is TRUSTED
        return policies[city]

    by_id = {d['driver_id']: d for d in dots if d.get('driver_id') is not None}
    drivers = (Driver.objects.filter(pk__in=list(by_id))
               .select_related('user_id', 'home_city', 'active_vehicle', 'active_vehicle__vehicle_type_id'))
    rows = []
    for drv in drivers:
        dot = by_id[drv.pk]
        full = full_for(drv.home_city)
        name = (getattr(drv.user_id, 'full_name', '') or '').strip()
        vehicle = drv.active_vehicle
        plate = (vehicle.vehicle_number or '') if vehicle else ''
        vtype = (vehicle.vehicle_type_id.type if vehicle and vehicle.vehicle_type_id else
                 dot.get('vehicle_class') or '')
        rows.append({
            'driver_id': drv.pk,
            'status': dot.get('status'),
            'name': name if full else (mask_name(name) or ''),
            'plate': plate if full else mask_plate(plate),
            'vehicle_type': vtype,
            'city': dot.get('city'),
        })
    rows.sort(key=lambda r: (r['status'] != 'on_trip', (r['name'] or '').lower()))
    return rows
