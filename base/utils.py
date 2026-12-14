import logging
import secrets
from typing import Any
from django.utils import timezone
from rest_framework.response import Response
from django.conf import settings
from django.contrib.auth import get_user_model

logger = logging.getLogger(__name__)

Users = get_user_model()

# Character set for username generation
CHARACTERS = (
    [chr(i) for i in range(ord('a'), ord('z') + 1)] +
    [chr(i) for i in range(ord('A'), ord('Z') + 1)] +
    list(map(str, range(0, 10)))
)



def success_response(data: Any, status_code: int) -> Response:
    """
    Generate a standardized success response.
    
    Args:
        data: Response payload
        status_code: HTTP status code
    
    Returns:
        Response object with success status
    """
    return Response(
        {
            "status": "success",
            "data": data,
            "meta": {
                "timestamp": timezone.localtime(timezone.now())
            }
        },
        status=status_code
    )


def error_response(
    code: str,
    message: str,
    field: str,
    issue: str,
    status: int
) -> Response:
    """
    Generate a standardized error response.
    
    Args:
        code: Error code identifier
        message: Human-readable error message
        field: Field that caused the error
        issue: Detailed issue description
        status: HTTP status code
    
    Returns:
        Response object with error status
    """
    return Response(
        {
            "status": "error",
            "error": {
                "code": code or "UNKNOWN_ERROR",
                "message": message or "An error occurred",
                "details": {
                    "field": field or "general",
                    "issue": issue or "No details available"
                }
            }
        },
        status=status
    )


def generate_otp(n: int) -> str:
    """Generate a cryptographically secure n-digit OTP.

    Previously used random.choices(), which seeds from a non-CSPRNG that an
    attacker who observes a few outputs can predict. For a security token
    that gates account access we use secrets.choice (backed by os.urandom)
    so each digit is independently unpredictable.
    """
    if n <= 0:
        logger.warning(f"Invalid OTP length requested: {n}")
        return ""

    digits = '0123456789'
    return ''.join(secrets.choice(digits) for _ in range(n))


def wallet_payment(user, amount, purpose='Trip payment', reference_id=None, idempotency_key=None):
    """
    Initiate a direct payment from wallet without Razorpay.
    
    Args:
        user: The user making the payment
        amount: Amount to deduct from wallet
        purpose: Purpose of the payment (default: 'Trip payment')
        reference_id: Reference ID (e.g., trip ID)
        idempotency_key: Unique key to prevent duplicate transactions
    
    Returns:
        dict with success status and transaction details
    """
    import uuid
    from django.db import transaction
    from servers.rider.models import WalletTransaction, Wallet
    
    try:
        # Exact from the request onwards; no float touches the ledger.
        from base.money import parse_input
        amount_val = parse_input(amount)
        if amount_val <= 0:
            return {'success': False, 'error': 'Amount must be positive'}
    except (ValueError, TypeError):
        return {'success': False, 'error': 'Invalid amount provided'}
    
    if not idempotency_key:
        idempotency_key = str(uuid.uuid4())
    
    existing_txn = WalletTransaction.objects.filter(idempotency_key=idempotency_key).first()
    if existing_txn:
        return {
            'success': True,
            'transaction_id': existing_txn.id,
            'status': existing_txn.status,
            'amount': str(existing_txn.amount),
            'duplicate': True
        }
    
    try:
        with transaction.atomic():
            # Rider credits only. A driver's settlement balance lives in a
            # separate Wallet row and must never be spendable on rides.
            wallet = Wallet.objects.select_for_update().get(
                user_id=user, scope=Wallet.SCOPE_RIDER,
            )
            
            from base.money import to_minor
            amount_minor = to_minor(amount_val, wallet.currency)
            from servers.fraud.money import held_minor

            # A reward pending review (AUDIT 27.56) is in the wallet but not spendable.
            if wallet.balance_minor - held_minor(user, wallet.currency) < amount_minor:
                return {'success': False, 'error': 'Insufficient wallet balance'}
            
            wallet.balance_minor = wallet.balance_minor - amount_minor
            wallet.save()
            
            txn = WalletTransaction.objects.create(
                user_id=user,
                currency=wallet.currency,
                amount_minor=amount_minor,
                txn_type='debit',
                status='completed',
                purpose=purpose,
                reference_id=reference_id,
                idempotency_key=idempotency_key
            )
            
            logger.info(f"Direct wallet payment successful for user {user.id}: "
                        f"Deducted {amount_val}, new balance: {wallet.balance}")
            
            return {
                'success': True,
                'transaction_id': txn.id,
                'amount': str(float(amount_val)),  # legacy response text, e.g. '100.0'
                'new_balance': str(wallet.balance),
                'purpose': purpose,
                'reference_id': reference_id,
                'idempotency_key': idempotency_key,
                'message': 'Payment successful'
            }
            
    except Wallet.DoesNotExist:
        return {'success': False, 'error': 'Wallet not found'}
    except Exception as e:
        logger.error(f"Direct wallet payment failed: {str(e)}")
        return {'success': False, 'error': str(e)}

