"""A receipt goes out once the payment is final (card captured, cash confirmed), so it never reads
"Payment in progress" or "To pay in cash". Every place that settles a trip saves
`payment_status` with update_fields; this turns that save into the receipt job, which is
idempotent per trip (an existing receipt is returned, nothing is sent twice)."""
import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)

#: Paid, or nothing to pay. Failed and in-progress payments get no receipt yet.
FINAL_PAYMENT = frozenset({'completed', 'waived'})


def payment_is_final(trip):
    return (trip.payment_status or '').strip().lower() in FINAL_PAYMENT


@receiver(post_save, sender='ride.Trip', dispatch_uid='receipt_on_final_payment')
def issue_receipt_when_paid(sender, instance, created, update_fields=None, **kwargs):
    if kwargs.get('raw') or created or not update_fields or 'payment_status' not in update_fields:
        return
    if not payment_is_final(instance):
        return
    try:
        from servers.ride.tasks import issue_receipt_for_trip

        trip_id = instance.pk
        transaction.on_commit(lambda: issue_receipt_for_trip.delay(trip_id))
    except Exception:  # noqa: BLE001 - settling a trip never fails for want of a receipt job
        logger.exception('receipt job on payment failed trip=%s', getattr(instance, 'pk', None))
