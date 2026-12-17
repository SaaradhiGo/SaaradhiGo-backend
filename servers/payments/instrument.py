"""What the rider paid an online fare WITH: Razorpay's payment entity `method` (card, upi, ...).
The order carries no method, so the trip's 'online' cannot say it (17 Dec: a card read "UPI").
A label only: it never decides whether a trip is paid, and a failed lookup is ignored."""
import logging

from django.db import transaction

logger = logging.getLogger(__name__)

KNOWN = frozenset({'card', 'upi', 'netbanking', 'wallet', 'emi', 'cardless_emi', 'paylater'})


def normalise(method):
    m = str(method or '').strip().lower()
    return m if m in KNOWN else ''


def record(payment_pk, method):
    """Store the instrument on the Payment's gateway_metadata['method']; returns it, or ''."""
    from servers.payments.models import Payment

    m = normalise(method)
    if not m:
        return ''
    with transaction.atomic():
        p = Payment.objects.select_for_update().filter(pk=payment_pk).first()
        if p is None:
            return ''
        meta = dict(p.gateway_metadata or {})
        if meta.get('method') != m:
            meta['method'] = m
            p.gateway_metadata = meta
            p.save(update_fields=['gateway_metadata', 'updated_at'])
    return m


def fetch_and_record(payment, gateway):
    """Read the payment entity from Razorpay and record its method. Never raises."""
    if getattr(payment, 'payment_gateway', '') != 'razorpay' or not payment.gateway_payment_id:
        return ''
    try:
        entity = gateway.get_payment(payment.gateway_payment_id)
        return record(payment.pk, (entity or {}).get('method'))
    except Exception:  # noqa: BLE001 - a label must never fail a settled payment
        logger.warning('razorpay payment method lookup failed for payment %s', payment.pk, exc_info=True)
        return ''


def paid_with(trip):
    """The instrument of the trip's completed online payment ('card', 'upi', ...), or None."""
    p = (trip.payments.filter(status='completed', method='online')
         .order_by('-updated_at', '-id').only('gateway_metadata').first())
    return (normalise((p.gateway_metadata or {}).get('method')) or None) if p else None
