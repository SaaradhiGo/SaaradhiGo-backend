"""The rider's profile photo for the driver of their trip (round 16, 25 Dec 2026, owner).

Served by trip, not by user: `/api/v1/ride/trips/<trip_id>/rider-photo/?v=<tag>`, so an offer can
carry the path without telling every offered driver who the rider is. Only the trip's assigned driver
may open it, and only while the trip is under way (accepted, reached, in progress); anyone else, and
the driver once the trip ended, gets 404 like "no photo". Bytes as for every photo: private, no-store,
never a storage link (`document_access.file_response`).
"""
import hashlib

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from base.utils import error_response

PATH = '/api/v1/ride/trips/{trip_id}/rider-photo/'
#: The states in which the driver and the rider are meeting or riding together.
TOGETHER = ('accepted', 'reached', 'in_progress')


def _name(field):
    return (getattr(field, 'name', '') or '') if field else ''


def rider_photo_path(trip):
    """The path to `trip`'s rider photo, or None when the rider has none."""
    name = _name(getattr(getattr(trip, 'user_id', None), 'avatar', None))
    if not name:
        return None
    return PATH.format(trip_id=trip.pk) + '?v=' + hashlib.sha256(name.encode()).hexdigest()[:12]


def _status(trip):
    return str(getattr(getattr(trip, 'status_id', None), 'status_code', '') or '')


def may_view(viewer, trip):
    driver = getattr(trip, 'driver_id', None)
    return (driver is not None and driver.user_id_id == getattr(viewer, 'pk', None)
            and _status(trip) in TOGETHER)


def _not_found():
    return error_response(code='NOT_FOUND', message='No photo here.', field='trip_id',
                          issue='not found', status=status.HTTP_404_NOT_FOUND)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def rider_photo_view(request, trip_id):
    """GET /ride/trips/<id>/rider-photo/  The rider's photo, for the trip's driver while it is under way."""
    from servers.ride.models import Trip

    trip = Trip.objects.select_related('user_id', 'driver_id', 'status_id').filter(pk=trip_id).first()
    if trip is None or not may_view(request.user, trip):
        return _not_found()
    field = trip.user_id.avatar
    if not _name(field):
        return _not_found()
    from servers.driver.document_access import file_response

    response = file_response(field)
    if response is None:
        return error_response(code='DOCUMENT_UNAVAILABLE', message='The photo cannot be opened right now.',
                              field='trip_id', issue='file unreadable',
                              status=status.HTTP_503_SERVICE_UNAVAILABLE)
    return response
