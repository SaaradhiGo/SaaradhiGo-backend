"""Drivers & KYC module (operator console, module 3): list, queue, detail, writes.

WHAT LIVES HERE
---------------
* The driver list's server-side filters, sort and pages (the route and its
  permission stay in `admin_views.list_drivers_admin`, so the console's URL
  is unchanged), and the KYC queue.
* The detail's extra sections: per-document review state, the approval
  blockers, ratings, SOS / ticket counts, suspension, status history, notes,
  the driver's audit trail and the actions the caller may take.
* The writes: per-document approve / reject, approve driver, suspend,
  reinstate, internal note, vehicle activate / deactivate, bulk, and the
  `driver.deactivate` executor that replaces the old hard delete.

RULES THIS FILE KEEPS
---------------------
* Every write is gated by `ScopedPermission`, re-checked at the driver's
  home city (out of scope or outside a KYC-only caller's queue answers 404),
  audited with `record_admin_action`, and idempotent: repeating a write
  changes nothing and writes no second audit row.
* Nothing here touches earnings, commissions, incentives or payouts.
* Suspension reuses the dispatch gate that already exists: it writes the
  two columns the licence-expiry sweeper writes (`approved=False`,
  `status='blocked'`), which `qa_eligibility.may_operate` and the socket's
  blocked check refuse at connect, on offers and on accept.
"""

import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Exists, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated

from base.utils import error_response, success_response
from servers.admin_access.bridge import ScopedPermission, granted, node_of
from servers.admin_access.scoping import (
    ScopeNotHeld, scoped, scoped_or_none, scoped_to_request,
)
from servers.admin_audit.services import record_admin_action
from servers.approvals import bulk, registry
from servers.approvals import service as approvals
from servers.approvals.actions import BULK_ACTION, DRIVER_DEACTIVATE
from servers.ride.admin_trips import (
    BadInput, _approval_answer, _bool, _csv, _date, _idempotency_key, _int, _iso, _staff,
    _text,
)

from . import compliance
from .admin_views import for_kyc_view
from .models import (
    Driver, DriverDocumentReview, DriverNote, DriverSuspension, Vehicle,
)

from .earnings import trip_count_annotation
from .ratings import rating_annotations

logger = logging.getLogger(__name__)

TARGET = 'driver'

KYC_STATES = ('pending', 'in_review', 'approved', 'rejected', 'expired')
ONLINE_STATUSES = ('online', 'on ride')
VEHICLE_EXPIRIES = ('insurance_expiry', 'permit_expiry', 'fitness_expiry', 'puc_expiry', 'registration_expiry')
#: Document key -> its expiry column on the owner (driver or vehicle).
DOCUMENT_EXPIRY = {'license_front': 'license_expiry', 'license_back': 'license_expiry',
                   'health_insurance': 'health_insurance_expiry', 'term_insurance': 'term_insurance_expiry',
                   'insurance': 'insurance_expiry', 'permit': 'permit_expiry', 'fitness': 'fitness_expiry',
                   'puc': 'puc_expiry', 'registration': 'registration_expiry'}
SUSPEND_REASONS = {k: v for k, v in DriverSuspension.REASON_CHOICES if k != 'deactivated'}
BULK_ACTIONS = ('suspend', 'reinstate')
BULK_MAX_IDS = 500
REASON_LIMIT = 500

SORTS = {
    'id': 'id',
    'joined': 'user_id__created_at',
    'rating': 'ratings',
    'trips': 'trip_count',
    'waiting': 'waiting_since',
    'license_expiry': 'license_expiry',
}
DEFAULT_SORT = '-id'

#: Audit actions that change a driver's standing, shown as status history.
STATUS_ACTIONS = (
    'kyc_update', 'driver_approved', 'driver_suspended', 'driver_reinstated',
    'driver_deactivated', 'driver_document_reviewed',
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _has_file(obj, column):
    field = getattr(obj, column, None) if obj is not None else None
    return bool(field and getattr(field, 'name', ''))


def _today():
    return timezone.now().date()


def _country(driver):
    """The approvals country: the home city's, else the phone number's."""
    node = getattr(driver, 'home_city', None)
    code = getattr(node, 'code', '') or ''
    if code and code != 'GLOBAL':
        return code.split('-')[0]
    return compliance.driver_country_code(driver)


def city_tz(node):
    """The time zone a home city keeps: its service zone's, else its country's."""
    from base.countries import get_country
    from base.market_time import _zoneinfo, zone_timezone
    from servers.pricing.models import ServiceZone

    if node is None:
        return _zoneinfo(None)
    zone = ServiceZone.objects.filter(geo_node=node).order_by('id').first()
    if zone is not None:
        return zone_timezone(zone)
    try:
        return _zoneinfo(get_country(node.code.split('-')[0]).default_timezone)
    except Exception:
        return _zoneinfo(None)


def _city(driver, tzs=None):
    node = getattr(driver, 'home_city', None)
    if node is None:
        return None
    # 12 Nov: one zone lookup per city per page, not one per row (`tzs` is the page's memo).
    if tzs is None:
        tz = city_tz(node)
    else:
        tz = tzs[node.id] if node.id in tzs else tzs.setdefault(node.id, city_tz(node))
    return {'code': node.code, 'name': node.name, 'timezone': str(tz)}


def active_suspension_q():
    return Q(id__in=DriverSuspension.objects.filter(lifted_at__isnull=True)
             .values('driver_id'))


def expired_q(today=None):
    today = today or _today()
    q = Q(license_expiry__lt=today)
    for name in VEHICLE_EXPIRIES:
        q |= Q(**{f'active_vehicle__{name}__lt': today})
    return q


def expiring_q(days, today=None):
    today = today or _today()
    until = today + timedelta(days=days)
    q = Q(license_expiry__gte=today, license_expiry__lte=until)
    for name in VEHICLE_EXPIRIES:
        q |= Q(**{f'active_vehicle__{name}__gte': today,
                  f'active_vehicle__{name}__lte': until})
    return q


def _uploaded_q():
    return Q(license_doc__isnull=False) & ~Q(license_doc='')


def kyc_state_q(state, today=None):
    if state == 'approved':
        return Q(approved=True)
    if state == 'rejected':
        return Q(approved=False, doc_status='rejected')
    if state == 'in_review':
        # Documents on file, nobody has decided yet. `doc_status='approved'`
        # with `approved=False` is a driver the expiry sweeper took off the
        # road: they are back in review.
        return Q(approved=False) & ~Q(doc_status='rejected') & _uploaded_q()
    if state == 'pending':
        return Q(approved=False) & ~Q(doc_status='rejected') & ~_uploaded_q()
    if state == 'expired':
        return expired_q(today)
    raise BadInput('INVALID_FILTER', f'kyc_state must be one of {", ".join(KYC_STATES)}.',
                   'kyc_state')


def kyc_state(driver):
    if driver.approved:
        return 'approved'
    if driver.doc_status == 'rejected':
        return 'rejected'
    return 'in_review' if _has_file(driver, 'license_doc') else 'pending'


def documents_expired(driver, today=None):
    today = today or _today()
    if driver.license_expiry and driver.license_expiry < today:
        return True
    vehicle = driver.active_vehicle
    return bool(vehicle) and any(
        getattr(vehicle, n) and getattr(vehicle, n) < today for n in VEHICLE_EXPIRIES)


def annotate(queryset):
    from servers.ride.models import TripFlag

    return queryset.annotate(
        is_suspended=Exists(DriverSuspension.objects.filter(
            driver=OuterRef('pk'), lifted_at__isnull=True)),
        is_flagged=Exists(TripFlag.objects.filter(
            trip__driver_id=OuterRef('pk'), cleared_at__isnull=True)),
        waiting_since=Coalesce('uploaded_timestamp', 'user_id__created_at'),
        # 12 Nov: the one trip count and the rating summary, in the list's own query.
        trip_count=trip_count_annotation(),
        **rating_annotations(),
    )


def _decimal(params, name):
    raw = params.get(name)
    if raw in (None, ''):
        return None
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation:
        raise BadInput('INVALID_FILTER', f'{name} must be a number.', name)
    if value < 0 or value > 5:
        raise BadInput('INVALID_FILTER', f'{name} must be between 0 and 5.', name)
    return value


def _joined_q(queryset, date_from, date_to):
    """user joined within [date_from, date_to] in EACH driver's home-city day."""
    from base.market_time import _zoneinfo
    from servers.admin_access.models import GeoNode

    def bounds(tz):
        q = Q()
        if date_from:
            q &= Q(user_id__created_at__gte=datetime.combine(date_from, time.min, tzinfo=tz))
        if date_to:
            q &= Q(user_id__created_at__lt=datetime.combine(
                date_to + timedelta(days=1), time.min, tzinfo=tz))
        return q

    node_ids = set(queryset.exclude(home_city=None)
                   .values_list('home_city_id', flat=True).distinct())
    by_tz = {}
    for node in GeoNode.objects.filter(id__in=node_ids):
        tz = city_tz(node)
        by_tz.setdefault(str(tz), (tz, []))[1].append(node.id)
    combined = Q(home_city__isnull=True) & bounds(_zoneinfo(None))
    for tz, ids in by_tz.values():
        combined |= Q(home_city_id__in=ids) & bounds(tz)
    return combined


def filter_drivers(params, queryset, today=None):
    """Apply the list's filters and sort. Raises BadInput on a malformed value."""
    today = today or _today()
    queryset = annotate(queryset)

    states = _csv(params.get('kyc_state'))
    if states:
        q = Q()
        for state in states:
            q |= kyc_state_q(state, today)
        queryset = queryset.filter(q)

    driver_id = params.get('id') or params.get('driver_id')
    if driver_id:
        queryset = queryset.filter(id=_int(driver_id, 'id'))

    # The filters the list has always taken.
    approved = _bool(params, 'approved')
    if approved is not None:
        queryset = queryset.filter(approved=approved)
    statuses = _csv(params.get('status'))
    if statuses:
        queryset = queryset.filter(status__in=statuses)

    online = _bool(params, 'online')
    if online is True:
        queryset = queryset.filter(status__in=ONLINE_STATUSES)
    elif online is False:
        queryset = queryset.exclude(status__in=ONLINE_STATUSES)

    vehicle_types = _csv(params.get('vehicle_type'))
    if vehicle_types:
        queryset = queryset.filter(active_vehicle__vehicle_type_id__type__in=vehicle_types)

    within = params.get('expiring_within')
    if within not in (None, ''):
        days = _int(within, 'expiring_within')
        if days < 0 or days > 366:
            raise BadInput('INVALID_FILTER', 'expiring_within must be 0 to 366 days.',
                           'expiring_within')
        queryset = queryset.filter(expiring_q(days, today))

    low, high = _decimal(params, 'rating_min'), _decimal(params, 'rating_max')
    if low is not None and high is not None and low > high:
        raise BadInput('INVALID_FILTER', 'rating_min is above rating_max.', 'rating_min')
    if low is not None:
        queryset = queryset.filter(ratings__gte=low)
    if high is not None:
        queryset = queryset.filter(ratings__lte=high)
    # 12 Nov: "Low rating" -- an average below the setting from enough ratings; never "no rating".
    if _bool(params, 'low_rating'):
        from .ratings import low_rating_q
        queryset = queryset.filter(low_rating_q())

    joined_from, joined_to = _date(params, 'joined_from'), _date(params, 'joined_to')
    if joined_from and joined_to and joined_from > joined_to:
        raise BadInput('INVALID_DATE', 'joined_from is after joined_to.', 'joined_from')
    if joined_from or joined_to:
        queryset = queryset.filter(_joined_q(queryset, joined_from, joined_to))

    for name, column in (('suspended', 'is_suspended'), ('flagged', 'is_flagged')):
        wanted = _bool(params, name)
        if wanted is not None:
            queryset = queryset.filter(**{column: wanted})

    ordering = (params.get('ordering') or DEFAULT_SORT).strip()
    key = ordering.lstrip('-')
    if key not in SORTS:
        raise BadInput(
            'INVALID_FILTER',
            f'ordering must be one of {", ".join(sorted(SORTS))} (prefix - for descending).',
            'ordering')
    prefix = '-' if ordering.startswith('-') else ''
    return queryset.order_by(f'{prefix}{SORTS[key]}', f'{prefix}id')


# ---------------------------------------------------------------------------
# List and queue
# ---------------------------------------------------------------------------

class DriverPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


def _base_row(driver):
    """The list row's own fields. Not `DriverAdminListSerializer`: that one
    builds a presigned licence URL per row and sends the user's FCM token,
    dob and street address, none of which a list needs."""
    user = driver.user_id
    return {
        'id': driver.id,
        'ref': driver.public_ref or f'D-{driver.id}',  # 24 Nov: the reference people see
        'user_details': {
            'id': user.id, 'full_name': user.full_name, 'phone_number': user.phone_number,
            'email': user.email, 'role': user.role, 'is_active': user.is_active,
        },
        'docs_uploaded': _has_file(driver, 'license_doc'),
        'license_expiry': _iso(driver.license_expiry),
        'status': driver.status,
        'total_trips': getattr(driver, 'trip_count', None),
        # 24 Nov: no rated trips reads "—", never the 5.00 default.
        'ratings': str(driver.ratings) if getattr(driver, 'rating_count', 1) else None,
        'rating_count': getattr(driver, 'rating_count', None),
        'approved': driver.approved,
        'active_vehicle': driver.active_vehicle_id,
    }


def _row(driver, today, tzs=None):
    vehicle = driver.active_vehicle
    row = _base_row(driver)
    row.update({
        'kyc_state': kyc_state(driver),
        'doc_status': driver.doc_status,
        'suspended': bool(getattr(driver, 'is_suspended', False)),
        'flagged': bool(getattr(driver, 'is_flagged', False)),
        'documents_expired': documents_expired(driver, today),
        'online': driver.status in ONLINE_STATUSES,
        'home_city': _city(driver, tzs),
        'vehicle_type': (vehicle.vehicle_type_id.type
                         if vehicle and vehicle.vehicle_type_id else None),
        'vehicle_number': vehicle.vehicle_number if vehicle else None,
        'joined_at': _iso(getattr(driver.user_id, 'created_at', None)),
        'waiting_since': _iso(getattr(driver, 'waiting_since', None)),
    })
    return row


def _page(request, queryset, build):
    paginator = DriverPagination()
    page = paginator.paginate_queryset(queryset, request)
    django_page = paginator.page
    return success_response({
        'count': django_page.paginator.count,
        'next': paginator.get_next_link(),
        'previous': paginator.get_previous_link(),
        'page': django_page.number,
        'page_size': paginator.get_page_size(request),
        'total_pages': django_page.paginator.num_pages,
        'ordering': (request.query_params.get('ordering') or DEFAULT_SORT),
        'results': build(page),
    }, status.HTTP_200_OK)


def list_response(request, queryset):
    """Body of GET /driver/admin/ for an already SCOPED queryset."""
    try:
        # 24 Nov (owner): people of an archived place (QA's Austin) are out of every working list.
        from servers.admin_access.readiness import hidden_city_ids

        hidden = hidden_city_ids()  # archived places; not-launched people stay listed
        queryset = filter_drivers(request.query_params, queryset.exclude(home_city_id__in=hidden).select_related(
            'user_id', 'home_city', 'active_vehicle', 'active_vehicle__vehicle_type_id'))
    except BadInput as exc:
        return exc.response()
    today = _today()

    def build(page):
        tzs = {}
        return [_row(d, today, tzs) for d in page]

    return _page(request, queryset, build)


def _document_rows(driver, vehicle, documents_visible):
    """Each required document of one owner (the driver, or one vehicle)."""
    owner = vehicle if vehicle is not None else driver
    if vehicle is None:
        checks = compliance.evaluate_driver(driver)
        columns = compliance.DRIVER_DOCUMENT_COLUMNS
    else:
        checks = compliance.evaluate_vehicle(vehicle, driver)
        columns = compliance.VEHICLE_DOCUMENT_COLUMNS
    latest = {}
    for review in (DriverDocumentReview.objects
                   .filter(driver=driver, vehicle=vehicle)
                   .select_related('reviewed_by').order_by('reviewed_at', 'id')):
        latest[review.document_key] = review
    rows = []
    for key, check in checks.items():
        column = columns.get(key)
        field = getattr(owner, column, None) if column else None
        name = getattr(field, 'name', '') if field else ''
        if key in compliance.OPTIONAL_DRIVER_DOCUMENTS and not name:
            continue  # optional MVAG records (9 Nov) are reviewed once uploaded
        review = latest.get(key)
        current = review is not None and review.file_name == name
        rows.append({
            'key': key,
            'label': check['label'],
            # 12 Nov: the expiry on record, shown beside the document in the console.
            'expires': _iso(getattr(owner, DOCUMENT_EXPIRY.get(key, ''), None) if DOCUMENT_EXPIRY.get(key) else None),
            'description': compliance.document_description(key),
            'owner': 'vehicle' if vehicle is not None else 'driver',
            'vehicle_id': vehicle.id if vehicle is not None else None,
            'present': check['present'],
            'recordable': check['applicable'],
            # NO URL HERE (AUDIT 27.78): this row is in the KYC queue, a list,
            # and in the detail; a link minted for every row was a link nobody
            # opened and nothing recorded. `viewable` says the console may ask
            # `admin_document_view` for one (pii.view at the driver's city);
            # `url_withheld` says why it may not.
            'viewable': bool(name) and documents_visible,
            'url_withheld': bool(name) and not documents_visible,
            'review_state': review.state if current else ('not_reviewed' if name else 'missing'),
            'review': ({
                'state': review.state, 'reason': review.reason,
                'reviewed_at': _iso(review.reviewed_at),
                'created_by': _staff(review.reviewed_by),
                'current': current,
            } if review else None),
        })
    return rows


#: 10 Nov: files reviewed one by one beyond the country's statutory documents.
EXTRA_DRIVER_FILES = {
    'profile_photo': ('photo_pending', 'Profile photo'), 'address_proof': ('address_proof_doc', 'Address proof'),
    'aadhaar': ('aadhaar_doc', 'Aadhaar'), 'pan': ('pan_doc', 'PAN card'),
    'police_verification': ('police_verification_doc', 'Police verification'),
}
EXTRA_VEHICLE_FILES = {f'vehicle_photo_{side}': (col, f'Vehicle photo ({side})')
                       for side, col in (('front', 'vehicle_pic'), ('back', 'photo_back'), ('left', 'photo_left'),
                                         ('right', 'photo_right'), ('interior', 'photo_interior'))}


def _extra_rows(driver, vehicle, documents_visible):
    """Rows for the 10 Nov items that have a file on record."""
    owner = vehicle if vehicle is not None else driver
    files = EXTRA_VEHICLE_FILES if vehicle is not None else EXTRA_DRIVER_FILES
    latest = {}
    for review in (DriverDocumentReview.objects.filter(driver=driver, vehicle=vehicle, document_key__in=list(files))
                   .select_related('reviewed_by').order_by('reviewed_at', 'id')):
        latest[review.document_key] = review
    rows = []
    for key, (column, label) in files.items():
        field = getattr(owner, column, None)
        name = getattr(field, 'name', '') if field else ''
        if not name:
            continue
        review = latest.get(key)
        current = review is not None and review.file_name == name
        rows.append({
            'key': key, 'label': label, 'description': '', 'owner': 'vehicle' if vehicle is not None else 'driver',
            'vehicle_id': vehicle.id if vehicle is not None else None, 'present': True, 'recordable': True,
            'viewable': documents_visible, 'url_withheld': not documents_visible,
            'review_state': review.state if current else 'not_reviewed',
            'review': ({'state': review.state, 'reason': review.reason, 'reviewed_at': _iso(review.reviewed_at),
                        'created_by': _staff(review.reviewed_by), 'current': current} if review else None),
        })
    return rows


def _documents_visible(user, driver):
    return granted(user, 'pii.view', node_of(driver))[0]


def documents_payload(user, driver):
    visible = _documents_visible(user, driver)
    rows = _document_rows(driver, None, visible) + _extra_rows(driver, None, visible)
    for vehicle in driver.vehicle_set.exclude(status='archived').order_by('id'):
        rows.extend(_document_rows(driver, vehicle, visible))
        rows.extend(_extra_rows(driver, vehicle, visible))
    return rows


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.read')])
def admin_document_view(request, driver_id, key):
    """GET /driver/admin/<id>/documents/<key>/view/?vehicle_id=N  Open one document.

    The only way an operator gets a document URL (AUDIT 27.78): the detail and
    the queue say what is on file and whether this operator may open it, and
    nothing more. Out of scope is 404, like every scoped read; in scope without
    `pii.view` AT THE DRIVER'S CITY is 403. The audit row is written first and
    carries no URL; if it cannot be written the document is not opened. The answer is the
    file's bytes (`document_access.file_response`), never a URL.
    """
    from . import document_access

    driver = scoped_or_none(request.user, for_kyc_view(request.user, Driver.objects.select_related(
        'user_id', 'home_city')), id=driver_id)
    if driver is None:
        return _not_found(driver_id)
    if not _documents_visible(request.user, driver):
        return error_response(
            code='PERMISSION_DENIED',
            message="You do not hold pii.view for this driver's city.",
            field='driver_id', issue='pii.view', status=status.HTTP_403_FORBIDDEN)
    field, vehicle = document_access.stored_document(
        driver, key, request.query_params.get('vehicle_id'))
    if field is None:
        return error_response(code='NOT_FOUND', message='No such document on file.',
                              field='key', issue=f'No {key} for driver {driver_id}',
                              status=status.HTTP_404_NOT_FOUND)
    if document_access.record_view(request, actor=request.user, driver=driver, key=key,
                                   vehicle=vehicle, via='console') is None:
        return error_response(code='AUDIT_UNAVAILABLE',
                              message='The document cannot be opened right now.',
                              field='general', issue='audit write failed',
                              status=status.HTTP_503_SERVICE_UNAVAILABLE)
    # The file itself, streamed (24 Dec, owner): the console never receives a storage link.
    response = document_access.file_response(field)
    if response is None:
        return error_response(code='DOCUMENT_UNAVAILABLE',
                              message='The document could not be opened.',
                              field='key', issue='file unreadable',
                              status=status.HTTP_503_SERVICE_UNAVAILABLE)
    return response


QUEUE_STAGES = ('review', 'signing_up')


def queue_response(request):
    """GET /driver/admin/kyc-queue/: drivers awaiting a review, oldest first.

    Round 14: `?stage=signing_up` lists the applications still in the app's setup (no licence yet,
    not rejected), same scope, each row with `steps` (n of 6 and the current step). The default
    `stage=review` is the work list it always was.
    """
    stage = (request.query_params.get('stage') or 'review').strip().lower()
    if stage not in QUEUE_STAGES:
        return BadInput('INVALID_FILTER', f'stage must be one of {", ".join(QUEUE_STAGES)}.', 'stage').response()
    try:
        queryset = for_kyc_view(request.user, scoped_to_request(
            request, Driver.objects.select_related(
                'user_id', 'home_city', 'active_vehicle',
                'active_vehicle__vehicle_type_id', 'kyc_reviewer')))
    except ScopeNotHeld as exc:
        return error_response(code='SCOPE_NOT_HELD', message=str(exc), field='scope',
                              issue='Requested scope is outside your assignments',
                              status=status.HTTP_403_FORBIDDEN)
    queryset = (annotate(queryset).filter(kyc_state_q('pending' if stage == 'signing_up' else 'in_review'))
                .exclude(active_suspension_q()).order_by('waiting_since', 'id'))
    # 25 Nov (owner): reviewers. ?reviewer=me | none | <id>
    who = (request.query_params.get('reviewer') or '').strip().lower()
    if who == 'me':
        queryset = queryset.filter(kyc_reviewer=request.user)
    elif who == 'none':
        queryset = queryset.filter(kyc_reviewer__isnull=True)
    elif who.isdigit():
        queryset = queryset.filter(kyc_reviewer_id=int(who))
    today = _today()
    now = timezone.now()

    def build(page):
        from .admin_views import _compliance_payload

        out, tzs = [], {}
        for driver in page:
            row = _row(driver, today, tzs)
            since = getattr(driver, 'waiting_since', None)
            row['waiting_seconds'] = int((now - since).total_seconds()) if since else None
            # 12 Nov: the city's review target (working days) and whether this driver is past it.
            from .review_target import due as _review_due
            due_at, days = _review_due(driver, since)
            row['review_target_days'] = days
            row['review_due_at'] = _iso(due_at)
            row['past_target'] = bool(due_at and due_at < now)
            row['checklist'] = _compliance_payload(driver)
            # 12 Nov: the shared checklist (requirements.py), as the driver and the approval see it.
            from . import requirements as _req
            data = _req.checklist(driver)
            row['requirements'] = _req.summary(driver, data)
            row['steps'] = _req.step_progress(driver, data)
            row['stage'] = stage
            row['documents'] = documents_payload(request.user, driver)
            rv = driver.kyc_reviewer
            row['reviewer'] = ({'id': rv.pk, 'name': rv.full_name or rv.email or 'Reviewer', 'me': rv.pk == request.user.pk}
                               if rv is not None else None)
            out.append(row)
        return out

    return _page(request, queryset, build)


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.read')])
def admin_kyc_queue(request):
    """GET /driver/admin/kyc-queue/  The KYC Verifier's work list (scoped)."""
    return queue_response(request)


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.kyc')])
def admin_kyc_assign(request):
    """POST /driver/admin/kyc-queue/assign/  {driver_ids: [..], reviewer: <id> | "me" | "none"}

    25 Nov (owner): bulk-assign reviewers. Every driver must be in the caller's scope with
    driver.kyc, and the reviewer must hold driver.kyc where each driver is. One audit row each."""
    from django.contrib.auth import get_user_model

    from servers.approvals.scope import may_act

    ids = request.data.get('driver_ids') or []
    if not isinstance(ids, list) or not ids or len(ids) > 200 or not all(str(i).isdigit() for i in ids):
        return BadInput('INVALID_IDS', 'Give between 1 and 200 driver ids.', 'driver_ids').response()
    target = str(request.data.get('reviewer') or '').strip().lower()
    reviewer = None
    if target == 'me':
        reviewer = request.user
    elif target.isdigit():
        reviewer = get_user_model().objects.filter(pk=int(target), is_active=True).first()
        if reviewer is None:
            return BadInput('NO_REVIEWER', 'No such reviewer.', 'reviewer').response()
    elif target != 'none':
        return BadInput('INVALID_REVIEWER', 'reviewer is a person, me or none.', 'reviewer').response()
    from servers.admin_access.scoping import scoped

    drivers = list(scoped(request.user, Driver.objects.select_related('home_city')).filter(pk__in=[int(i) for i in ids]))
    if len(drivers) != len(set(ids)):
        return BadInput('NOT_FOUND', 'Some of those drivers are not in your scope.', 'driver_ids').response()
    for d in drivers:
        if not may_act(request.user, 'driver.kyc', d.home_city):
            return BadInput('PERMISSION_DENIED', 'You do not review documents for all of those drivers.',
                            'driver_ids').response()
        if reviewer is not None and not may_act(reviewer, 'driver.kyc', d.home_city):
            return BadInput('REVIEWER_NOT_ALLOWED', 'That person does not review documents where some of '
                            'these drivers are.', 'reviewer').response()
    changed = 0
    with transaction.atomic():
        for d in drivers:
            before = d.kyc_reviewer_id
            new = reviewer.pk if reviewer is not None else None
            if before == new:
                continue
            Driver.objects.filter(pk=d.pk).update(kyc_reviewer_id=new)
            changed += 1
            record_admin_action(request, action='driver_kyc_reviewer_assigned', target_type=TARGET, target_id=d.pk,
                                before={'kyc_reviewer': before}, after={'kyc_reviewer': new},
                                reason='KYC reviewer assigned')
    return success_response({'assigned': changed, 'reviewer': reviewer.pk if reviewer else None}, status.HTTP_200_OK)



# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------

def approval_blockers(driver):
    """Why `approve` would refuse right now: [] when it would succeed."""
    from .serializers import KYCApprovalSerializer

    blockers = []
    if DriverSuspension.objects.filter(driver=driver, lifted_at__isnull=True).exists():
        blockers.append({'code': 'DRIVER_SUSPENDED',
                         'message': 'Suspended: reinstate before approving.'})
    rejected = rejected_documents(driver)
    if rejected:
        blockers.append({'code': 'DOCUMENTS_REJECTED',
                         'message': 'Rejected: ' + ', '.join(r['label'] for r in rejected)})
    vehicle = driver.active_vehicle
    missing = (compliance.missing_documents(vehicle, driver) if vehicle
               else [k for k, c in compliance.evaluate_driver(driver).items()
                     if not (c['present'] and c['applicable'])])
    if missing:
        blockers.append({'code': 'DOCUMENTS_MISSING',
                         'message': 'Missing: ' + ', '.join(
                             compliance.document_label(k) for k in missing)})
    from . import requirements
    unmet = requirements.blocking_unmet(driver)
    if unmet:
        blockers.append({'code': 'REQUIREMENTS_MISSING', 'message': 'Not done: ' + ', '.join(unmet)})
    undated = requirements.missing_expiry(driver)
    if undated:
        blockers.append({'code': 'EXPIRY_REQUIRED', 'message': 'Expiry date needed: ' + ', '.join(undated)})
    serializer = KYCApprovalSerializer(driver, data={'approved': True}, partial=True)
    if not serializer.is_valid():
        for field, errors in serializer.errors.items():
            for error in (errors if isinstance(errors, list) else [errors]):
                blockers.append({'code': 'KYC_GATE', 'field': field, 'message': str(error)})
    return blockers


def rejected_documents(driver):
    """Documents whose current file was rejected (latest review per document)."""
    out = []
    for row in documents_payload_raw(driver):
        if row['review_state'] == DriverDocumentReview.REJECTED:
            out.append(row)
    return out


def documents_payload_raw(driver):
    rows = _document_rows(driver, None, False) + _extra_rows(driver, None, False)
    for vehicle in driver.vehicle_set.exclude(status='archived').order_by('id'):
        rows.extend(_document_rows(driver, vehicle, False))
        rows.extend(_extra_rows(driver, vehicle, False))
    return rows


def _audit_rows(driver, actions=None):
    from servers.admin_audit.models import AdminAuditLog

    rows = AdminAuditLog.objects.filter(target_type=TARGET, target_id=str(driver.id))
    if actions:
        rows = rows.filter(action__in=actions)
    return [{
        'id': row.id, 'action': row.action, 'created_at': _iso(row.created_at),
        'reason': row.reason, 'after': row.after if actions else None,
        'created_by': {'id': row.actor_id, 'label': row.actor_label, 'role': row.actor_role},
    } for row in rows.order_by('-created_at', '-id')[:100]]


def _ratings(driver):
    from servers.ride.models import Rating

    given = Rating.objects.filter(trip_id__driver_id=driver).exclude(rater_id=driver.user_id)
    agg = given.aggregate(avg=Avg('score'), count=Count('id'))
    distribution = {str(i): 0 for i in range(1, 6)}
    for row in given.values('score').annotate(n=Count('id')):
        if 1 <= (row['score'] or 0) <= 5:
            distribution[str(row['score'])] = row['n']
    from .ratings import summary
    s = summary(driver)
    return {
        'average': str(driver.ratings),
        'computed_average': (round(float(agg['avg']), 2) if agg['avg'] is not None else None),
        'count': s['count'],
        'low': s['low'],
        'distribution': distribution,
    }


def _counts(driver):
    from servers.sos.models import SOSEvent
    from servers.support.models import SupportTicket

    sos = SOSEvent.objects.filter(Q(user=driver.user_id) | Q(trip__driver_id=driver))
    tickets = SupportTicket.objects.filter(
        Q(user_id=driver.user_id) | Q(trip_id__driver_id=driver))
    return {
        'sos_total': sos.count(),
        'sos_open': sos.filter(status__in=('open', 'acknowledged')).count(),
        'tickets_total': tickets.count(),
        'tickets_open': tickets.exclude(status='CLOSED').count(),
    }


def _suspension(driver):
    row = (DriverSuspension.objects.filter(driver=driver, lifted_at__isnull=True)
           .select_related('created_by').first())
    if row is None:
        return {'active': False}
    return {'active': True, 'id': row.id, 'reason_code': row.reason_code,
            'reason_label': dict(DriverSuspension.REASON_CHOICES).get(row.reason_code),
            'note': row.note, 'created_at': _iso(row.created_at),
            'created_by': _staff(row.created_by),
            'permanent': row.reason_code == 'deactivated'}


def allowed_actions(user, driver, blockers=None):
    """What this caller may do to this driver, so the console shows only that."""
    node = node_of(driver)

    def holds(permission):
        return granted(user, permission, node)[0]

    may_kyc, may_write = holds('driver.kyc'), holds('driver.write')
    suspended = DriverSuspension.objects.filter(driver=driver, lifted_at__isnull=True).first()
    if blockers is None:
        blockers = approval_blockers(driver)
    return {
        'review_documents': may_kyc,
        'approve': (may_kyc or may_write) and not driver.approved,
        'approve_blocked': bool(blockers),
        'suspend': may_write and suspended is None,
        'reinstate': may_write and suspended is not None
        and suspended.reason_code != 'deactivated',
        'note': may_kyc or may_write,
        'vehicles': may_write,
        'deactivate': holds('driver.deactivate') and driver.user_id.is_active,
        'reveal': holds('pii.view'),
        'suspend_reasons': SUSPEND_REASONS,
    }


def _requirements_summary(driver):
    from . import requirements
    from .models import DriverBankAccount

    c = requirements.checklist(driver)
    bank = DriverBankAccount.objects.filter(driver=driver).first()
    return {'done': c['done'], 'total': c['total'], 'blocking': c['blocking'],
            # 12 Nov: the badge reads these, so the console and the driver's pages agree.
            'summary': requirements.summary(driver, c),
            'items': [{k: i[k] for k in ('key', 'label', 'status', 'reason', 'blocks_online', 'need', 'expires')}
                      for i in c['items']],
            'name_pending': driver.name_pending or None,
            'bank': ({'bank_name': bank.bank_name, 'account_last4': (bank.account_number or '')[-4:],
                      'ifsc': bank.ifsc_code, 'holder_name': bank.holder_name,
                      'verification_status': bank.verification_status} if bank else None),
            # 2 Dec review: the console shows the same payout step the driver sees.
            'payout_setup': _payout_setup(driver),
            'police_verification_status': driver.police_verification_status,
            'background_check_status': driver.background_check_status}


def _payout_setup(driver):
    from . import payout_setup, requirements

    return payout_setup.setup(driver, requirements.for_driver(driver)['country'])


def _verification(driver):
    from . import verification
    return verification.latest(driver)


def detail_extras(request, driver):
    """The sections the Drivers module adds to the full detail payload."""
    from servers.approvals.models import ApprovalRequest

    blockers = approval_blockers(driver)
    return {
        'home_city': _city(driver),
        'kyc_state': kyc_state(driver),
        'documents_expired': documents_expired(driver),
        'joined_at': _iso(getattr(driver.user_id, 'created_at', None)),
        'documents': documents_payload(request.user, driver),
        # Additive (MVAG 2025): insurance and training against the market's values.
        'mvag_records': _records_status(driver),
        # 10 Nov: the market's checklist, a name change waiting, the bank account's check.
        'requirements': _requirements_summary(driver),
        # 12 Nov: automated checks (licence, RC, Aadhaar, name, face, police) via verification.py.
        'verification': _verification(driver),
        'approval_blockers': blockers,
        'ratings_summary': _ratings(driver),
        'counts': _counts(driver),
        'suspension': _suspension(driver),
        'status_history': _audit_rows(driver, STATUS_ACTIONS),
        'notes': [
            {'id': n.id, 'body': n.body, 'created_at': _iso(n.created_at),
             'created_by': _staff(n.author)}
            for n in DriverNote.objects.filter(driver=driver).select_related('author')
            .order_by('-created_at')
        ],
        'approval_requests': [
            {'id': r.id, 'action_key': r.action_key, 'status': r.status,
             'requested_at': _iso(r.requested_at)}
            for r in ApprovalRequest.objects.filter(target_type=TARGET, target_id=str(driver.id))
            .order_by('-id')[:20]
        ],
        'audit_trail': _audit_rows(driver),
        'actions': allowed_actions(request.user, driver, blockers),
    }


# ---------------------------------------------------------------------------
# Write plumbing
# ---------------------------------------------------------------------------

def _not_found(driver_id):
    return error_response(code='NOT_FOUND', message='Driver not found.', field='driver_id',
                          issue=f'No driver {driver_id}', status=status.HTTP_404_NOT_FOUND)


def _conflict(code, message, field='general'):
    return error_response(code=code, message=message, field=field, issue=message,
                          status=status.HTTP_409_CONFLICT)


def _driver_for_write(request, driver_id, *permissions):
    """(driver, None) or (None, error response).

    Out of scope, or an approved driver to a KYC-only caller, is NOT_FOUND;
    in view but without any of `permissions` at the driver's city is 403.
    """
    driver = scoped_or_none(request.user, for_kyc_view(request.user, Driver.objects.select_related(
        'user_id', 'home_city', 'active_vehicle')), id=driver_id)
    if driver is None:
        return None, _not_found(driver_id)
    node = node_of(driver)
    if not any(granted(request.user, p, node)[0] for p in permissions):
        return None, error_response(
            code='PERMISSION_DENIED',
            message=f'You do not hold {" or ".join(permissions)} for this driver\'s city.',
            field='driver_id', issue=permissions[0], status=status.HTTP_403_FORBIDDEN)
    return driver, None


def _locked(driver_id):
    return Driver.objects.select_for_update().select_related('user_id').get(pk=driver_id)


def _snapshot(driver):
    return {'approved': driver.approved, 'status': driver.status,
            'doc_status': driver.doc_status}


def _take_off_the_road(driver_id):
    """Drop the driver from the dispatch geo index, as going offline does.

    The database gate (approved=False) is what refuses them; this only stops
    offers being computed for a socket that is still open. Best effort: Redis
    being down must not undo a suspension.
    """
    def drop():
        try:
            from servers.redis_client import remove_driver
            remove_driver(driver_id)
        except Exception:  # noqa: BLE001
            logger.warning('suspend: could not drop driver %s from the geo index', driver_id)
        # Close any open driver socket (consumer `driver_suspended` -> 4004).
        # Without this the socket's next ping would re-index the driver.
        try:
            from asgiref.sync import async_to_sync
            from channels.layers import get_channel_layer
            layer = get_channel_layer()
            if layer is not None:
                async_to_sync(layer.group_send)(
                    f'driver_{driver_id}', {'type': 'driver_suspended'})
        except Exception:  # noqa: BLE001
            logger.warning('suspend: could not signal driver %s sockets', driver_id)
    transaction.on_commit(drop)


def _sync_driver_doc_state(driver):
    """Write the per-document outcome where the driver app reads it.

    `doc_status` / `doc_rejection_reason` are the driver's view: any rejected
    current document makes the driver `rejected` with every reason listed; a
    driver with none left is back to `pending` (approval is a separate step).
    """
    rejected = rejected_documents(driver)
    fields = {}
    if rejected:
        reason = '; '.join(f"{r['label']}: {r['review']['reason']}" for r in rejected)
        fields = {'doc_status': 'rejected', 'doc_rejection_reason': reason}
    elif driver.doc_status == 'rejected':
        fields = {'doc_status': 'pending', 'doc_rejection_reason': ''}
    if fields and any(getattr(driver, k) != v for k, v in fields.items()):
        for key, value in fields.items():
            setattr(driver, key, value)
        driver.doc_status_updated_at = timezone.now()
        driver.save(update_fields=[*fields, 'doc_status_updated_at'])


# ---------------------------------------------------------------------------
# Per-document review
# ---------------------------------------------------------------------------

def _document_target(driver, data):
    """(owner, column, label, vehicle) for the document named in `data`."""
    key = _text(data, 'document_key', required=True, limit=32)
    if key in compliance.DRIVER_DOCUMENT_COLUMNS:
        return driver, compliance.DRIVER_DOCUMENT_COLUMNS[key], key, None
    if key in EXTRA_DRIVER_FILES:
        return driver, EXTRA_DRIVER_FILES[key][0], key, None
    if key in EXTRA_VEHICLE_FILES:
        raw = data.get('vehicle_id')
        vehicle_id = _int(raw, 'vehicle_id') if raw not in (None, '') else driver.active_vehicle_id
        vehicle = Vehicle.objects.filter(id=vehicle_id, driver_id=driver).first() if vehicle_id else None
        if vehicle is None:
            raise BadInput('VEHICLE_REQUIRED', 'vehicle_id must name one of this driver\'s vehicles.', 'vehicle_id')
        return vehicle, EXTRA_VEHICLE_FILES[key][0], key, vehicle
    if key not in compliance.VEHICLE_DOCUMENT_COLUMNS:
        raise BadInput('INVALID_DOCUMENT', f'Unknown document {key!r}.', 'document_key')
    raw = data.get('vehicle_id')
    vehicle_id = _int(raw, 'vehicle_id') if raw not in (None, '') else driver.active_vehicle_id
    vehicle = Vehicle.objects.filter(id=vehicle_id, driver_id=driver).first() if vehicle_id else None
    if vehicle is None:
        raise BadInput('VEHICLE_REQUIRED', 'vehicle_id must name one of this driver\'s vehicles.',
                       'vehicle_id')
    return vehicle, compliance.VEHICLE_DOCUMENT_COLUMNS[key], key, vehicle


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.kyc')])
def admin_review_document(request, driver_id):
    """POST /driver/admin/<id>/documents/review/
    {document_key, vehicle_id?, decision: approve|reject, reason (required on reject)}

    The reason is what the driver reads. Repeating the same decision on the
    same file is a no-op (200, no audit row).
    """
    driver, refusal = _driver_for_write(request, driver_id, 'driver.kyc')
    if refusal:
        return refusal
    if (request.data or {}).get('document_key') in ('legal_name', 'payout_method'):
        return _review_detail(request, driver)
    try:
        owner, column, key, vehicle = _document_target(driver, request.data)
        decision = _text(request.data, 'decision', required=True, limit=10)
        if decision not in ('approve', 'reject'):
            raise BadInput('INVALID_DECISION', 'decision must be approve or reject.', 'decision')
        reason = _text(request.data, 'reason', required=decision == 'reject', limit=REASON_LIMIT)
    except BadInput as exc:
        return exc.response()
    state = DriverDocumentReview.APPROVED if decision == 'approve' else DriverDocumentReview.REJECTED
    if decision == 'approve':
        reason = ''
    if not _has_file(owner, column):
        return _conflict('DOCUMENT_MISSING', 'There is no file on record to review.',
                         'document_key')
    # A dated paper (insurance, permit, fitness, PUC) is approved only with its expiry date (11 Nov):
    # the reviewer may enter it here, read from the document; it must be in the future.
    from . import requirements
    expiry_field = requirements.EXPIRY_FOR.get(key) if vehicle is not None else None
    if decision == 'approve' and expiry_field:
        typed = (request.data or {}).get('expiry')
        if typed:
            try:
                typed = date.fromisoformat(str(typed)[:10])
            except ValueError:
                return error_response(code='INVALID_DATE', message='Use the date as YYYY-MM-DD.', field='expiry',
                                      issue='expiry', status=status.HTTP_400_BAD_REQUEST)
            if typed <= timezone.localdate():
                return error_response(code='EXPIRED', message='That date has passed: ask the driver for the renewed one.',
                                      field='expiry', issue='expiry', status=status.HTTP_400_BAD_REQUEST)
        if not typed and not getattr(vehicle, expiry_field, None):
            return error_response(
                code='EXPIRY_REQUIRED',
                message=f'Enter the {compliance.document_label(key).lower()} expiry date before approving it.',
                field='expiry', issue='expiry', status=status.HTTP_400_BAD_REQUEST)
        if typed:
            setattr(vehicle, expiry_field, typed)
            vehicle.save(update_fields=[expiry_field])
    file_name = getattr(owner, column).name

    with transaction.atomic():
        driver = _locked(driver.id)
        latest = (DriverDocumentReview.objects.filter(driver=driver, vehicle=vehicle,
                                                      document_key=key)
                  .order_by('-reviewed_at', '-id').first())
        if (latest is not None and latest.file_name == file_name and latest.state == state
                and latest.reason == reason):
            return success_response({'driver_id': driver.id, 'review_id': latest.id,
                                     'state': state, 'created': False}, status.HTTP_200_OK)
        before = _snapshot(driver)
        review = DriverDocumentReview.objects.create(
            driver=driver, vehicle=vehicle, document_key=key, file_name=file_name,
            state=state, reason=reason, reviewed_by=request.user)
        if state == DriverDocumentReview.APPROVED:
            from . import requirements
            requirements.on_file_approved(driver, key)
        _sync_driver_doc_state(driver)
        record_admin_action(
            request, action='driver_document_reviewed', target_type=TARGET,
            target_id=driver.id, before={**before, 'document_review': latest.state if latest else None},
            after={**_snapshot(driver), 'document_key': key, 'vehicle_id': getattr(vehicle, 'id', None),
                   'state': state, 'review_id': review.id},
            reason=reason or f'{compliance.document_label(key)} approved')
    return success_response({'driver_id': driver.id, 'review_id': review.id, 'state': state,
                             'doc_status': driver.doc_status, 'created': True},
                            status.HTTP_201_CREATED)


def _review_detail(request, driver):
    """Approve or reject a changed legal name, or an India bank account an operator checked by hand
    (10 Nov). Audited like a document review."""
    from .models import DriverBankAccount

    try:
        key = _text(request.data, 'document_key', required=True, limit=32)
        decision = _text(request.data, 'decision', required=True, limit=10)
        if decision not in ('approve', 'reject'):
            raise BadInput('INVALID_DECISION', 'decision must be approve or reject.', 'decision')
        reason = _text(request.data, 'reason', required=decision == 'reject', limit=REASON_LIMIT)
    except BadInput as exc:
        return exc.response()
    with transaction.atomic():
        driver = _locked(driver.id)
        before = _snapshot(driver)
        if key == 'legal_name':
            if not driver.name_pending:
                return _conflict('NOTHING_TO_REVIEW', 'There is no name change waiting.', 'document_key')
            pending = driver.name_pending
            if decision == 'approve':
                from . import requirements
                requirements.approve_name(driver)
            else:
                driver.name_pending = ''
                driver.save(update_fields=['name_pending'])
            DriverDocumentReview.objects.create(
                driver=driver, document_key=key, file_name=pending[:512],
                state='approved' if decision == 'approve' else 'rejected', reason=reason or '',
                reviewed_by=request.user)
        else:
            bank = DriverBankAccount.objects.filter(driver=driver).first()
            if bank is None:
                return _conflict('NOTHING_TO_REVIEW', 'There is no bank account on record.', 'document_key')
            bank.verification_status = 'verified' if decision == 'approve' else 'failed'
            bank.save(update_fields=['verification_status', 'account_fingerprint'])
        record_admin_action(request, action='driver_document_reviewed', target_type=TARGET,
                            target_id=driver.id, before=before,
                            after={**_snapshot(driver), 'document_key': key, 'state': decision},
                            reason=reason or f'{key} approved')
    return success_response({'driver_id': driver.id, 'document_key': key, 'state': decision},
                            status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Approve
# ---------------------------------------------------------------------------

@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.read')])
def admin_approve_driver(request, driver_id):
    """POST /driver/admin/<id>/approve/  {note?}

    `driver.kyc` or `driver.write` at the driver's city. Refused while
    suspended, while a document is rejected, while the country's checklist
    is incomplete, and by `KYCApprovalSerializer` (name, licence, vehicle).
    Approving an approved driver is a no-op.
    """
    driver, refusal = _driver_for_write(request, driver_id, 'driver.kyc', 'driver.write')
    if refusal:
        return refusal
    try:
        note = _text(request.data, 'note', limit=2000)
    except BadInput as exc:
        return exc.response()
    from .serializers import KYCApprovalSerializer

    with transaction.atomic():
        driver = _locked(driver.id)
        if driver.approved and driver.doc_status == 'approved':
            return success_response({'driver_id': driver.id, 'approved': True,
                                     'changed': False}, status.HTTP_200_OK)
        blockers = approval_blockers(driver)
        hard = [b for b in blockers if b['code'] != 'KYC_GATE']
        if hard:
            code = hard[0]['code']
            return error_response(
                code=code, message=hard[0]['message'], field='general',
                issue='; '.join(b['message'] for b in blockers),
                status=status.HTTP_409_CONFLICT if code == 'DRIVER_SUSPENDED'
                else status.HTTP_400_BAD_REQUEST)
        serializer = KYCApprovalSerializer(driver, data={'approved': True}, partial=True)
        if not serializer.is_valid():
            return error_response(
                code='VALIDATION_ERROR', message='The driver cannot be approved yet.',
                field=list(serializer.errors.keys())[0], issue=str(serializer.errors),
                status=status.HTTP_400_BAD_REQUEST)
        before = _snapshot(driver)
        serializer.save()
        # The reviewer approved what they saw: files nobody decided on separately, and the name.
        from . import requirements
        requirements.approve_reviewed_files(driver, request.user)
        requirements.approve_name(driver)
        driver.doc_status = 'approved'
        driver.doc_rejection_reason = ''
        driver.doc_status_updated_at = timezone.now()
        driver.save(update_fields=['doc_status', 'doc_rejection_reason', 'doc_status_updated_at'])
        record_admin_action(request, action='driver_approved', target_type=TARGET,
                            target_id=driver.id, before=before, after=_snapshot(driver),
                            reason=note or 'KYC approved')
        from .kyc_emails import send_kyc_decision
        send_kyc_decision(driver)
    return success_response({'driver_id': driver.id, 'approved': True, 'changed': True},
                            status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Suspend / reinstate
# ---------------------------------------------------------------------------

def operator_suspend(driver_id, *, reason_code, note='', actor=None, http_request=None):
    """Suspend one driver. Returns (outcome, suspension):
    'suspended' | 'already_suspended' | 'not_found'."""
    with transaction.atomic():
        try:
            driver = _locked(driver_id)
        except Driver.DoesNotExist:
            return 'not_found', None
        existing = DriverSuspension.objects.filter(driver=driver, lifted_at__isnull=True).first()
        if existing is not None:
            return 'already_suspended', existing
        before = _snapshot(driver)
        try:
            with transaction.atomic():
                row = DriverSuspension.objects.create(
                    driver=driver, reason_code=reason_code, note=note,
                    previous_approved=driver.approved, created_by=actor)
        except IntegrityError:
            return 'already_suspended', DriverSuspension.objects.filter(
                driver=driver, lifted_at__isnull=True).first()
        driver.approved = False
        driver.status = 'blocked'
        driver.save(update_fields=['approved', 'status'])
        _take_off_the_road(driver.id)
        record_admin_action(http_request, action='driver_suspended', target_type=TARGET,
                            target_id=driver.id, before=before,
                            after={**_snapshot(driver), 'suspension_id': row.id,
                                   'reason_code': reason_code},
                            reason=note or SUSPEND_REASONS.get(reason_code, reason_code))
    return 'suspended', row


def operator_reinstate(driver_id, *, note='', actor=None, http_request=None):
    """Lift a suspension. Returns (outcome, details):
    'reinstated' | 'not_suspended' | 'permanent' | 'not_found'.

    Approval comes back only if the driver was approved before AND still
    passes the KYC gate today; otherwise they return to the KYC queue.
    """
    from .serializers import KYCApprovalSerializer

    with transaction.atomic():
        try:
            driver = _locked(driver_id)
        except Driver.DoesNotExist:
            return 'not_found', None
        row = (DriverSuspension.objects.select_for_update()
               .filter(driver=driver, lifted_at__isnull=True).first())
        if row is None:
            return 'not_suspended', {'approved': driver.approved}
        if row.reason_code == 'deactivated':
            return 'permanent', {'approved': driver.approved}
        before = _snapshot(driver)
        row.lifted_at, row.lifted_by, row.lift_note = timezone.now(), actor, note
        row.save(update_fields=['lifted_at', 'lifted_by', 'lift_note'])
        restored = False
        if row.previous_approved:
            restored = KYCApprovalSerializer(driver, data={'approved': True},
                                             partial=True).is_valid()
        driver.approved = restored
        driver.status = 'off'
        driver.save(update_fields=['approved', 'status'])
        record_admin_action(http_request, action='driver_reinstated', target_type=TARGET,
                            target_id=driver.id, before=before,
                            after={**_snapshot(driver), 'suspension_id': row.id,
                                   'approval_restored': restored},
                            reason=note or 'reinstated')
    return 'reinstated', {'approved': restored, 'back_to_review': row.previous_approved
                          and not restored}


def _suspend_params(data):
    reason_code = _text(data, 'reason_code', required=True, limit=32)
    if reason_code not in SUSPEND_REASONS:
        raise BadInput('INVALID_REASON',
                       f'reason_code must be one of {", ".join(SUSPEND_REASONS)}.', 'reason_code')
    note = _text(data, 'note', required=reason_code == 'other', limit=2000)
    return reason_code, note


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.write')])
def admin_suspend_driver(request, driver_id):
    """POST /driver/admin/<id>/suspend/  {reason_code, note}"""
    driver, refusal = _driver_for_write(request, driver_id, 'driver.write')
    if refusal:
        return refusal
    try:
        reason_code, note = _suspend_params(request.data)
    except BadInput as exc:
        return exc.response()
    outcome, row = operator_suspend(driver.id, reason_code=reason_code, note=note,
                                    actor=request.user, http_request=request)
    return success_response(
        {'driver_id': driver.id, 'suspension_id': row.id, 'reason_code': row.reason_code,
         'created': outcome == 'suspended'},
        status.HTTP_201_CREATED if outcome == 'suspended' else status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.write')])
def admin_reinstate_driver(request, driver_id):
    """POST /driver/admin/<id>/reinstate/  {note}"""
    driver, refusal = _driver_for_write(request, driver_id, 'driver.write')
    if refusal:
        return refusal
    try:
        note = _text(request.data, 'note', required=True, limit=2000)
    except BadInput as exc:
        return exc.response()
    outcome, details = operator_reinstate(driver.id, note=note, actor=request.user,
                                          http_request=request)
    if outcome == 'permanent':
        return _conflict('DEACTIVATED', 'This driver was permanently deactivated.')
    return success_response({'driver_id': driver.id, 'changed': outcome == 'reinstated',
                             **(details or {})}, status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Note
# ---------------------------------------------------------------------------

@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.read')])
def admin_note_driver(request, driver_id):
    """POST /driver/admin/<id>/note/  {body, idempotency_key?}  Internal only.
    `driver.kyc` or `driver.write` at the driver's city."""
    driver, refusal = _driver_for_write(request, driver_id, 'driver.kyc', 'driver.write')
    if refusal:
        return refusal
    try:
        body = _text(request.data, 'body', required=True, limit=5000)
        key = _idempotency_key(request, required=False)
    except BadInput as exc:
        return exc.response()
    scoped_key = f'driver_note:{driver.id}:{key}' if key else None
    existing = DriverNote.objects.filter(idempotency_key=scoped_key).first() if scoped_key else None
    if existing is None:
        try:
            with transaction.atomic():
                note = DriverNote.objects.create(driver=driver, body=body, author=request.user,
                                                 idempotency_key=scoped_key)
        except IntegrityError:
            existing = DriverNote.objects.filter(idempotency_key=scoped_key).first()
    if existing is not None:
        return success_response({'driver_id': driver.id, 'note_id': existing.id,
                                 'created': False}, status.HTTP_200_OK)
    record_admin_action(request, action='driver_note_added', target_type=TARGET,
                        target_id=driver.id, after={'note_id': note.id, 'body': body},
                        reason='internal note')
    return success_response({'driver_id': driver.id, 'note_id': note.id, 'created': True},
                            status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# Vehicles
# ---------------------------------------------------------------------------

def _make_room_to_activate(driver, vehicle):
    """12 Nov: a plate is on one active vehicle anywhere, and a driver has one active vehicle.
    False when the plate is on another driver's active vehicle; otherwise takes this driver's other
    active vehicle off the road (inactive) and returns True. `driver` is already in scope."""
    from .plates import normalise_plate, normalised_plate_expression

    if (Vehicle.objects.annotate(_plate=normalised_plate_expression())
            .filter(_plate=normalise_plate(vehicle.vehicle_number), status='active')
            .exclude(driver_id=driver).exists()):
        return False
    Vehicle.objects.filter(driver_id=driver, status='active').exclude(pk=vehicle.pk).update(status='inactive')
    return True


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.write')])
def admin_add_vehicle(request, driver_id):
    """POST /driver/admin/<id>/vehicles/add/  {vehicle_type, vehicle_number, brand?, model?, color?, year?, note}

    25 Nov (owner): staff add a vehicle a driver told them about. It is added INACTIVE, beside the
    driver's current one: the driver uploads its papers in the app, and staff activate it after
    review (vehicles/<id>/status/). The same identity rules as the driver's own form."""
    from .models import VehicleType
    from .vehicle_rules import VehicleProblem, apply_identity

    driver, refusal = _driver_for_write(request, driver_id, 'driver.write')
    if refusal:
        return refusal
    try:
        vtype = _text(request.data, 'vehicle_type', required=True, limit=20)
        number = _text(request.data, 'vehicle_number', required=True, limit=20)
        note = _text(request.data, 'note', limit=2000)
        if len(note) < 5:
            raise BadInput('NOTE_REQUIRED', 'Say why you are adding it (at least 5 characters).', 'note')
    except BadInput as exc:
        return exc.response()
    vt = VehicleType.objects.filter(type=vtype).first()
    if vt is None:
        return BadInput('INVALID_VEHICLE_TYPE', 'That is not a vehicle class.', 'vehicle_type').response()
    vehicle = Vehicle(driver_id=driver, vehicle_type_id=vt, vehicle_number=number, status='inactive',
                      brand=_text(request.data, 'brand', limit=64), model=_text(request.data, 'model', limit=64),
                      color=_text(request.data, 'color', limit=32), capacity=1)
    try:
        apply_identity(driver, vehicle, request.data, vt.type)
        vehicle.full_clean(validate_constraints=False)
    except VehicleProblem as exc:
        return error_response(code=exc.code, message=exc.message, field=exc.field, issue=exc.message,
                              status=status.HTTP_400_BAD_REQUEST)
    except ValidationError as exc:
        return error_response(code='VALIDATION_ERROR', message='Check the vehicle details.', field='vehicle',
                              issue=str(getattr(exc, 'message_dict', exc.messages)),
                              status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        vehicle.save()
        record_admin_action(request, action='driver_vehicle_added', target_type=TARGET, target_id=driver.id,
                            after={'vehicle_id': vehicle.id, 'vehicle_type': vt.type, 'status': 'inactive'},
                            reason=note)
    return success_response({'driver_id': driver.id, 'vehicle_id': vehicle.id, 'status': vehicle.status},
                            status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.write')])
def admin_vehicle_status(request, driver_id, vehicle_id):
    """POST /driver/admin/<id>/vehicles/<vehicle_id>/status/  {status: active|inactive, note}

    Deactivating the driver's active vehicle also clears it as active, so
    the accept path's "no active vehicle" check refuses rides on it.
    """
    driver, refusal = _driver_for_write(request, driver_id, 'driver.write')
    if refusal:
        return refusal
    try:
        wanted = _text(request.data, 'status', required=True, limit=16)
        if wanted not in ('active', 'inactive'):
            raise BadInput('INVALID_STATUS', 'status must be active or inactive.', 'status')
        note = _text(request.data, 'note', limit=2000)
    except BadInput as exc:
        return exc.response()
    with transaction.atomic():
        driver = _locked(driver.id)
        vehicle = Vehicle.objects.select_for_update().filter(id=vehicle_id,
                                                             driver_id=driver).first()
        if vehicle is None:
            return error_response(code='NOT_FOUND', message='Vehicle not found.',
                                  field='vehicle_id', issue=f'No vehicle {vehicle_id}',
                                  status=status.HTTP_404_NOT_FOUND)
        if vehicle.status == wanted:
            return success_response({'driver_id': driver.id, 'vehicle_id': vehicle.id,
                                     'status': wanted, 'changed': False}, status.HTTP_200_OK)
        before = {'vehicle_status': vehicle.status, 'active_vehicle_id': driver.active_vehicle_id}
        if wanted == 'active':
            from servers.fleet.rules import FleetRefusal, refuse_own_car
            try:
                refuse_own_car(driver)
            except FleetRefusal as exc:
                return error_response(code=exc.code, message=exc.message, field='status', issue=exc.message,
                                      status=exc.status)
        if wanted == 'active' and not _make_room_to_activate(driver, vehicle):
            return error_response(code='PLATE_TAKEN',
                                  message="That number plate is on another driver's active vehicle.",
                                  field='vehicle_number', issue='plate on another active vehicle',
                                  status=status.HTTP_409_CONFLICT)
        vehicle.status = wanted
        vehicle.save(update_fields=['status'])
        if wanted == 'inactive' and driver.active_vehicle_id == vehicle.id:
            driver.active_vehicle = None
            driver.save(update_fields=['active_vehicle'])
        elif wanted == 'active' and driver.active_vehicle_id != vehicle.id:
            driver.active_vehicle = vehicle
            driver.save(update_fields=['active_vehicle'])
        record_admin_action(
            request, action='driver_vehicle_activated' if wanted == 'active'
            else 'driver_vehicle_deactivated', target_type=TARGET, target_id=driver.id,
            before={**before, 'vehicle_id': vehicle.id},
            after={'vehicle_id': vehicle.id, 'vehicle_status': wanted,
                   'active_vehicle_id': driver.active_vehicle_id},
            reason=note or f'vehicle {wanted}')

    def forget():
        try:
            from servers.redis_client import invalidate_driver_vehicle_type
            invalidate_driver_vehicle_type(driver.id)
        except Exception:  # noqa: BLE001
            logger.warning('vehicle status: could not refresh vehicle type cache %s', driver.id)
    transaction.on_commit(forget)
    return success_response({'driver_id': driver.id, 'vehicle_id': vehicle.id, 'status': wanted,
                             'active_vehicle_id': driver.active_vehicle_id, 'changed': True},
                            status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Permanent deactivation (replaces the hard delete)
# ---------------------------------------------------------------------------

def execute_deactivate(request_row):
    """Executor for `driver.deactivate`: suspend for good and lock the account.

    Keeps every row (trips, earnings, payouts and the audit trail all point
    at the driver), unlike the `driver.delete()` it replaces.
    """
    from django.contrib.auth import get_user_model

    payload = request_row.payload or {}
    driver_id = payload.get('driver_id')
    maker = get_user_model().objects.filter(pk=request_row.maker_id).first()
    with transaction.atomic():
        driver = Driver.objects.select_for_update().select_related('user_id').filter(
            pk=driver_id).first()
        if driver is None:
            raise registry.ExecutionRefused('NOT_FOUND', f'No driver {driver_id}.')
        user = driver.user_id
        current = DriverSuspension.objects.filter(driver=driver, lifted_at__isnull=True).first()
        if current is not None and current.reason_code == 'deactivated' and not user.is_active:
            raise registry.ExecutionRefused('ALREADY_DEACTIVATED', 'Already deactivated.')
        before = {**_snapshot(driver), 'is_active': user.is_active}
        previous = driver.approved
        if current is not None:
            previous = current.previous_approved
            current.lifted_at, current.lifted_by = timezone.now(), maker
            current.lift_note = 'superseded by permanent deactivation'
            current.save(update_fields=['lifted_at', 'lifted_by', 'lift_note'])
        DriverSuspension.objects.create(driver=driver, reason_code='deactivated',
                                        note=payload.get('note') or '',
                                        previous_approved=previous, created_by=maker)
        driver.approved, driver.status = False, 'blocked'
        driver.save(update_fields=['approved', 'status'])
        user.is_active = False
        user.save(update_fields=['is_active'])
        _take_off_the_road(driver.id)
        record_admin_action(None, action='driver_deactivated', target_type=TARGET,
                            target_id=driver.id, before=before,
                            after={**_snapshot(driver), 'is_active': False,
                                   'approval_request_id': request_row.id},
                            reason=payload.get('note') or 'permanent deactivation')
    return {'driver_id': driver.id, 'deactivated': True}


registry.register(DRIVER_DEACTIVATE)(execute_deactivate)


def deactivate_response(request, driver_id):
    """Body of DELETE /driver/admin/<id>/delete/: a `driver.deactivate`
    request (always a checker in India), never a hard delete."""
    driver, refusal = _driver_for_write(request, driver_id, 'driver.deactivate')
    if refusal:
        return refusal
    try:
        data = request.data if hasattr(request, 'data') else {}
        note = _text(data, 'reason', limit=2000) or _text(data, 'note', limit=2000)
    except BadInput as exc:
        return exc.response()
    if not driver.user_id.is_active:
        return _conflict('ALREADY_DEACTIVATED', 'This driver is already deactivated.')
    try:
        outcome = approvals.require_approval_or_execute(
            DRIVER_DEACTIVATE, actor=request.user, country=_country(driver),
            scope_node=node_of(driver), target_type=TARGET, target_id=str(driver.id),
            payload={'driver_id': driver.id, 'note': note},
            idempotency_key=f'driver_deactivate:{driver.id}',
            reason=note or 'permanent deactivation', http_request=request)
    except approvals.ApprovalError as exc:
        return exc.response()
    return _approval_answer(outcome, {'driver_id': driver.id})


# ---------------------------------------------------------------------------
# Bulk
# ---------------------------------------------------------------------------

def execute_bulk(request_row):
    """Run a bulk suspend or reinstate row by row; returns per-row results."""
    from django.contrib.auth import get_user_model

    p = request_row.payload or {}
    action = p.get('action')
    if action not in BULK_ACTIONS:
        raise registry.ExecutionRefused('UNKNOWN_BULK_ACTION', f'Unknown action {action!r}.')
    maker = get_user_model().objects.filter(pk=request_row.maker_id).first()
    results = []
    for driver_id in p.get('driver_ids') or []:
        if action == 'suspend':
            outcome, _row = operator_suspend(driver_id, reason_code=p.get('reason_code'),
                                             note=p.get('note') or '', actor=maker)
        else:
            outcome, _row = operator_reinstate(driver_id, note=p.get('note') or '', actor=maker)
        results.append({'id': driver_id, 'result': outcome})
    for driver_id in p.get('not_found_ids') or []:
        results.append({'id': driver_id, 'result': 'not_found'})
    counts = {}
    for row in results:
        counts[row['result']] = counts.get(row['result'], 0) + 1
    return {'action': action, 'results': results, 'counts': counts}


bulk.register('driver_bulk')(execute_bulk)


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.write')])
def admin_bulk_drivers(request):
    """POST /driver/admin/bulk/
    {action: suspend|reinstate, driver_ids, reason_code, note, idempotency_key}

    Up to the bulk.action limit (50 records in India) it runs now with
    per-row results; above it a checker must approve (202). Drivers the
    caller cannot write are reported not_found, as a single write would.
    """
    data = request.data
    try:
        action = _text(data, 'action', required=True, limit=16)
        if action not in BULK_ACTIONS:
            raise BadInput('INVALID_ACTION', f'action must be one of {", ".join(BULK_ACTIONS)}.',
                           'action')
        raw_ids = data.get('driver_ids')
        if not isinstance(raw_ids, list) or not raw_ids:
            raise BadInput('DRIVER_IDS_REQUIRED', 'driver_ids must be a non-empty list.',
                           'driver_ids')
        if len(raw_ids) > BULK_MAX_IDS:
            raise BadInput('TOO_MANY', f'At most {BULK_MAX_IDS} drivers per bulk action.',
                           'driver_ids')
        ids = list(dict.fromkeys(_int(raw, 'driver_ids') for raw in raw_ids))
        params = {'action': action}
        if action == 'suspend':
            reason_code, note = _suspend_params(data)
            params.update(reason_code=reason_code, note=note)
        else:
            params.update(note=_text(data, 'note', required=True, limit=2000))
        key = _idempotency_key(request)
    except BadInput as exc:
        return exc.response()

    visible = (for_kyc_view(request.user, scoped(request.user, Driver.objects.select_related(
        'home_city', 'user_id'))).filter(id__in=ids))
    writable = {d.id: d for d in visible if granted(request.user, 'driver.write', node_of(d))[0]}
    ordered = [i for i in ids if i in writable]
    not_found = [i for i in ids if i not in writable]
    if not ordered:
        return success_response({'state': 'executed', 'count': 0, 'result': {
            'action': action, 'results': [{'id': i, 'result': 'not_found'} for i in ids],
            'counts': {'not_found': len(ids)}}}, status.HTTP_200_OK)
    countries = {_country(d) for d in writable.values()}
    if len(countries) != 1:
        return error_response(
            code='MIXED_COUNTRIES', message='A bulk action covers one country at a time.',
            field='driver_ids', issue=', '.join(sorted(countries)),
            status=status.HTTP_400_BAD_REQUEST)
    nodes = {node_of(d) for d in writable.values()}
    try:
        outcome = approvals.require_approval_or_execute(
            BULK_ACTION, actor=request.user, country=countries.pop(), amount=len(ordered),
            scope_node=nodes.pop() if len(nodes) == 1 else None,
            target_type='driver_bulk', target_id=f'{action}:{len(ordered)}',
            payload={**params, 'driver_ids': ordered, 'not_found_ids': not_found},
            idempotency_key=f'driver_bulk:{key}',
            reason=params.get('note') or params.get('reason_code') or '',
            http_request=request,
        )
    except approvals.ApprovalError as exc:
        return exc.response()
    return _approval_answer(outcome, {'count': len(ordered)})


# ---------------------------------------------------------------------------
# MVAG 2025 driver records (2026-11-09)
# ---------------------------------------------------------------------------

RECORD_TEXT = ('health_insurance_policy_number', 'health_insurance_insurer',
               'term_insurance_policy_number', 'term_insurance_insurer')
RECORD_DATES = ('health_insurance_expiry', 'term_insurance_expiry', 'induction_training_date')
RECORD_MINOR = ('health_insurance_sum_insured', 'term_insurance_sum_insured')
DEVICE_FIELDS = ('ais140_device_id', 'ais140_fitted', 'panic_button_device_id',
                 'panic_button_fitted')


def _records_values(driver):
    from . import records

    vehicle = driver.active_vehicle
    return {'driver': _base_row(driver),
            **{f: getattr(driver, f) for f in RECORD_TEXT + RECORD_MINOR},
            **{f: _iso(getattr(driver, f)) for f in RECORD_DATES},
            'induction_training_hours': (str(driver.induction_training_hours)
                                         if driver.induction_training_hours is not None
                                         else None),
            'vehicle': ({f: getattr(vehicle, f) for f in DEVICE_FIELDS} if vehicle else None),
            'status': records.status(driver)}


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.read')])
def admin_driver_records(request, driver_id):
    """GET/PATCH /driver/admin/<id>/records/: insurance, induction training and the active
    vehicle's AIS-140 and panic-button fields (operations records them; audited)."""
    if request.method == 'GET':
        driver, refusal = _driver_for_write(request, driver_id, 'driver.read')
        if refusal:
            return refusal
        return success_response(_records_values(driver), status.HTTP_200_OK)
    driver, refusal = _driver_for_write(request, driver_id, 'driver.write')
    if refusal:
        return refusal
    data = request.data or {}
    before = _records_values(driver)
    changed, vehicle_changed = [], []
    try:
        for f in RECORD_TEXT:
            if f in data:
                setattr(driver, f, _text(data, f, limit=128))
                changed.append(f)
        for f in RECORD_DATES:
            if f in data:
                value = data.get(f)
                try:
                    setattr(driver, f, datetime.strptime(value, '%Y-%m-%d').date()
                            if value else None)
                except (TypeError, ValueError):
                    raise BadInput('INVALID_DATE', f'{f} must be YYYY-MM-DD.', f)
                changed.append(f)
        for f in RECORD_MINOR:
            if f in data:
                value = data.get(f)
                if value not in (None, '') and (not str(value).isdigit()):
                    raise BadInput('INVALID_AMOUNT', f'{f} must be a whole number.', f)
                setattr(driver, f, int(value) if value not in (None, '') else None)
                changed.append(f)
        if 'induction_training_hours' in data:
            value = data.get('induction_training_hours')
            try:
                hours = (Decimal(str(value)).quantize(Decimal('0.1'))
                         if value not in (None, '') else None)
            except InvalidOperation:
                raise BadInput('INVALID_HOURS', 'induction_training_hours must be a number.',
                               'induction_training_hours')
            if hours is not None and not Decimal('0') <= hours <= Decimal('1000'):
                raise BadInput('INVALID_HOURS', 'induction_training_hours must be 0 to 1000.',
                               'induction_training_hours')
            driver.induction_training_hours = hours
            changed.append('induction_training_hours')
        vehicle = driver.active_vehicle
        for f in DEVICE_FIELDS:
            if f in data:
                if vehicle is None:
                    raise BadInput('NO_VEHICLE', 'This driver has no active vehicle.', f)
                value = data.get(f)
                if f.endswith('_fitted'):
                    if value is not None and not isinstance(value, bool):
                        raise BadInput('INVALID_VALUE', f'{f} must be true, false or null.', f)
                else:
                    value = str(value or '')[:64]
                setattr(vehicle, f, value)
                vehicle_changed.append(f)
    except BadInput as exc:
        return exc.response()
    if not changed and not vehicle_changed:
        return success_response(before, status.HTTP_200_OK)
    with transaction.atomic():
        if changed:
            driver.save(update_fields=changed)
        if vehicle_changed:
            vehicle.save(update_fields=vehicle_changed)
        after = _records_values(driver)
        record_admin_action(request, action='driver_records_updated', target_type=TARGET,
                            target_id=str(driver.id),
                            before={k: v for k, v in before.items() if k not in ('status', 'driver')},
                            after={k: v for k, v in after.items() if k not in ('status', 'driver')},
                            reason=str(data.get('reason') or ''))
    return success_response(after, status.HTTP_200_OK)


def _records_status(driver):
    from . import records

    try:
        return records.status(driver)
    except Exception:  # noqa: BLE001 - the detail page renders without it
        logger.exception('records status failed for driver=%s', driver.id)
        return None


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('driver.kyc')])
def admin_run_verification(request, driver_id):
    """POST /driver/admin/<id>/verify/  Run every automated document check now (12 Nov).

    Through the configured provider (verification.py; the fake on QA). Results are stored and
    shown on the review screen; nothing is approved by them. Audited."""
    from . import verification

    driver = scoped_or_none(request.user, for_kyc_view(request.user, Driver.objects.select_related(
        'user_id', 'home_city', 'active_vehicle')), id=driver_id)
    if driver is None:
        return _not_found(driver_id)
    rows = verification.run_all(driver, by=request.user)
    record_admin_action(request, action='driver_documents_verified', target_type=TARGET, target_id=driver.id,
                        before={}, after={r.kind: r.status for r in rows} | {'provider': rows[0].provider if rows else ''},
                        reason='Automated document checks run')
    return success_response(verification.latest(driver), status.HTTP_200_OK)
