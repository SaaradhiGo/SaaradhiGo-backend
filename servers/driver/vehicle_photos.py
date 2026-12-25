"""Vehicle photos, served through the signed-in API (round 15, 24 Dec 2026, owner).

Like driver documents and profile photos (servers/auth_user/avatars.py), a vehicle photo never
leaves the server as a storage link, signed or public. The five photo columns live in the private
bucket, and every response that shows one carries the API path
`/api/v1/driver/vehicles/<id>/photos/<side>/?v=<tag>` instead (same field names, None when there is
no photo). The app or console loads that path with its own sign-in; the bytes come from
`document_access.file_response`: private, no-store, nosniff, no-referrer, never a redirect.

WHO MAY OPEN A VEHICLE'S PHOTOS
  * the driver who owns the vehicle, or drives it now (their active vehicle, a fleet car included);
  * staff holding `driver.read` with the vehicle's driver in their scope (the driver's city; a
    KYC-only reviewer, drivers in the KYC queue), the same rule as the console's vehicle list;
  * whoever may read a fleet (`fleet.read`): that fleet's own cars, and the cars of drivers it
    engages now (an ended engagement keeps no access).
Riders never see vehicle photos in the app, so a rider has no access. Anyone else gets 404, the
same as "no photo", so the endpoint confirms nothing.

`?v=` is a short hash of the stored name: it changes when the photo does (no stale image cache),
and it names nothing.
"""

import hashlib

from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from base.utils import error_response

PATH = '/api/v1/driver/vehicles/{vehicle_id}/photos/{side}/'

#: Side in the path -> column on Vehicle. `vehicle_pic` is the front.
SIDES = {'front': 'vehicle_pic', 'back': 'photo_back', 'left': 'photo_left', 'right': 'photo_right',
         'interior': 'photo_interior'}
COLUMN_SIDES = {column: side for side, column in SIDES.items()}


def _name(field):
    return (getattr(field, 'name', '') or '') if field else ''


def photo_path(vehicle, column, request=None):
    """The API path to one of `vehicle`'s photos (absolute when a request is given), or None."""
    if vehicle is None or column not in COLUMN_SIDES:
        return None
    name = _name(getattr(vehicle, column, None))
    if not name:
        return None
    tag = hashlib.sha256(name.encode()).hexdigest()[:12]
    path = PATH.format(vehicle_id=vehicle.pk, side=COLUMN_SIDES[column]) + f'?v={tag}'
    if request is not None and hasattr(request, 'build_absolute_uri'):
        return request.build_absolute_uri(path)
    return path


class VehiclePhotoField(serializers.Field):
    """Read-only: a vehicle photo column as its signed-in API path (never a storage link)."""

    def __init__(self, **kwargs):
        kwargs['read_only'] = True
        kwargs.setdefault('source', '*')
        super().__init__(**kwargs)

    def bind(self, field_name, parent):
        super().bind(field_name, parent)
        self.column = field_name

    def to_representation(self, vehicle):
        return photo_path(vehicle, self.column, (self.context or {}).get('request'))


def _drives_it(viewer, vehicle):
    driver = getattr(viewer, 'driver', None)  # None for a rider or staff account
    if vehicle.driver_id_id is not None and vehicle.driver_id.user_id_id == viewer.pk:
        return True
    return driver is not None and driver.active_vehicle_id == vehicle.pk


def _staff_reader(viewer, driver):
    from servers.admin_access.bridge import granted, node_of
    from servers.admin_access.scoping import scoped_or_none

    from .admin_views import for_kyc_view
    from .models import Driver

    if not granted(viewer, 'driver.read', node_of(driver))[0]:
        return False
    return scoped_or_none(viewer, for_kyc_view(viewer, Driver.objects.all()), id=driver.pk) is not None


def _fleet_reader(viewer, vehicle):
    from servers.auth_user.avatars import _fleet_reader as reads_engaged_driver
    from servers.fleet.access import may

    if vehicle.fleet_owner_id is not None and may(viewer, 'fleet.read', vehicle.fleet_owner):
        return True
    return vehicle.driver_id_id is not None and reads_engaged_driver(viewer, vehicle.driver_id.user_id)


def may_view(viewer, vehicle):
    """Whether `viewer` may open `vehicle`'s photos (module docstring)."""
    if viewer is None or vehicle is None or not getattr(viewer, 'is_authenticated', False):
        return False
    if _drives_it(viewer, vehicle):
        return True
    if vehicle.driver_id_id is not None and _staff_reader(viewer, vehicle.driver_id):
        return True
    return _fleet_reader(viewer, vehicle)


def _not_found():
    return error_response(code='NOT_FOUND', message='No photo here.', field='vehicle_id',
                          issue='not found', status=status.HTTP_404_NOT_FOUND)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def vehicle_photo_view(request, vehicle_id, side):
    """GET /driver/vehicles/<id>/photos/<side>/  One vehicle photo's bytes, for whoever may see it."""
    from .models import Vehicle

    column = SIDES.get(side)
    vehicle = (Vehicle.objects.select_related('driver_id__user_id', 'fleet_owner').filter(pk=vehicle_id).first()
               if column else None)
    if vehicle is None or not may_view(request.user, vehicle):
        return _not_found()
    field = getattr(vehicle, column, None)
    if not _name(field):
        return _not_found()
    from .document_access import file_response

    response = file_response(field)
    if response is None:
        return error_response(code='DOCUMENT_UNAVAILABLE', message='The photo cannot be opened right now.',
                              field='vehicle_id', issue='file unreadable',
                              status=status.HTTP_503_SERVICE_UNAVAILABLE)
    return response
