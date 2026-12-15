"""Console API for the Telangana gig-worker exports: list (counts only) and download.

`privacy.manage` held at India or Global scope (Super Admin). The file is streamed through the API,
never a storage URL, and every download is an audit row."""

from django.http import FileResponse
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from base.utils import error_response, success_response
from servers.admin_access.bridge import ScopedPermission, granted
from servers.admin_audit.services import record_admin_action

from .gig_export import COUNTRY
from .models import GigWorkerExport

PERM = 'privacy.manage'


def _refusal(request):
    from servers.admin_access.models import GeoNode

    india = GeoNode.objects.filter(code=COUNTRY).first()
    if india is None or not granted(request.user, PERM, india)[0]:
        return error_response(code='FORBIDDEN', message='India data needs privacy.manage for India.',
                              field='general', issue='scope', status=status.HTTP_403_FORBIDDEN)
    return None


def _item(row):
    return {'id': row.id, 'period': row.period, 'period_start': row.period_start,
            'period_end': row.period_end, 'row_count': row.row_count, 'counts': row.counts,
            'columns': row.columns, 'sha256': row.sha256, 'created_at': row.created_at,
            'rebuilt_at': row.rebuilt_at, 'created_by': row.created_by_label}


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission(PERM)])
def gig_worker_exports(request):
    refusal = _refusal(request)
    if refusal:
        return refusal
    return success_response({'results': [_item(r) for r in GigWorkerExport.objects.all()[:100]]},
                            status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission(PERM)])
def gig_worker_export_download(request, export_id):
    refusal = _refusal(request)
    if refusal:
        return refusal
    row = GigWorkerExport.objects.filter(pk=export_id).first()
    if row is None:
        return error_response(code='NOT_FOUND', message='No such export.', field='export_id',
                              issue='not found', status=status.HTTP_404_NOT_FOUND)
    record_admin_action(request, action='gig_worker_export_downloaded', target_type='gig_worker_export',
                        target_id=row.pk, after={'period': row.period, 'rows': row.row_count},
                        reason='Gig-worker database download')
    response = FileResponse(row.file.open('rb'), as_attachment=True,
                            filename=f'gig-workers-{row.period}.csv', content_type='text/csv')
    response['Cache-Control'] = 'no-store'
    return response
