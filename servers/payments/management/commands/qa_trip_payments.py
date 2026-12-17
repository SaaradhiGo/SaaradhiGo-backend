"""QA only, read-only: the money state of a QA rider's newest trips (trip, payments, gateway orders,
card hold, Razorpay webhook events, receipts). Prints ids, statuses, amounts, gateway and method
fields only: never a name, phone, email, address, card or VPA detail."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

MAX_TRIPS = 20


def _entity(payload, key):
    return (((payload or {}).get('payload') or {}).get(key) or {}).get('entity') or {}


class Command(BaseCommand):
    help = 'QA: read-only money state of a rider\'s newest trips (ids, statuses, amounts, methods).'

    def add_arguments(self, parser):
        parser.add_argument('--rider', type=int, default=69, help='QA rider user id (default 69, Hyderabad)')
        parser.add_argument('--limit', type=int, default=5, help=f'newest trips, 1-{MAX_TRIPS}')

    def handle(self, *args, rider=69, limit=5, **opts):
        if settings.IS_PRODUCTION or str(getattr(settings, 'ENVIRONMENT', '')).strip().lower() != 'qa':
            raise CommandError('QA only.')
        from servers.payments.models import CardHold, Payment, PaymentOrder, WebhookEvent
        from servers.ride.models import Receipt, Trip

        limit = max(1, min(int(limit), MAX_TRIPS))
        trips = list(Trip.objects.filter(user_id=rider).select_related('status_id', 'zone')
                     .order_by('-id')[:limit])
        out = self.stdout.write
        out(f'qa_trip_payments: rider {rider}, {len(trips)} newest trip(s)')
        for t in trips:
            out(f'trip {t.id} status={getattr(t.status_id, "status_code", None)} zone={getattr(t.zone, "code", None)} '
                f'currency={t.currency} final_fare={t.final_fare} payment_method={t.payment_method} '
                f'payment_status={t.payment_status} completed_at={t.completed_at.isoformat() if t.completed_at else None}')
            orders = set()
            for p in Payment.objects.filter(trip_id=t).order_by('id'):
                meta = p.gateway_metadata or {}
                orders.update(o for o in (p.gateway_order_id, p.cashfree_order_id) if o)
                out(f'  payment {p.id} method={p.method} status={p.status} amount={p.amount} {p.currency} '
                    f'gateway={p.payment_gateway} order={p.gateway_order_id} gateway_payment={p.gateway_payment_id} '
                    f'replaced_by={getattr(p, "replaced_by_id", None)} instrument={meta.get("method")} '
                    f'meta_keys={sorted(meta)} created={p.created_at.isoformat()} updated={p.updated_at.isoformat()}')
                for o in PaymentOrder.objects.filter(payment=p).order_by('created_at'):
                    orders.add(o.order_id)
                    out(f'    order {o.order_id} provider={o.provider} created={o.created_at.isoformat()} '
                        f'late_payment={o.late_payment_id or None} late_refund={o.late_refund or None}')
            hold = CardHold.objects.filter(trip=t).first()
            if hold is not None:
                out(f'  card_hold {hold.id} provider={hold.provider} status={hold.status} amount_minor={hold.amount_minor} '
                    f'captured_minor={hold.captured_minor} {hold.currency}')
            if orders:
                for e in WebhookEvent.objects.filter(gateway='razorpay').order_by('-received_at')[:500]:
                    pay, order = _entity(e.raw_payload, 'payment'), _entity(e.raw_payload, 'order')
                    if (pay.get('order_id') or order.get('id')) in orders:
                        out(f'  webhook {e.event_type} received={e.received_at.isoformat()} result={e.result or None} '
                            f'payment={pay.get("id")} status={pay.get("status")} method={pay.get("method")} '
                            f'amount_minor={pay.get("amount")} order={pay.get("order_id") or order.get("id")}')
            for r in Receipt.objects.filter(trip_id=t).order_by('version', 'id'):
                reason = (r.send_failure_reason or '').split(':')[0][:40] or None
                reason = 'redacted' if reason and '@' in reason else reason
                out(f'  receipt {r.receipt_number} v{r.version} total={r.total_fare} {r.currency} '
                    f'payment_status={r.payment_status or None} issued={r.issued_at.isoformat()} '
                    f'sent={"yes" if r.last_sent_at else "no"} failure={reason}')
