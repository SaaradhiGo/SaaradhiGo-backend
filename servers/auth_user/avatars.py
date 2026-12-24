"""Profile photos (User.avatar, Driver.photo_pending), served through the signed-in API.

24 Dec 2026 (owner): like driver documents, a profile photo never leaves the server as a
storage link, signed or public. Every response that shows one carries the API path
`/api/v1/auth/users/<id>/avatar/?v=<tag>` instead (the same field names, None when there
is no photo), and the app loads that path with its own sign-in. The bytes come from
`document_access.file_response`: private, no-store, nosniff, no-referrer, never a redirect.

WHO MAY OPEN WHOSE PHOTO
  * your own (and, with `?pending=1`, your own photo waiting for approval);
  * a rider: the driver of one of their trips that is still active or was requested in the
    last RECENT_TRIP_DAYS days;
  * whoever may read a fleet (`fleet.read`: its staff at that place, its partner users): the
    drivers that fleet engages now (an ended engagement keeps no access).
Anyone else gets 404, the same as "no photo", so the endpoint confirms nothing. Operators
review a new photo through the driver documents view (`profile_photo`), which is audited.

`?v=` is a short hash of the stored name: it changes when the photo does, so an app's image
cache never shows the old photo, and it names nothing.
"""

import hashlib
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from base.utils import error_response

PATH = '/api/v1/auth/users/{user_id}/avatar/'

#: How long after a trip its rider may still see the driver's photo (trip history).
RECENT_TRIP_DAYS = 30

#: Trip states in which the rider and driver are still together, however old the request.
ACTIVE_TRIP_STATES = ('requested', 'accepted', 'reached', 'in_progress')


def _name(field):
    return (getattr(field, 'name', '') or '') if field else ''


def avatar_path(user, request=None, *, pending=False):
    """The API path to `user`'s photo (absolute when a request is given), or None without one."""
    if user is None:
        return None
    if pending:
        field = getattr(getattr(user, 'driver', None), 'photo_pending', None)
    else:
        field = getattr(user, 'avatar', None)
    name = _name(field)
    if not name:
        return None
    tag = hashlib.sha256(name.encode()).hexdigest()[:12]
    path = PATH.format(user_id=user.pk) + f'?v={tag}' + ('&pending=1' if pending else '')
    if request is not None and hasattr(request, 'build_absolute_uri'):
        return request.build_absolute_uri(path)
    return path


def _rider_of_recent_trip(viewer, owner):
    from django.db.models import Q

    from servers.ride.models import Trip

    since = timezone.now() - timedelta(days=RECENT_TRIP_DAYS)
    return Trip.objects.filter(user_id=viewer, driver_id__user_id=owner).filter(
        Q(status_id__status_code__in=ACTIVE_TRIP_STATES) | Q(requested_at__gte=since)).exists()


def _fleet_reader(viewer, owner):
    from servers.fleet.access import may
    from servers.fleet.models import DriverEngagement

    # Only a live engagement: an ended (or superseded) one keeps no access to the photo.
    engagements = (DriverEngagement.objects.select_related('fleet_owner')
                   .filter(driver__user_id=owner, status='active'))
    return any(may(viewer, 'fleet.read', e.fleet_owner) for e in engagements)


def may_view(viewer, owner, *, pending=False):
    """Whether `viewer` may open `owner`'s photo (module docstring)."""
    if viewer is None or owner is None or not getattr(viewer, 'is_authenticated', False):
        return False
    if viewer.pk == owner.pk:
        return True
    if pending:
        return False
    return _rider_of_recent_trip(viewer, owner) or _fleet_reader(viewer, owner)


def _not_found():
    return error_response(code='NOT_FOUND', message='No photo here.', field='user_id',
                          issue='not found', status=status.HTTP_404_NOT_FOUND)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def avatar_view(request, user_id):
    """GET /auth/users/<id>/avatar/[?pending=1]  The photo's bytes, for whoever may see it."""
    pending = request.query_params.get('pending') in ('1', 'true')
    owner = get_user_model().objects.filter(pk=user_id).select_related('driver').first()
    if owner is None or not may_view(request.user, owner, pending=pending):
        return _not_found()
    field = getattr(getattr(owner, 'driver', None), 'photo_pending', None) if pending else owner.avatar
    if not _name(field):
        return _not_found()
    from servers.driver.document_access import file_response

    response = file_response(field)
    if response is None:
        return error_response(code='DOCUMENT_UNAVAILABLE', message='The photo cannot be opened right now.',
                              field='user_id', issue='file unreadable',
                              status=status.HTTP_503_SERVICE_UNAVAILABLE)
    return response
