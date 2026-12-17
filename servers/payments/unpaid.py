"""Completed trips whose online payment failed (Srini's ruling, 15 Nov 2026).

* The driver is paid. A completed trip earns the driver their pay even if the rider's payment
  fails; the platform carries the loss. The trip is settled through the normal settlement
  (`settle_or_defer`, the same ledger rows, statement line and payout as any online trip). Tips
  are separate charges and are credited when they succeed, as before.
* The card is retried. A US card trip is charged again off-session on the saved card, at most
  `MAX_RETRIES` times, `RETRY_EVERY_HOURS` apart (hourly beat, `payments.collect_unpaid_trips`).
  India's online payments (UPI, cards, netbanking) cannot be charged off-session: the rider pays
  again from the trip, through the existing retry.
* Until it is paid the rider cannot book: the booking and the card hold are refused with
  `UNPAID_LAST_TRIP` and "Pay for your last trip" (`refusal_for`). 17 Dec (owner): any unpaid
  online trip blocks (pending, processing or failed), once `UNPAID_BOOKING_GRACE_MINUTES` have
  passed since the trip ended, unless the gateway says it is paid or still being paid.
  SOS, Help, receipts and a trip in progress are never gated here.
* Repeated failures between the same rider and driver raise a fraud flag for review
  (`fraud.rules.unpaid_pair`). The flag is internal; it blocks nothing.

The same rule holds in every market, for online payments only: cash is never in scope.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

logger = logging.getLogger(__name__)

UNPAID_CODE = 'UNPAID_LAST_TRIP'
UNPAID_MESSAGE = 'Pay for your last trip'
MAX_RETRIES = 5
RETRY_EVERY_HOURS = 6
#: Failed payments between one rider and one driver, in `PAIR_WINDOW_DAYS`, that raise a flag.
PAIR_MIN_FAILURES = 2
PAIR_WINDOW_DAYS = 90
#: Never paid: the trip's payment is still one of these.
OPEN_STATUSES = ('failed', 'pending', 'processing')


def _failed_payments():
    from .models import Payment

    # A row marked failed because the rider switched method is not a failure.
    return Payment.objects.filter(status='failed').exclude(method='cash').filter(
        Q(switch_reason__isnull=True) | Q(switch_reason=''))


def unpaid_trips():
    """Completed online trips that were never paid and whose payment has failed at least once."""
    from servers.ride.models import Trip

    failed = _failed_payments().filter(trip_id=OuterRef('pk'))
    return (Trip.objects.filter(status_id__status_code='completed', payment_status__in=OPEN_STATUSES)
            .exclude(payment_method__in=('cash', 'deferred'))
            .exclude(end_rule='platform_funded')
            .filter(Q(payment_status='failed') | Q(Exists(failed))))


def unpaid_trip_for(user):
    """The rider's most recent unpaid trip, or None."""
    if user is None or not getattr(user, 'pk', None):
        return None
    return unpaid_trips().filter(user_id=user).order_by('-completed_at', '-id').first()


def _owed_trips(user):
    """The rider's completed online trips not yet paid: cash, deferred and platform-funded aside."""
    from servers.ride.models import Trip

    return (Trip.objects.filter(user_id=user, status_id__status_code='completed',
                                payment_status__in=OPEN_STATUSES)
            .exclude(payment_method__in=('cash', 'deferred')).exclude(end_rule='platform_funded'))


def _card_trip_q():
    """A US card trip: charged on the card held at booking, never by checkout."""
    from .models import CardHold

    return Q(currency='USD') | Q(Exists(CardHold.objects.filter(trip_id=OuterRef('pk'))))


def checkout_trips_for(user, limit=20):
    """The rider's completed online trips still to pay by checkout (India), newest first.

    For "Pay now": a pending trip counts too (the app closed before checkout). US card trips are
    charged on the card held at booking (`retry_card`), so they are never listed here."""
    if user is None or not getattr(user, 'pk', None):
        return []
    trips = _owed_trips(user).exclude(_card_trip_q()).order_by('-completed_at', '-id')[:limit]
    return [t for t in trips if amount_due_minor(t) > 0]


def card_trips_for(user, limit=20):
    """The rider's completed US card trips not yet paid (capture failed, or not yet captured)."""
    if user is None or not getattr(user, 'pk', None):
        return []
    trips = _owed_trips(user).filter(_card_trip_q()).order_by('-completed_at', '-id')[:limit]
    return [t for t in trips if amount_due_minor(t) > 0]


def amount_due_minor(trip):
    from .card_hold import _payable_minor

    return _payable_minor(trip) or 0


def grace_minutes():
    from django.conf import settings

    return int(getattr(settings, 'UNPAID_BOOKING_GRACE_MINUTES', 15))


def in_grace(trip, now=None):
    """True within the grace after the trip ended. Only the trip's end counts: a new order or
    attempt never restarts it (tap Pay, close, book, repeat). A payment Razorpay says is still
    being attempted is the gateway's answer (`_india_state`), not a grace."""
    if trip.completed_at is None:
        return False
    return (now or timezone.now()) < trip.completed_at + timedelta(minutes=grace_minutes())


def blocking_trips_for(user, now=None, *, include_card=True):
    """The unpaid trips that stop this rider booking, newest first: every checkout trip (the
    /payments/unpaid/trips/ list) and every unpaid US card trip, once out of grace. Local only."""
    trips = checkout_trips_for(user) + (card_trips_for(user) if include_card else [])
    trips = [t for t in trips if not in_grace(t, now)]
    return sorted(trips, key=lambda t: (t.completed_at is not None, t.completed_at, t.id), reverse=True)


#: A booking's paid-check gives the gateway this long (connect, read), never the usual 15 s.
CHECK_TIMEOUT = (3, 4)
UNCONFIRMED_MESSAGE = "We can't confirm your payment yet. Try again in a few minutes."


def _gateway_state(trip):
    """'paid', 'attempting' (the gateway is still taking this payment), 'unpaid', or 'error' (no
    answer). Never under a lock; bounded by `CHECK_TIMEOUT`."""
    from integrations import razorpay_http, stripe_http

    try:
        with razorpay_http.bounded(CHECK_TIMEOUT), stripe_http.bounded(CHECK_TIMEOUT[1]):
            return _card_state(trip) if _is_card_trip(trip) else _india_state(trip)
    except Exception:  # noqa: BLE001 - no answer: the block stands, with its own message
        logger.warning('unpaid trip gateway check failed trip=%s', trip.id, exc_info=True)
        return 'error'


def _india_state(trip, now=None):
    from servers.payments.orders import order_ids
    from servers.payments.payment_gateways.factory import country_for_trip, get_payment_gateway_for_payments
    from servers.payments.views import _settle_payment_if_paid_at_gateway

    from .models import Payment

    payment = Payment.objects.filter(trip_id=trip).exclude(status='refunded').order_by('-created_at').first()
    gateway = get_payment_gateway_for_payments(country_for_trip(trip))
    ids = order_ids(payment)[:3] if payment is not None else []
    if not ids or not gateway:
        return 'unpaid'  # no order was ever issued: nothing for the gateway to know
    for oid in ids:
        seen = gateway.get_order_status(oid)
        if seen is None:
            return 'error'
        if seen.get('order_status') == 'PAID':
            return 'paid' if _settle_payment_if_paid_at_gateway(trip.id, gateway) else 'unpaid'
    in_progress = getattr(gateway, 'order_in_progress', None)
    if in_progress is not None:
        since = int(((now or timezone.now()) - timedelta(minutes=grace_minutes())).timestamp())
        answer = in_progress(ids[0], since)
        if answer is None:
            return 'error'
        if answer:
            return 'attempting'
    return 'unpaid'


def _card_state(trip):
    """US: a hold not yet captured is captured now (the overdue sweep usually got there first);
    captured at Stripe but not here is recorded as paid; a failed capture stays unpaid."""
    from .card_hold import capture_for_trip, refresh
    from .models import CardHold

    if trip.payment_status == 'failed':
        return 'unpaid'
    hold = CardHold.objects.filter(trip=trip).first()
    if hold is not None and hold.status in (CardHold.CREATED, CardHold.AUTHORISED):
        refresh(hold)
    result = capture_for_trip(trip.id)
    if result in ('captured', 'nothing to do'):
        return 'paid' if _trip_paid(trip) else 'unpaid'
    return 'attempting' if result == 'in_progress' else 'unpaid'


def _trip_paid(trip):
    from servers.ride.models import Trip

    return Trip.objects.filter(pk=trip.pk, payment_status='completed').exists()


def refusal_for(user, *, ask_gateway=True, include_card=True):
    """The booking refusal for a rider with an unpaid trip, or None. Trips are checked newest
    first and the check stops at the first one confirmed unpaid (or unconfirmable); the rest are
    listed as they stand here. The booking socket passes include_card=False: a US booking always
    asks for its card hold first, which checks card trips, so the socket never calls Stripe."""
    trips = blocking_trips_for(user, include_card=include_card)
    while trips:
        state = _gateway_state(trips[0]) if ask_gateway else 'unpaid'
        if state in ('paid', 'attempting'):
            trips = trips[1:]
            continue
        return _refusal(trips, confirming=state == 'error')
    return None


def _refusal(trips, *, confirming=False):
    from base.money import to_major_string

    first = trips[0]
    same = [t for t in trips if t.currency == first.currency]
    out = {'code': UNPAID_CODE, 'message': UNCONFIRMED_MESSAGE if confirming else UNPAID_MESSAGE,
           **summary(first), 'trip_ids': [t.id for t in trips],
           'total_amount': to_major_string(sum(amount_due_minor(t) for t in same), first.currency),
           'trips': [{'trip_id': t.id, 'amount': to_major_string(amount_due_minor(t), t.currency),
                      'currency': t.currency} for t in trips]}
    if confirming:
        # The gateway did not answer: no "Pay" (it may be paid already), only Help.
        out.update(confirming=True, help=True)
    return out


def blocking_trip_for(user):
    """The newest trip that blocks booking, without asking the gateway (banners, booking options)."""
    trips = blocking_trips_for(user)
    return trips[0] if trips else None


def summary(trip):
    from base.money import to_major_string

    from .card_hold import _payable_minor

    card = _is_card_trip(trip)
    return {'trip_id': trip.id, 'amount': to_major_string(_payable_minor(trip), trip.currency),
            'currency': trip.currency, 'pay_by': 'card' if card else 'checkout',
            'can_retry_card': card and _hold_with_card(trip) is not None}


def _is_card_trip(trip):
    from .models import CardHold

    return trip.currency == 'USD' or CardHold.objects.filter(trip=trip).exists()


def settle_driver(trip):
    """Pay the driver for a completed trip whose payment failed. Idempotent: once settled, no more."""
    from servers.driver.utils import settle_or_defer
    from servers.rider.models import Wallet, get_wallet

    from .models import TripSettlement

    if not trip.driver_id:
        return False
    with transaction.atomic():
        get_wallet(trip.driver_id.user_id, Wallet.SCOPE_DRIVER, lock=True)
        if TripSettlement.objects.filter(trip=trip).exists():
            return False
        settled = settle_or_defer(trip)
    if settled:
        logger.info('unpaid trip settled to the driver trip=%s', trip.id)
    return settled


def _hold_with_card(trip):
    from .models import CardHold

    hold = CardHold.objects.filter(trip=trip).first()
    if hold is not None and hold.customer_id:
        return hold
    # No hold on the trip (16 Nov, trip 226): the rider's card saved by their latest hold.
    return (CardHold.objects.filter(user=trip.user_id).exclude(customer_id='').exclude(payment_method_id='')
            .order_by('-created_at').first())


def _retries(payment):
    meta = (payment.gateway_metadata or {}) if payment is not None else {}
    return int(meta.get('card_retries') or 0), meta.get('card_retried_at')


def _due(payment, now):
    count, at = _retries(payment)
    if count >= MAX_RETRIES:
        return False
    if not at:
        return True
    try:
        from datetime import datetime
        return now - datetime.fromisoformat(at) >= timedelta(hours=RETRY_EVERY_HOURS)
    except (TypeError, ValueError):
        return True


def retry_card(trip, *, now=None, by_rider=False):
    """Charge the trip's saved card again. Returns 'paid', 'declined', 'not_due' or 'no_card'.

    A rider pressing "Pay now" retries at once (still at most `MAX_RETRIES` in all)."""
    from servers.ride.models import Trip

    from .card_hold import _gateway, _payable_minor, refresh
    from .models import Payment, TransactionHistory

    now = now or timezone.now()
    hold = _hold_with_card(trip)
    if hold is not None and not hold.payment_method_id:
        refresh(hold)
    gateway = _gateway()
    if hold is None or not hold.payment_method_id or gateway is None:
        return 'no_card'
    last = Payment.objects.filter(trip_id=trip).exclude(method='cash').order_by('-id').first()
    count, at = _retries(last)
    if count >= MAX_RETRIES or (not by_rider and not _due(last, now)):
        return 'not_due'
    amount = _payable_minor(trip)
    if amount <= 0:
        return 'no_card'
    if last is not None:
        last.gateway_metadata = {**(last.gateway_metadata or {}), 'card_retries': count + 1,
                                 'card_retried_at': now.isoformat()}
        last.save(update_fields=['gateway_metadata'])
    data = gateway.charge_saved(hold.customer_id, hold.payment_method_id, amount, currency=trip.currency,
                                reference=f'unpaid_trip_{trip.id}_{count + 1}',
                                metadata={'trip_id': trip.id, 'kind': 'unpaid_trip'})
    if not data or data.get('status') != 'succeeded':
        logger.warning('unpaid trip card retry declined trip=%s attempt=%s', trip.id, count + 1)
        return 'declined'
    with transaction.atomic():
        trip = Trip.objects.select_for_update(of=('self',)).select_related('driver_id', 'user_id').get(pk=trip.pk)
        if trip.payment_status == 'completed':
            return 'paid'
        payment = Payment.objects.create(
            trip_id=trip, user_id=trip.user_id, amount_minor=amount, method='online', status='completed',
            payment_gateway=gateway.get_name(), gateway_order_id=str(data.get('id') or ''),
            gateway_payment_id=str(data.get('latest_charge') or data.get('id') or ''),
            gateway_metadata={'kind': 'unpaid_trip_retry', 'attempt': count + 1})
        trip.payment_status = 'completed'
        trip.save(update_fields=['payment_status'])
        if trip.driver_id:
            TransactionHistory.objects.create(
                trip_id=trip, user_id=trip.user_id, driver_id=trip.driver_id, amount=payment.amount,
                method='online', payment_gateway=hold.provider,
                user_name=trip.user_id.full_name or trip.user_id.phone_number or '', status='completed')
            from servers.driver.utils import settle_paid_by_platform
            # Already settled when the payment failed: this writes nothing more.
            settle_paid_by_platform(trip, payment.amount_minor)
    logger.info('unpaid trip paid on card retry trip=%s attempt=%s', trip.id, count + 1)
    return 'paid'


def flag_pair(trip):
    """Raise (or extend) a fraud flag when this rider's payments failed repeatedly with this driver."""
    if not trip.driver_id or not trip.user_id_id:
        return None
    since = timezone.now() - timedelta(days=PAIR_WINDOW_DAYS)
    trip_ids = sorted(set(_failed_payments().filter(
        user_id=trip.user_id_id, trip_id__driver_id=trip.driver_id, created_at__gte=since,
    ).values_list('trip_id_id', flat=True)[:100]))
    if len(trip_ids) < PAIR_MIN_FAILURES:
        return None
    from servers.fraud.models import HIGH, MEDIUM
    from servers.fraud.raising import raise_hit
    from servers.fraud.rules import unpaid_pair
    from servers.fraud.rules.base import Hit, clamp_score

    n = len(trip_ids)
    hit = Hit(subject=trip.user_id, severity=HIGH if n >= 3 else MEDIUM, score=clamp_score(40 + 15 * (n - 1)),
              signals=['failed_payments_same_driver'],
              refs={'trip_ids': trip_ids, 'counterpart_user_ids': [trip.driver_id.user_id_id]},
              measures={'failed_payments_same_driver': n})
    flag, outcome = raise_hit(unpaid_pair.RULE, None, hit)
    return outcome


def on_payment_failed(trip):
    """Called once a trip's payment has failed: pay the driver, then look for a repeated pattern."""
    try:
        settle_driver(trip)
    except Exception:  # noqa: BLE001 - the hourly sweep settles it later
        logger.exception('settling unpaid trip %s failed', trip.id)
    try:
        flag_pair(trip)
    except Exception:  # noqa: BLE001 - a flag never stops the payment path
        logger.exception('unpaid pair flag failed trip=%s', trip.id)


def sweep(now=None, limit=200):
    """Hourly: settle every unpaid trip's driver, flag repeated pairs, retry US cards when due."""
    now = now or timezone.now()
    out = {'settled': 0, 'paid': 0, 'declined': 0}
    for trip in unpaid_trips().select_related('driver_id', 'user_id').order_by('id')[:limit]:
        try:
            if settle_driver(trip):
                out['settled'] += 1
            flag_pair(trip)
            result = retry_card(trip, now=now)
            if result in ('paid', 'declined'):
                out[result] += 1
        except Exception:  # noqa: BLE001 - one bad trip never stops the rest
            logger.exception('unpaid trip sweep failed trip=%s', trip.id)
    return out
