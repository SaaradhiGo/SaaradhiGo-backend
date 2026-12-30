"""Service areas API (round 18): the console's country -> state -> city flow.

    GET  admin/service-areas/states/?country=IN|US          every state, with its area count
    GET  admin/service-areas/cities/?country=&state=&q=     city search (US Census / OpenStreetMap)
    GET  admin/service-areas/nearby/?ref=&exclude=a,b       nearby cities to add to an area
    GET  admin/service-areas/boundary/?ref=                 one boundary (cached)
    GET  admin/service-areas/places/?zone=&kind=&q=         airports, stations, bus stands near an area
    POST admin/service-areas/draft/                         everything worked out; nothing saved
    POST admin/service-areas/preview/                       the impact preview of that draft
    POST admin/service-areas/create/                        202: a zone.change request (maker-checker)

`zone.read` to look, `zone.write` to create (checked again, in scope, by `zone_workflow`).
"""
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from shapely.geometry import shape

from base.utils import error_response, success_response
from servers.admin_access.bridge import ScopedPermission
from servers.admin_access.scoping import scoped_or_none
from servers.approvals.service import ApprovalError

from . import service_areas as areas
from . import zone_impact, zone_workflow
from .models import ServiceZone

READ = ScopedPermission('zone.read')
WRITE = ScopedPermission('zone.write')


def _refused(exc):
    return exc.response()


def _zone_in_scope(request, zone_id):
    try:
        return scoped_or_none(request.user, ServiceZone.objects.all(), pk=int(zone_id))
    except (TypeError, ValueError):
        return None


def _not_found():
    return error_response(code='NOT_FOUND', message='No such service area', field='zone',
                          issue='No such service area', status=status.HTTP_404_NOT_FOUND)


def _guard_special(request, data):
    if str((data or {}).get('kind')) == 'special' and _zone_in_scope(request, data.get('zone')) is None:
        return _not_found()
    return None


@api_view(['GET'])
@permission_classes([IsAuthenticated, READ])
def states_view(request):
    try:
        country = str(request.query_params.get('country') or '').upper()
        return success_response({'country': country, 'states': areas.states(country)}, status.HTTP_200_OK)
    except ApprovalError as exc:
        return _refused(exc)


@api_view(['GET'])
@permission_classes([IsAuthenticated, READ])
def cities_view(request):
    p = request.query_params
    try:
        return success_response(areas.search_cities(str(p.get('country') or '').upper(),
                                                    str(p.get('state') or '').upper(), p.get('q')),
                                status.HTTP_200_OK)
    except ApprovalError as exc:
        return _refused(exc)


@api_view(['GET'])
@permission_classes([IsAuthenticated, READ])
def nearby_view(request):
    p = request.query_params
    exclude = [x for x in str(p.get('exclude') or '').split(',') if x][:20]
    try:
        return success_response(areas.nearby(p.get('ref'), exclude), status.HTTP_200_OK)
    except ApprovalError as exc:
        return _refused(exc)


@api_view(['GET'])
@permission_classes([IsAuthenticated, READ])
def boundary_view(request):
    try:
        return success_response(areas.boundary(request.query_params.get('ref')), status.HTTP_200_OK)
    except ApprovalError as exc:
        return _refused(exc)


@api_view(['GET'])
@permission_classes([IsAuthenticated, READ])
def places_view(request):
    p = request.query_params
    if _zone_in_scope(request, p.get('zone')) is None:
        return _not_found()
    try:
        return success_response(areas.places(p.get('zone'), str(p.get('kind') or ''), p.get('q') or ''),
                                status.HTTP_200_OK)
    except ApprovalError as exc:
        return _refused(exc)


@api_view(['POST'])
@permission_classes([IsAuthenticated, READ])
def draft_view(request):
    data = request.data or {}
    refusal = _guard_special(request, data)
    if refusal is not None:
        return refusal
    try:
        return success_response(areas.draft(data), status.HTTP_200_OK)
    except ApprovalError as exc:
        return _refused(exc)


@api_view(['POST'])
@permission_classes([IsAuthenticated, READ])
def preview_view(request):
    data = request.data or {}
    refusal = _guard_special(request, data)
    if refusal is not None:
        return refusal
    try:
        d = areas.draft(data)
    except ApprovalError as exc:
        return _refused(exc)
    values = {**d['values'], 'polygon_geojson': d['geometry']}
    result = zone_impact.impact(None, values, shape(d['geometry']), special=d['special'] is not None)
    parent_code = f"{values['country']}-{values['state_code']}" if d['new_city_node'] else None
    approval = zone_workflow.approval_outlook(request.user, values, new_city_parent_code=parent_code)
    # `cards` is the name the console reads (the service-areas contract); the zone preview's own
    # name stays too. `approval` drives the console's label: who can approve this request.
    return success_response({'problems': d['problems'], 'cards': result['cards_newly_applying'],
                             'approval': approval, **result}, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated, WRITE])
def create_view(request):
    data = request.data or {}
    refusal = _guard_special(request, data)
    if refusal is not None:
        return refusal
    try:
        outcome = areas.create(request.user, data, http_request=request)
    except ApprovalError as exc:
        return _refused(exc)
    row = outcome.request
    return success_response({'state': 'pending_approval' if row.status == 'requested' else row.status,
                             'approval_request': row.as_dict(), 'duplicate': outcome.duplicate},
                            status.HTTP_202_ACCEPTED)
