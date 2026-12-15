"""Console API for the Telangana gig-worker exports: list (counts only), download, and record a Board upload.

`privacy.manage` held at India or Global scope (Super Admin). The file is streamed through the API,
never a storage URL, and every download is an audit row."""

from datetime import timedelta

from django.db import transaction
from django.http import FileResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from base.utils import error_response, success_response
from servers.admin_access.bridge import ScopedPermission, granted
from servers.admin_audit.services import record_admin_action

from .gig_export import COUNTRY, _aware, expires_on
from .models import GigWorkerExport, GigWorkerExportUpload

PERM = 'privacy.manage'


def _refusal(request):
    from servers.admin_access.models import GeoNode

    india = GeoNode.objects.filter(code=COUNTRY).first()
    if india is None or not granted(request.user, PERM, india)[0]:
        return error_response(code='FORBIDDEN', message='India data needs privacy.manage for India.',
                              field='general', issue='scope', status=status.HTTP_403_FORBIDDEN)
    return None


def _upload(u):
    return {'id': u.id, 'uploaded_at': u.uploaded_at, 'board_reference': u.board_reference, 'note': u.note,
            'recorded_by': u.recorded_by_label, 'created_at': u.created_at}


def _item(row):
    return {'id': row.id, 'period': row.period, 'period_start': row.period_start,
            'period_end': row.period_end, 'row_count': row.row_count, 'counts': row.counts,
            'columns': row.columns, 'sha256': row.sha256, 'created_at': row.created_at,
            'rebuilt_at': row.rebuilt_at, 'created_by': row.created_by_label,
            'expires_on': expires_on(row), 'file_deleted_at': row.file_deleted_at,
            'uploads': [_upload(u) for u in row.uploads.all()]}


def _bad(code, message, field, http=status.HTTP_400_BAD_REQUEST):
    return error_response(code=code, message=message, field=field, issue=message, status=http)


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission(PERM)])
def gig_worker_exports(request):
    refusal = _refusal(request)
    if refusal:
        return refusal
    rows = GigWorkerExport.objects.prefetch_related('uploads')[:100]
    return success_response({'results': [_item(r) for r in rows]},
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
    if row.file_deleted_at is not None:
        return _bad('EXPORT_EXPIRED', 'This file passed its retention period and was deleted.', 'export_id',
                    status.HTTP_410_GONE)
    record_admin_action(request, action='gig_worker_export_downloaded', target_type='gig_worker_export',
                        target_id=row.pk, after={'period': row.period, 'rows': row.row_count},
                        reason='Gig-worker database download')
    response = FileResponse(row.file.open('rb'), as_attachment=True,
                            filename=f'gig-workers-{row.period}.csv', content_type='text/csv')
    response['Cache-Control'] = 'no-store'
    return response


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission(PERM)])
def gig_worker_export_upload(request, export_id):
    """Ops uploaded this file to the Board's portal: {board_reference, uploaded_at?, note?}. Audited."""
    refusal = _refusal(request)
    if refusal:
        return refusal
    row = GigWorkerExport.objects.filter(pk=export_id).first()
    if row is None:
        return _bad('NOT_FOUND', 'No such export.', 'export_id', status.HTTP_404_NOT_FOUND)
    reference = str(request.data.get('board_reference') or '').strip()
    if not reference or len(reference) > 100:
        return _bad('BOARD_REFERENCE_REQUIRED', "Enter the Board's acknowledgement number (up to 100 characters).",
                    'board_reference')
    note = str(request.data.get('note') or '').strip()
    if len(note) > 500:
        return _bad('NOTE_TOO_LONG', 'Keep the note under 500 characters.', 'note')
    raw = request.data.get('uploaded_at')
    when = parse_datetime(str(raw)) if raw else timezone.now()
    if when is None or timezone.is_naive(when) or when > timezone.now() or when < _aware(
            row.period_end + timedelta(days=1)):
        return _bad('INVALID_UPLOADED_AT', 'Give the upload time with its zone, after the period and not in the future.',
                    'uploaded_at')
    with transaction.atomic():
        upload = GigWorkerExportUpload.objects.create(
            export=row, uploaded_at=when, board_reference=reference, note=note, recorded_by=request.user,
            recorded_by_label=(request.user.email or f'user:{request.user.pk}')[:255])
        record_admin_action(request, action='gig_worker_export_upload_recorded', target_type='gig_worker_export',
                            target_id=row.pk, after={'period': row.period, 'upload_id': upload.pk,
                                                     'board_reference': reference,
                                                     'uploaded_at': when.isoformat()},
                            reason=f'Gig-worker file {row.period} uploaded to the Welfare Board')
    return success_response(_upload(upload), status.HTTP_201_CREATED)
