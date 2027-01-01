"""Record a driver payout as paid: the one place for the webhook success path and the US
re-check (round 21), so both leave the same trail.

Call inside `transaction.atomic()` with `withdrawal` locked (select_for_update) and in
`processed`. Moves no money: the wallet was debited when the withdrawal was requested.
"""

from django.utils import timezone


def record_paid(withdrawal, *, provider_status, provider, payout_id, reference_id=None):
    from servers.payments.models import TransactionHistory

    withdrawal.status = 'completed'
    withdrawal.payout_status = provider_status or 'success'
    withdrawal.failure_reason = None
    withdrawal.save(update_fields=['status', 'payout_status', 'failure_reason'])

    # Only confirmed successful transfers update the driver's withdrawal cooldown timestamp.
    driver = withdrawal.driver
    driver.last_withdrawal_at = timezone.now()
    driver.save(update_fields=['last_withdrawal_at'])

    is_cf = provider == 'cashfree'
    TransactionHistory.objects.get_or_create(
        withdrawal_request=withdrawal,
        gateway_transaction_id=str(reference_id) if reference_id else str(payout_id),
        defaults={
            'user_id': driver.user_id,
            'driver_id': driver,
            'amount': withdrawal.amount,
            'method': withdrawal.payout_method,
            'payment_gateway': provider,
            'gateway_payment_id': str(payout_id),
            'cashfree_payment_id': str(payout_id) if is_cf else None,
            'cashfree_transfer_id': str(payout_id) if is_cf else None,
            'user_name': driver.user_id.full_name or driver.user_id.phone_number,
            'status': 'completed',
            'txn_type': 'credit',
        },
    )
