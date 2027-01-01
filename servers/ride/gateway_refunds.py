"""Send an approved card refund to the provider the trip was paid on (Stripe for now).

A refund is written as `pending_gateway` by `admin_trips.execute_refund`; `send` passes it to
Stripe with an idempotency key of the money action, so a retry never refunds twice. Providers not
yet tested end to end (Razorpay, Cashfree) stay pending for Finance, as before.
"""

import logging

from django.db import transaction

from servers.admin_audit.services import record_admin_action

logger = logging.getLogger(__name__)

#: Providers whose refund call is tested end to end (Stripe test mode, 15 Nov).
SENDS = ('stripe',)


def _payment(trip):
    from servers.payments.models import Payment

    return (Payment.objects.filter(trip_id=trip, status__in=('completed', 'refunded', 'partially_refunded'))
            .exclude(gateway_payment_id__isnull=True).exclude(gateway_payment_id='')
            .order_by('purpose', '-id').first())  # the fare charge ('fare' < 'remainder'), round 22


def _charges(trip):
    """The trip's card charges in refund order: the fare charge, then the second charge (round 22)."""
    from servers.payments.models import Payment

    rows = (Payment.objects.filter(trip_id=trip, status__in=('completed', 'refunded', 'partially_refunded'))
            .exclude(gateway_payment_id__isnull=True).exclude(gateway_payment_id='').order_by('purpose', 'id'))
    return [p for p in rows if not (p.gateway_metadata or {}).get('late_paid')]


def _portions(row, charges):
    """[(payment, amount)]: this refund spread over the charges in order, after the earlier completed
    refunds of the trip (which were spread the same way). Review of #472: a refund above the fare
    charge must not be sent to it alone."""
    from .models import TripMoneyAction

    earlier = sum(TripMoneyAction.objects.filter(
        trip=row.trip, kind=TripMoneyAction.REFUND, method=TripMoneyAction.GATEWAY,
        status=TripMoneyAction.COMPLETED).exclude(pk=row.pk).values_list('amount_minor', flat=True))
    out, left, skip = [], int(row.amount_minor), int(earlier)
    for p in charges:
        room = int(p.amount_minor)
        used = min(skip, room)
        skip -= used
        take = min(left, room - used)
        if take > 0:
            out.append((p, take))
            left -= take
    if left > 0 and out:
        p, take = out[-1]
        out[-1] = (p, take + left)  # more than was charged: Stripe refuses it, as before
    elif left > 0 and charges:
        out.append((charges[0], left))
    return out


def send(action_id):
    """Send one pending refund. Returns 'sent', 'not_supported', 'failed' or 'skipped'."""
    from servers.payments.payment_gateways.factory import get_payment_gateway

    from .models import TripMoneyAction

    with transaction.atomic():
        row = (TripMoneyAction.objects.select_for_update().select_related('trip')
               .filter(pk=action_id, kind=TripMoneyAction.REFUND, method=TripMoneyAction.GATEWAY,
                       status=TripMoneyAction.PENDING_GATEWAY).first())
        if row is None:
            return 'skipped'
        charges = _charges(row.trip)
        payment = charges[0] if charges else None
        provider = (getattr(payment, 'payment_gateway', '') or '').lower()
        if payment is None or provider not in SENDS:
            return 'not_supported'
        gateway = get_payment_gateway(provider)
        refund_ids, result = [], None
        for n, (p, amount) in enumerate(_portions(row, charges)):
            ref = p.gateway_order_id if str(p.gateway_order_id or '').startswith('pi_') else p.gateway_payment_id
            # The first portion keeps the old key, so a refund sent before this change is never sent twice.
            key = f'trip_refund_{row.id}' if n == 0 else f'trip_refund_{row.id}_{n + 1}'
            result = gateway.create_refund(ref, amount_minor=amount, currency=row.currency,
                                           refund_reference=key) if gateway else None
            if not result:
                logger.warning('gateway_refund_failed', extra={'event': 'gateway_refund_failed',
                                                               'money_action_id': row.id})
                return 'failed'  # the next run resends every portion with the same keys
            refund_ids.append(str(result.get('stripe_refund_id') or result.get('refund_id') or ''))
        row.status = TripMoneyAction.COMPLETED
        row.gateway_refund_id = ','.join(x for x in refund_ids if x)[:64]
        row.save(update_fields=['status', 'gateway_refund_id'])
        record_admin_action(
            None, action='trip_refund_sent', target_type='trip', target_id=row.trip_id,
            after={'money_action_id': row.id, 'amount_minor': row.amount_minor, 'currency': row.currency,
                   'provider': provider, 'gateway_refund_id': row.gateway_refund_id,
                   'provider_status': result.get('status')},
            reason=row.reason or 'approved trip refund')
        _reissue_on_commit(row)
    return 'sent'


def _reissue_on_commit(row):
    from .tasks import reissue_receipt_after_refund

    trip_id, action_id = row.trip_id, row.id
    transaction.on_commit(lambda: reissue_receipt_after_refund.delay(trip_id, action_id))


def send_pending(limit=100):
    """Hourly backstop (and the path for refunds recorded before this existed)."""
    from .models import TripMoneyAction

    ids = list(TripMoneyAction.objects.filter(kind=TripMoneyAction.REFUND, method=TripMoneyAction.GATEWAY,
                                              status=TripMoneyAction.PENDING_GATEWAY)
               .order_by('id').values_list('id', flat=True)[:limit])
    from servers.admin_audit.context import audit_context

    out = {}
    for i in ids:
        try:
            with audit_context(actor=None, actor_label='system:gateway_refund', reason='send approved refund'):
                out[i] = send(i)
        except Exception:  # noqa: BLE001 - one refund never stops the others
            logger.exception('gateway refund send failed money_action=%s', i)
            out[i] = 'failed'
    return out
