"""Changing the account's mobile number (owner, 10 Nov).

The number is the sign-in identity, so `/auth/update/` keeps it read-only. It changes only
here, with a `phone_proof` for the NEW number from the existing `/auth/otp/` +
`/auth/otp/verify/` flow; the proof is spent whatever happens next.
"""
import logging

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from base.countries import normalize_phone
from base.utils import error_response, success_response

from . import phone_proof
from .registration_views import _PROOF_MESSAGES

logger = logging.getLogger(__name__)
User = get_user_model()


def _refuse(code, message, issue):
    return error_response(code=code, message=message, field='phone_number', issue=issue,
                          status=status.HTTP_400_BAD_REQUEST)


def _releasable(holder, user):
    """Round 22 (owner, web booking after email sign-in): the rider's own number may sit on an
    older rider account that never did anything (a phone sign-in that was never used). The code just
    proved this person holds the number, so such an account gives it up. Anything with a trip,
    money, a driver profile or staff access keeps its number."""
    from servers.payments.models import Payment
    from servers.ride.models import Trip
    from servers.rider.models import WalletTransaction

    if holder.role != 'rider' or user.role != 'rider':
        return False
    if holder.is_staff or holder.is_superuser or hasattr(holder, 'driver'):
        return False
    # Console staff and fleet partner users keep their number (review of #472).
    if holder.admin_assignments.exists() or holder.fleet_memberships.exists():
        return False
    return not (Trip.objects.filter(user_id=holder).exists()
                or Payment.objects.filter(user_id=holder).exists()
                or WalletTransaction.objects.filter(user_id=holder).exists())


def _release(holder, user):
    """Give the empty account a placeholder number (it keeps its email sign-in, if any), audited."""
    from servers.admin_audit.services import record_admin_action

    from .phone_identity import placeholder_phone

    old = holder.phone_number
    holder.phone_number = placeholder_phone()
    fields = ['phone_number']
    if holder.username == old:
        holder.username = holder.phone_number
        fields.append('username')
    holder.save(update_fields=fields)
    record_admin_action(None, action='phone_released_to_verified_owner', target_type='user', target_id=holder.pk,
                        after={'to_user_id': user.pk}, reason='The number was verified by code on another account')
    logger.info('phone_released from_user_id=%s to_user_id=%s', holder.pk, user.pk)


def _taken(holder, user):
    """The number stays where it is; the rider is told what to do, never left at a dead end."""
    same = holder.role == user.role
    message = ('This number already has its own SaaradhiGo account. Sign in with this number to book with it, '
               'or use another number.') if same else (
        'This number is used by a SaaradhiGo driver account. Use another number for riding.')
    resp = error_response(code='AUTH_PHONE_TAKEN', message=message, field='phone_number',
                          issue='Taken', status=status.HTTP_400_BAD_REQUEST)
    resp.data['error']['can_sign_in_with_phone'] = same
    return resp


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def change_phone(request):
    """{"phone_number": the new number, "phone_proof": from /auth/otp/verify/} -> the profile."""
    user = request.user
    raw = request.data.get('phone_number')
    phone = normalize_phone(raw) if isinstance(raw, str) else None
    if not phone:
        return _refuse('AUTH_PHONE_INVALID', 'Enter a valid mobile number.', 'Not a phone number')
    proof_error = phone_proof.redeem(
        request.data.get('phone_proof'), phone, user.role,
        same_phone=lambda proved, submitted: normalize_phone(proved) == submitted)
    if proof_error is not None:
        return _refuse(proof_error, _PROOF_MESSAGES.get(proof_error, _PROOF_MESSAGES[phone_proof.INVALID]),
                       'Verify the new number with the SMS code first')
    if phone == user.phone_number:
        return _refuse('AUTH_PHONE_UNCHANGED', 'That is already your mobile number.', 'Same number')
    old = user.phone_number
    fields = ['phone_number']
    user.phone_number = phone
    if user.username == old:
        user.username = phone
        fields.append('username')
    try:
        with transaction.atomic():
            holder = User.objects.select_for_update().filter(phone_number=phone).exclude(pk=user.pk).first()
            if holder is not None:
                if not _releasable(holder, user):
                    return _taken(holder, user)
                _release(holder, user)
            user.save(update_fields=fields)
    except IntegrityError:
        return _refuse('AUTH_PHONE_TAKEN', 'That mobile number belongs to another account.', 'Taken')
    logger.info('phone_changed user_id=%s', user.pk)
    from .serializers import UserModelSerializer
    return success_response(UserModelSerializer(user).data, status.HTTP_200_OK)
