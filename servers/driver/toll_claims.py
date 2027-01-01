"""Toll claims (trip charges step 3, 29 Nov).

A driver who paid a toll that was not in the trip's locked fare claims it within 48 hours of the
trip ending, with the receipt. An operator with `finance.adjust` in the driver's city sends it for
approval and a second person approves it (`finance.toll_claim`, always a checker); on approval the
toll is paid back into the driver's balance as its own ledger line. Tolls in the fare are already
paid back at settlement (`driver.utils.trip_extras_split`) and cannot be claimed again.

    driver  POST /driver/toll-claims/                 multipart {trip_id, amount, plaza, note?, receipt}
    driver  GET  /driver/toll-claims/
    ops     GET  /driver/admin/toll-claims/?status=
    ops     POST /driver/admin/toll-claims/<id>/send/     {reason}       maker
    ops     POST /driver/admin/toll-claims/<id>/reject/   {reason}
    ops     GET  /driver/admin/toll-claims/<id>/receipt/  the receipt photo's bytes (never a storage link)
"""
import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated

from base.money import from_minor, to_minor
from base.utils import error_response, success_response
from servers.admin_access.bridge import ScopedPermission
from servers.approvals.actions import FINANCE_TOLL_CLAIM
from servers.approvals.registry import ExecutionRefused, register
from servers.notifications.i18n_copy import language_of, localize

logger = logging.getLogger(__name__)

CLAIM_WINDOW = timedelta(hours=48)
PURPOSE_TOLL_CLAIM = 'toll_claim_paid_back'
TARGET_TYPE = 'toll_claim'
STATUS_WORDS = {'submitted': 'Waiting for review', 'sent_for_approval': 'Waiting for a second approval',
                'paid': 'Paid back', 'rejected': 'Not paid'}


def _bad(code, message, field, http=status.HTTP_400_BAD_REQUEST):
    return error_response(code=code, message=message, field=field, issue=code, status=http)


def _shown_status(c):
    """A claim the checker turned down (or that expired) reads as not paid, with their reason."""
    req = c.approval_request if c.status == 'sent_for_approval' else None
    if req is not None and req.status in ('rejected', 'expired', 'cancelled', 'failed'):
        return 'rejected', req.decision_reason or ''
    return c.status, c.decision_reason


def claim_dict(c, *, ops=False, lang='en'):
    shown, why = _shown_status(c)
    out = {'id': c.id, 'trip_id': c.trip_id, 'trip_ref': getattr(c.trip, 'public_ref', None),
           'plaza': c.plaza, 'note': c.note,
           'amount': str(from_minor(c.amount_minor, c.currency)), 'currency': c.currency,
           'status': shown, 'status_words': localize(STATUS_WORDS.get(shown, shown), lang),
           'decision_reason': why,
           'created_at': c.created_at.isoformat() if c.created_at else None,
           'decided_at': c.decided_at.isoformat() if c.decided_at else None}
    if ops:
        out.update({'driver_id': c.driver_id,
                    'driver_name': getattr(c.driver.user_id, 'full_name', '') or '',
                    'approval_request_id': c.approval_request_id,
                    'in_fare': _in_fare_words(c.trip)})
    return out


def _in_fare_words(trip):
    """The tolls already in this trip's fare, so the reviewer can see a claim is not a second copy."""
    from servers.ride.models import FarePricing

    fp = FarePricing.objects.filter(trip_id=trip).only('trip_extras').first()
    return [f"{x.get('label')} {from_minor(int(x.get('amount_minor') or 0), trip.currency or 'INR')}"
            for x in ((fp.trip_extras if fp else None) or []) if (x.get('who_pays') or 'rider') == 'rider']


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser, JSONParser])
def driver_toll_claims(request):
    from servers.driver.models import TollClaim

    driver = getattr(request.user, 'driver', None)
    if driver is None:
        return _bad('NOT_A_DRIVER', 'Only a driver can claim a toll.', 'user', status.HTTP_403_FORBIDDEN)
    if request.method == 'GET':
        rows = TollClaim.objects.filter(driver=driver).order_by('-created_at')[:50]
        return success_response({'results': [claim_dict(c, lang=language_of(request.user)) for c in rows],
                                 'window_hours': int(CLAIM_WINDOW.total_seconds() // 3600)}, status.HTTP_200_OK)
    return _file(request, driver)


def _file(request, driver):
    from servers.driver.models import TollClaim
    from servers.ride.models import Trip

    data = request.data
    try:
        trip_id = int(data.get('trip_id'))
    except (TypeError, ValueError):
        return _bad('TRIP_REQUIRED', 'Choose the trip the toll was on.', 'trip_id')
    trip = Trip.objects.select_related('status_id').filter(pk=trip_id, driver_id=driver).first()
    if trip is None:
        return _bad('TRIP_NOT_FOUND', 'Trip not found.', 'trip_id', status.HTTP_404_NOT_FOUND)
    if getattr(trip.status_id, 'status_code', '') != 'completed' or not trip.completed_at:
        return _bad('TRIP_NOT_COMPLETED', 'A toll can be claimed only for a completed trip.', 'trip_id')
    if timezone.now() - trip.completed_at > CLAIM_WINDOW:
        return _bad('CLAIM_WINDOW_CLOSED', 'Tolls can be claimed within 48 hours of the trip ending.', 'trip_id')
    currency = trip.currency or 'INR'
    try:
        amount = Decimal(str(data.get('amount') or '').strip())
    except InvalidOperation:
        amount = Decimal('0')
    if amount <= 0:
        return _bad('AMOUNT_REQUIRED', 'Enter the amount on the receipt.', 'amount')
    minor = to_minor(amount, currency)
    plaza = str(data.get('plaza') or '').strip()[:120]
    if not plaza:
        return _bad('PLAZA_REQUIRED', 'Name the toll plaza or road.', 'plaza')
    receipt = request.FILES.get('receipt')
    if receipt is None:
        return _bad('RECEIPT_REQUIRED', 'Add a photo of the toll receipt.', 'receipt')
    claim = TollClaim(driver=driver, trip=trip, amount_minor=minor, currency=currency, plaza=plaza,
                      note=str(data.get('note') or '').strip()[:500], receipt=receipt)
    try:
        claim.full_clean(exclude=['approval_request', 'wallet_transaction'])
    except Exception as exc:  # noqa: BLE001 - the file validators say why
        msg = '; '.join(getattr(exc, 'messages', None) or [str(exc)])[:200]
        return _bad('RECEIPT_INVALID', msg or 'The receipt could not be read.', 'receipt')
    claim.save()
    logger.info('toll_claim_filed claim=%s trip=%s driver=%s', claim.id, trip.id, driver.id)
    return success_response(claim_dict(claim, lang=language_of(request.user)), status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

def _scoped(request, claim_id=None):
    from base.permissions import is_operator
    from servers.admin_access.bridge import granted
    from servers.driver.models import TollClaim

    if not is_operator(request.user):
        return None, _bad('PERMISSION_DENIED', 'Operators only.', 'user', status.HTTP_403_FORBIDDEN)
    qs = TollClaim.objects.select_related('driver__user_id', 'driver__home_city', 'trip')
    if claim_id is None:
        rows = [c for c in qs.order_by('-created_at')[:200]
                if granted(request.user, 'finance.adjust', c.driver.home_city)[0]]
        return rows, None
    c = qs.filter(pk=claim_id).first()
    if c is None or not granted(request.user, 'finance.adjust', c.driver.home_city)[0]:
        return None, _bad('NOT_FOUND', 'Claim not found.', 'claim_id', status.HTTP_404_NOT_FOUND)
    return c, None


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('finance.adjust')])
def ops_toll_claims(request):
    rows, refusal = _scoped(request)
    if refusal:
        return refusal
    want = request.query_params.get('status')
    if want:
        rows = [c for c in rows if c.status == want]
    return success_response({'results': [claim_dict(c, ops=True) for c in rows]}, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('finance.adjust')])
def ops_toll_claim_receipt(request, claim_id):
    """The receipt photo itself, streamed by the API (24 Dec): a storage link is never sent to the
    console. The same people as before see it (`finance.adjust` in the driver's city). It is shown
    inline, not exported as a download, so there is no reveal step."""
    import mimetypes

    from django.http import HttpResponse

    c, refusal = _scoped(request, claim_id)
    if refusal:
        return refusal
    if not c.receipt:
        return _bad('RECEIPT_UNAVAILABLE', 'The receipt could not be opened.', 'claim_id', status.HTTP_404_NOT_FOUND)
    try:
        with c.receipt.open('rb') as fh:
            body = fh.read()
    except Exception:  # noqa: BLE001 - a missing blob is a missing receipt
        logger.warning('toll_receipt_unreadable claim=%s', c.id, exc_info=True)
        return _bad('RECEIPT_UNAVAILABLE', 'The receipt could not be opened.', 'claim_id', status.HTTP_404_NOT_FOUND)
    kind = mimetypes.guess_type(c.receipt.name)[0]
    if kind not in RECEIPT_TYPES:
        kind = 'application/octet-stream'
    response = HttpResponse(body, content_type=kind)
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


#: What the receipt validator accepts (base.media.validate_document_file); anything else is sent
#: as plain bytes so a browser never runs it.
RECEIPT_TYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'application/pdf'}


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('finance.adjust')])
def ops_toll_claim_send(request, claim_id):
    """The maker: send the claim for a second person's approval."""
    from servers.approvals import service as approvals
    from servers.driver.models import TollClaim
    from servers.payments.payout_config import driver_payout_country

    c, refusal = _scoped(request, claim_id)
    if refusal:
        return refusal
    if c.status != TollClaim.SUBMITTED:
        return _bad('NOT_OPEN', 'This claim has already been decided.', 'claim_id', status.HTTP_409_CONFLICT)
    reason = str(request.data.get('reason') or '').strip()
    if not reason:
        return _bad('REASON_REQUIRED', 'Say why this toll should be paid back.', 'reason')
    country = driver_payout_country(c.driver)
    try:
        outcome = approvals.require_approval_or_execute(
            FINANCE_TOLL_CLAIM, actor=request.user, country=country, amount=c.amount_minor,
            currency=c.currency, scope_node=c.driver.home_city, target_type=TARGET_TYPE, target_id=c.id,
            payload={'kind': 'toll_claim', 'claim_id': c.id, 'driver_id': c.driver_id,
                     'driver_name': getattr(c.driver.user_id, 'full_name', '') or '', 'trip_id': c.trip_id,
                     'amount_minor': c.amount_minor, 'currency': c.currency, 'plaza': c.plaza},
            idempotency_key=f'toll_claim:{c.id}', reason=f'Toll claim {c.plaza}: {reason}'[:2000],
            http_request=request)
    except approvals.ApprovalError as exc:
        return exc.response()
    TollClaim.objects.filter(pk=c.id, status=TollClaim.SUBMITTED).update(
        status=TollClaim.SENT, approval_request=outcome.request)
    c.refresh_from_db()
    return success_response({**claim_dict(c, ops=True), 'approval_request_id': outcome.request.id,
                             'approval_status': outcome.request.status}, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated, ScopedPermission('finance.adjust')])
def ops_toll_claim_reject(request, claim_id):
    from servers.admin_audit.services import record_admin_action
    from servers.driver.models import TollClaim

    c, refusal = _scoped(request, claim_id)
    if refusal:
        return refusal
    reason = str(request.data.get('reason') or '').strip()
    if not reason:
        return _bad('REASON_REQUIRED', 'Tell the driver why it is not paid.', 'reason')
    n = TollClaim.objects.filter(pk=c.id, status=TollClaim.SUBMITTED).update(
        status=TollClaim.REJECTED, decision_reason=reason[:500], decided_at=timezone.now())
    if not n:
        return _bad('NOT_OPEN', 'This claim has already been decided.', 'claim_id', status.HTTP_409_CONFLICT)
    record_admin_action(request, action='toll_claim_rejected', target_type=TARGET_TYPE, target_id=c.id,
                        after={'status': TollClaim.REJECTED}, reason=reason[:500])
    c.refresh_from_db()
    return success_response(claim_dict(c, ops=True), status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# The executor: runs when the second person approves
# ---------------------------------------------------------------------------

@register(FINANCE_TOLL_CLAIM)
def execute_toll_claim(request_row):
    from servers.admin_audit.services import record_admin_action
    from servers.driver.models import TollClaim
    from servers.rider.models import Wallet, WalletTransaction, get_wallet

    p = request_row.payload or {}
    with transaction.atomic():
        c = TollClaim.objects.select_for_update().select_related('driver__user_id').filter(pk=p.get('claim_id')).first()
        if c is None:
            raise ExecutionRefused('CLAIM_NOT_FOUND', 'The claim no longer exists.')
        if c.status == TollClaim.PAID:
            return {'claim_id': c.id, 'duplicate': True}
        if c.status != TollClaim.SENT or c.amount_minor != int(p.get('amount_minor') or 0):
            raise ExecutionRefused('CLAIM_CHANGED', 'The claim changed after it was sent for approval.')
        wallet = get_wallet(c.driver.user_id, Wallet.SCOPE_DRIVER, lock=True)
        if wallet.currency and wallet.currency != c.currency:
            raise ExecutionRefused('CURRENCY_CHANGED', "The driver's balance is in another currency.")
        try:
            with transaction.atomic():
                txn = WalletTransaction.objects.create(
                    user_id=c.driver.user_id, currency=c.currency, amount_minor=c.amount_minor,
                    txn_type='credit', status='completed', purpose=PURPOSE_TOLL_CLAIM,
                    reference_id=f'TRIP_{c.trip_id}', idempotency_key=f'TOLL_CLAIM_{c.id}')
        except IntegrityError:
            return {'claim_id': c.id, 'duplicate': True}
        wallet.balance_minor += c.amount_minor
        wallet.save(update_fields=['balance_minor'])
        c.status, c.wallet_transaction, c.decided_at = TollClaim.PAID, txn, timezone.now()
        c.save(update_fields=['status', 'wallet_transaction', 'decided_at'])
        record_admin_action(None, action='toll_claim_paid', target_type=TARGET_TYPE, target_id=c.id,
                            after={'amount_minor': c.amount_minor, 'currency': c.currency,
                                   'approval_request_id': request_row.id, 'wallet_transaction_id': txn.id},
                            reason=request_row.request_reason or '')
    return {'claim_id': c.id, 'wallet_transaction_id': txn.id, 'amount_minor': c.amount_minor,
            'currency': c.currency}
