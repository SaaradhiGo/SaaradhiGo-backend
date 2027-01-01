"""Completed trips whose online payment failed (Srini's ruling, 15 Nov 2026).

* The driver is paid. A completed trip earns the driver their pay even if the rider's payment
  fails; the platform carries the loss. The trip is settled through the normal settlement
  (`settle_or_defer`, the same ledger rows, statement line and payout as any online trip). Tips
  are separate charges and are credited when they succeed, as before.
* The card is charged. 18 Dec (owner): a US card trip not charged at trip end (no hold, an expired
  hold, a capture that failed short of a hard decline) is charged off-session on the saved card for
  the accepted fare at once, then `MAX_RETRIES` more time `RETRY_AFTER_MINUTES` later (5-minute
  beat); then the unpaid flow below. India's online payments cannot be charged off-session: the
  rider pays again from the trip, through the existing retry.
* Until it is paid the rider cannot book: the booking and the card hold are refused with
  `UNPAID_LAST_TRIP` and "Pay for your last trip" (`refusal_for`). 17 Dec (owner): any unpaid
  online trip blocks (pending, processing or failed), once `UNPAID_BOOKING_GRACE_MINUTES` have
  passed since the trip ended, unless the gateway says it is paid or still being paid.
  18 Dec (owner): only a trip known unpaid blocks. When a payment was attempted and the gateway
  cannot answer, the booking goes ahead and the trip is re-checked (`queue_recheck`).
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
#: US automatic charges: one at trip end, then this many retries, this far apart. The retry
#: lands inside the booking grace, so the block follows the last automatic attempt.
MAX_RETRIES = 1
RETRY_AFTER_MINUTES = 5
#: A rider's own "Pay now" presses per trip: a guard against card testing, not a policy.
RIDER_MAX_ATTEMPTS = 5
#: Stripe decline codes never retried automatically (the card is lost, stolen or refused outright).
HARD_DECLINES = frozenset({'lost_card', 'stolen_card', 'pickup_card', 'fraudulent', 'restricted_card'})
#: An unconfirmable payment is asked about again this often, at most this many times.
RECHECK_EVERY_SECONDS = 120
RECHECK_TRIES = 10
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


def collected_minor(trip):
    """What the rider has already paid online towards this trip's fare: the hold's capture and any
    off-session charge that went through. Tips are their own charges and never count here."""
    from .models import Payment

    rows = Payment.objects.filter(trip_id=trip, status='completed', method='online')
    return sum(int(a or 0) for a in rows.values_list('amount_minor', flat=True))


def amount_due_minor(trip):
    """What is still owed: the fare payable less what was already collected (round 22: a hold that
    did not cover the waiting leaves only the remainder owed)."""
    from .card_hold import _payable_minor

    return max((_payable_minor(trip) or 0) - collected_minor(trip), 0)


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
    card = card_trips_for(user)
    # Without Stripe (the booking socket): a card trip only when it is already known unpaid here.
    trips = checkout_trips_for(user) + (card if include_card else [t for t in card if _known_unpaid(t)])
    trips = [t for t in trips if not in_grace(t, now)]
    return sorted(trips, key=lambda t: (t.completed_at is not None, t.completed_at, t.id), reverse=True)


#: A booking's paid-check gives the gateway this long (connect, read), never the usual 15 s.
CHECK_TIMEOUT = (3, 4)


def _gateway_state(trip):
    """'paid', 'attempting' (the gateway is still taking this payment), 'unpaid', or 'error' (no
    answer: the booking goes ahead and the trip is re-checked). Never under a lock; bounded."""
    from integrations import razorpay_http, stripe_http

    try:
        with razorpay_http.bounded(CHECK_TIMEOUT), stripe_http.bounded(CHECK_TIMEOUT[1]):
            return _card_state(trip) if _is_card_trip(trip) else _india_state(trip)
    except Exception:  # noqa: BLE001 - no answer: never read as unpaid
        logger.warning('unpaid trip gateway check failed trip=%s', trip.id, exc_info=True)
        return 'error'


def _latest_payment(trip):
    from .models import Payment

    return Payment.objects.filter(trip_id=trip).exclude(status='refunded').order_by('-created_at').first()


def _known_unpaid(trip):
    """Unpaid on our own records, with no attempt to ask a gateway about: India, no order was ever
    issued; US, the card was declined and no charge awaits Stripe's answer."""
    if _is_card_trip(trip):
        return trip.payment_status == 'failed' and not _charges(trip).filter(status='pending').exists()
    from servers.payments.orders import order_ids

    payment = _latest_payment(trip)
    return payment is None or not order_ids(payment)


def _india_state(trip, now=None):
    from servers.payments.orders import order_ids
    from servers.payments.payment_gateways.factory import country_for_trip, get_payment_gateway_for_payments
    from servers.payments.views import _settle_payment_if_paid_at_gateway

    payment = _latest_payment(trip)
    gateway = get_payment_gateway_for_payments(country_for_trip(trip))
    ids = order_ids(payment)[:3] if payment is not None else []
    if not ids:
        return 'unpaid'  # no order was ever issued: nothing for the gateway to know
    if not gateway:
        return 'error'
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
    """US: a hold not yet captured is captured now (the overdue sweep usually got there first), and
    charged on the saved card if that fails; captured at Stripe but not here is recorded as paid; a
    charge Stripe never answered is sent again with the same key."""
    from .card_hold import capture_for_trip, refresh
    from .models import CardHold

    if trip.payment_status == 'failed':
        result = retry_card(trip, resend_only=True)
        return {'paid': 'paid', 'in_progress': 'error'}.get(result, 'unpaid')
    hold = CardHold.objects.filter(trip=trip).first()
    if hold is not None and hold.status in (CardHold.CREATED, CardHold.AUTHORISED):
        refresh(hold)
    result = capture_for_trip(trip.id)
    if result in ('captured', 'charged', 'nothing to do'):
        return 'paid' if _trip_paid(trip) else 'unpaid'
    return 'error' if result == 'in_progress' else 'unpaid'


def _trip_paid(trip):
    from servers.ride.models import Trip

    return Trip.objects.filter(pk=trip.pk, payment_status='completed').exists()


def refusal_for(user, *, include_card=True):
    """The booking refusal for a rider with an unpaid trip, or None. Trips are checked newest first
    and the check stops at the first one known or confirmed unpaid; the rest are listed as they
    stand here. The socket passes include_card=False: only card trips known unpaid here, no Stripe."""
    trips = blocking_trips_for(user, include_card=include_card)
    down = False
    for i, trip in enumerate(trips):
        if _known_unpaid(trip):
            return _refusal(trips[i:])
        # One unanswered check per booking: later attempted trips are not asked again.
        state = 'error' if down else _gateway_state(trip)
        if state == 'error':
            down = True
            queue_recheck(trip.id)
        elif state == 'unpaid':
            return _refusal(trips[i:])
    return None


def _recheck_key(trip_id):
    return f'unpaid_recheck:{trip_id}'


def queue_recheck(trip_id):
    """Ask the gateway about this trip again shortly; one chain per trip at a time."""
    from django.core.cache import cache

    if not cache.add(_recheck_key(trip_id), 1, timeout=RECHECK_EVERY_SECONDS * (RECHECK_TRIES + 1)):
        return False
    from .tasks import recheck_unpaid_trip

    transaction.on_commit(lambda: recheck_unpaid_trip.apply_async((trip_id, 1), countdown=RECHECK_EVERY_SECONDS))
    logger.info('unpaid trip re-check queued trip=%s', trip_id)
    return True


def recheck(trip_id, tries=1):
    """The re-check task's body: a paid trip is settled (by the gateway check itself), an unpaid one
    blocks at the next booking, no answer is asked again up to `RECHECK_TRIES` times."""
    from django.core.cache import cache

    from servers.ride.models import Trip

    trip = Trip.objects.select_related('driver_id', 'user_id').filter(pk=trip_id).first()
    state = 'paid' if trip is None or trip.payment_status == 'completed' else _gateway_state(trip)
    if state == 'error' and tries < RECHECK_TRIES:
        from .tasks import recheck_unpaid_trip

        recheck_unpaid_trip.apply_async((trip_id, tries + 1), countdown=RECHECK_EVERY_SECONDS)
    else:
        cache.delete(_recheck_key(trip_id))
    logger.info('unpaid trip re-check trip=%s try=%s state=%s', trip_id, tries, state)
    return state


def _refusal(trips):
    from base.money import to_major_string

    first = trips[0]
    same = [t for t in trips if t.currency == first.currency]
    return {'code': UNPAID_CODE, 'message': UNPAID_MESSAGE,
            **summary(first), 'trip_ids': [t.id for t in trips],
            'total_amount': to_major_string(sum(amount_due_minor(t) for t in same), first.currency),
            'trips': [{'trip_id': t.id, 'amount': to_major_string(amount_due_minor(t), t.currency),
                       'currency': t.currency} for t in trips]}


def blocking_trip_for(user):
    """The newest trip that blocks booking, without asking the gateway (banners, booking options)."""
    trips = blocking_trips_for(user)
    return trips[0] if trips else None


def summary(trip):
    from base.money import to_major_string

    card = _is_card_trip(trip)
    # A card refused outright (lost, stolen...) is never offered again: "Use another card" instead.
    new_card = card and _hard_declined(trip)
    return {'trip_id': trip.id, 'amount': to_major_string(amount_due_minor(trip), trip.currency),
            'currency': trip.currency, 'pay_by': 'card' if card else 'checkout',
            'can_retry_card': card and not new_card and _hold_with_card(trip) is not None,
            'new_card_needed': new_card}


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
    """The card to charge: the trip's hold, else the rider's default saved card (22 Dec), else the
    card saved by their latest hold."""
    from .saved_cards import card_for_trip

    return card_for_trip(trip)


#: Each off-session charge of an unpaid trip is one Payment row of this kind: failed when declined,
#: pending while Stripe has not answered, completed when paid. Its number is Stripe's key.
CHARGE_KIND = 'unpaid_card_charge'


def _charges(trip):
    from .models import Payment

    return Payment.objects.filter(trip_id=trip, gateway_metadata__kind=CHARGE_KIND)


def _due(rows, now, by_rider):
    """Whether another charge may be made now: automatic ones at trip end and `MAX_RETRIES` more,
    `RETRY_AFTER_MINUTES` apart; a rider's up to `RIDER_MAX_ATTEMPTS`."""
    by = 'rider' if by_rider else 'auto'
    mine = [p for p in rows if (p.gateway_metadata or {}).get('by') == by]
    if by_rider:
        return len(mine) < RIDER_MAX_ATTEMPTS
    if not mine:
        return True
    if len(mine) > MAX_RETRIES:
        return False
    return now - mine[-1].created_at >= timedelta(minutes=RETRY_AFTER_MINUTES)


def _hard_declined(trip):
    """A capture or charge of this trip was refused outright (lost, stolen...): no automatic charge."""
    from .models import Payment

    metas = Payment.objects.filter(trip_id=trip).values_list('gateway_metadata', flat=True)
    return any((m or {}).get('decline_code') in HARD_DECLINES for m in metas)


def _checkout_open(trip):
    """The rider opened checkout for this trip within the hour ("Use another card"): no automatic
    charge races it."""
    from .models import Payment

    # In Python: excluding a JSON key also drops rows without the key on some databases.
    rows = (Payment.objects.filter(trip_id=trip, status__in=('pending', 'processing'),
                                   created_at__gte=timezone.now() - timedelta(hours=1))
            .exclude(gateway_order_id__isnull=True).exclude(gateway_order_id='')
            .values_list('gateway_metadata', flat=True))
    return any((m or {}).get('kind') != CHARGE_KIND for m in rows)


#: Never charged to a card automatically: the rider chose to pay another way.
NOT_CARD_METHODS = ('cash', 'deferred', 'wallet')


def accepted_fare_minor(trip):
    """The fare the rider accepted at booking: the amount held on the card, else the locked quote."""
    from .models import CardHold

    hold = CardHold.objects.filter(trip=trip).first()
    if hold is not None and hold.amount_minor:
        return hold.amount_minor
    return trip.estimated_fare_minor or 0


def auto_charge_cap_minor(trip):
    """The most an automatic charge may take in all: the accepted fare plus the waiting charge the
    rider ran up at pickup (round 22, owner: waiting above the hold is charged) plus the cancellation
    fees this trip carries from an earlier cancel (the hold is the quote only; round 22 found a
    carried fee never charged), less what the card already paid."""
    from servers.ride.cancellation_penalty import dues_minor

    extra = int(trip.waiting_minor or 0) + int(dues_minor(trip) or 0)
    return max(accepted_fare_minor(trip) + extra - collected_minor(trip), 0)


def remainder_to_charge_minor(trip):
    """What an automatic charge still has to take before the trip counts as paid: the amount due,
    at most the accepted fare plus the waiting and carried fees (the rest of a higher final fare is the platform's,
    as before). Zero means paid."""
    return min(amount_due_minor(trip), auto_charge_cap_minor(trip))


def retry_card(trip, *, now=None, by_rider=False, resend_only=False):
    """Charge the trip's saved card off-session: 'paid', 'declined', 'in_progress' (Stripe's answer
    is unknown; the same charge, card and key go again next time), 'not_due' or 'no_card'. The row
    is made and recorded under the trip lock; Stripe is called outside it."""
    from .card_hold import _gateway, clear_hold_before_charge, refresh, unclear

    now = now or timezone.now()
    gateway = _gateway()
    if gateway is None or trip.currency != 'USD':
        return 'no_card'  # US card trips only: an India trip is never charged to a card
    row = _pending_charge(trip)
    if row is not None and now - row.created_at >= timedelta(hours=STALE_CHARGE_HOURS):
        return _settle_stale_charge(trip, row, gateway)
    if row is None:
        if resend_only:
            return 'not_due'
        hold = _hold_with_card(trip)
        if hold is not None and not hold.payment_method_id:
            refresh(hold)
        if hold is None or not hold.payment_method_id:
            return 'no_card'
        result = _may_charge(trip, now, by_rider)
        if result is None:
            result = clear_hold_before_charge(trip, gateway)
        if result is not None:
            return result
        row, result = _claim_charge(trip, now, by_rider, hold, gateway)
        if row is None:
            return result
    meta = row.gateway_metadata
    ref = _charge_ref(trip, row)
    data = gateway.charge_saved(meta['customer_id'], meta['payment_method_id'], row.amount_minor,
                                currency=trip.currency, reference=ref,
                                metadata={'trip_id': trip.id, 'kind': 'unpaid_trip', 'charge_ref': ref})
    if unclear(data):
        logger.warning('unpaid trip card charge unanswered trip=%s attempt=%s', trip.id, meta['attempt'])
        return 'in_progress'
    return _record_answer(trip, row.pk, data)


#: Stripe keeps an idempotency key for 24 hours: a charge still unanswered this long is looked up
#: at Stripe instead of being sent again (a resend would be a new charge).
STALE_CHARGE_HOURS = 23


def _charge_ref(trip, row):
    return f'trip_charge_{trip.id}_{row.gateway_metadata["attempt"]}'


def _look_up(trip, row, gateway):
    """Stripe's intent for this row's charge: search, then the customer's list (search lags); {} when
    neither has it, None when Stripe does not answer."""
    ref = _charge_ref(trip, row)
    found = gateway.find_charge(ref)
    if found == {}:
        since = int((row.created_at - timedelta(minutes=5)).timestamp())
        found = gateway.list_charge(row.gateway_metadata.get('customer_id'), since, ref)
    return found


def _settle_on_paid_trip(trip, row, gateway, now):
    """A pending charge on a trip paid another way: refunded in full if it went through, closed if
    Stripe never made it (after a day), left alone otherwise, with a Finance alert after a day."""
    found = _look_up(trip, row, gateway)
    stale = now - row.created_at >= timedelta(hours=STALE_CHARGE_HOURS)
    if found is None or (found == {} and not stale) or (found or {}).get('status') == 'processing':
        if found is None and stale:
            _alert(trip, 'FINANCE_CARD_CHARGE_UNCONFIRMED', row.amount_minor,
                   f'card charge unconfirmed for a day (attempt {row.gateway_metadata["attempt"]})')
        return 'in_progress'
    return _record_answer(trip, row.pk, found or {'decline_code': 'not_found'}, refund_late=True)


def _settle_stale_charge(trip, row, gateway):
    """A charge with no clear answer for a day: paid if Stripe has it, closed as failed if Stripe has
    none (the next attempt follows the usual limits), and left alone with a Finance alert if Stripe
    cannot say."""
    found = _look_up(trip, row, gateway)
    if found is None:
        _alert(trip, 'FINANCE_CARD_CHARGE_UNCONFIRMED', row.amount_minor,
               f'card charge unconfirmed for a day (attempt {row.gateway_metadata["attempt"]})')
        return 'in_progress'
    if found.get('status') == 'processing':
        return 'in_progress'
    return _record_answer(trip, row.pk, found or {'decline_code': 'not_found'})


def _alert(trip, kind, amount_minor, what):
    """One critical Finance alert per trip and kind (raise_alert keeps one open per source)."""
    from base import refs
    from base.money import format_minor
    from servers.command_centre import models as cc
    from servers.command_centre.services import raise_alert
    from servers.payments.unsettled import city_node_of

    city = city_node_of(trip)
    logger.error('%s trip=%s amount_minor=%s', what, trip.id, amount_minor)
    raise_alert(getattr(cc, kind), severity=cc.CRITICAL,
                title=f'{refs.trip_ref(trip)}: {what}, {format_minor(amount_minor, trip.currency)}'[:200],
                payload={'trip_id': trip.id, 'amount_minor': amount_minor, 'currency': trip.currency,
                         'city': city.code if city is not None else None},
                source_type='card_charge', source_id=trip.id, city=city)


def _pending_charge(trip):
    return _charges(trip).filter(status='pending').order_by('id').first()


def _may_charge(trip, now, by_rider):
    """None when a new charge may be made, else why not ('paid', 'not_due' or 'no_card')."""
    if _trip_paid(trip):
        return 'paid'
    if _hard_declined(trip):
        return 'new_card' if by_rider else 'not_due'
    if not by_rider and ((trip.payment_method or '').lower() in NOT_CARD_METHODS or _checkout_open(trip)):
        return 'not_due'
    if not _due(list(_charges(trip).filter(status='failed').order_by('id')), now, by_rider):
        return 'not_due'
    return None


def _claim_charge(trip, now, by_rider, hold, gateway):
    """(row, None): a pending charge row made under the trip lock, naming the card it will charge;
    or (None, why) when the trip was paid or another run claimed a charge first."""
    from servers.ride.models import Trip

    from .models import Payment

    with transaction.atomic():
        locked = Trip.objects.select_for_update(of=('self',)).get(pk=trip.pk)
        if locked.payment_status == 'completed':
            return None, 'paid'
        rows = list(_charges(locked))
        if any(p.status == 'pending' for p in rows):
            return None, 'in_progress'
        if _may_charge(locked, now, by_rider) is not None:
            return None, 'not_due'
        amount = amount_due_minor(locked)
        amount = amount if by_rider else min(amount, auto_charge_cap_minor(locked))
        if amount <= 0:
            return None, 'no_card'
        # Round 22: the fare already paid (the hold's capture), so this charge is the remainder.
        purpose = Payment.REMAINDER if collected_minor(locked) > 0 else Payment.FARE
        if Payment.objects.filter(trip_id=locked, status='completed', purpose=purpose).exists():
            logger.error('card charge refused: a %s payment is already recorded trip=%s', purpose, locked.id)
            return None, 'not_due'
        row = Payment.objects.create(
            trip_id=locked, user_id=locked.user_id, amount_minor=amount, method='online', status='pending',
            payment_gateway=gateway.get_name(), purpose=purpose,
            gateway_metadata={'kind': CHARGE_KIND, 'attempt': len(rows) + 1, 'by': 'rider' if by_rider else 'auto',
                              'customer_id': hold.customer_id, 'payment_method_id': hold.payment_method_id,
                              'provider': hold.provider})
    return row, None


def _record_answer(trip, row_id, data, *, refund_late=False):
    """Stripe answered the charge in `row_id`: record it under the trip lock, once. With
    `refund_late`, a charge that went through after the trip was paid is refunded (AUDIT 27.75)."""
    from servers.ride.models import Trip

    from .models import Payment

    with transaction.atomic():
        trip = Trip.objects.select_for_update(of=('self',)).select_related('driver_id', 'user_id').get(pk=trip.pk)
        row = Payment.objects.get(pk=row_id)
        attempt = row.gateway_metadata['attempt']
        if row.status != 'pending':
            return 'paid' if row.status == 'completed' else 'declined'  # another run recorded it
        if not data or data.get('status') != 'succeeded':
            row.status = 'failed'
            row.gateway_metadata = {**row.gateway_metadata, 'decline_code': (data or {}).get('decline_code', '')}
            row.save(update_fields=['status', 'gateway_metadata'])
            logger.warning('unpaid trip card charge declined trip=%s attempt=%s', trip.id, attempt)
            return 'declined'
        late = trip.payment_status == 'completed'
        if late and refund_late:
            _refund_late_charge(row, data)
        else:
            _record_charge(trip, row, data)
    if late:  # paid another way meanwhile: never kept silently
        _alert(trip, 'FINANCE_CARD_CHARGED_AFTER_PAID', row.amount_minor,
               'card charged after the trip was paid' + ('; refunding' if refund_late else ''))
    logger.info('unpaid trip paid on card charge trip=%s attempt=%s', trip.id, attempt)
    return 'paid'


def _refund_late_charge(row, data):
    """Inside the trip lock: the row never stands for the trip; the late-paid path refunds the
    charge in full after the commit and tracks the refund on its alert."""
    from . import late_paid

    row.status = 'failed'
    row.gateway_order_id = str(data.get('id') or '')
    row.gateway_payment_id = str(data.get('latest_charge') or data.get('id') or '')
    row.save(update_fields=['status', 'gateway_order_id', 'gateway_payment_id'])
    late_paid.record(row, gateway_name=row.payment_gateway, gateway_payment_id=row.gateway_payment_id,
                     source='card_charge_sweep')


def _record_charge(trip, payment, data):
    from servers.driver.utils import settle_paid_by_platform

    from .models import TransactionHistory

    payment.status = 'completed'
    payment.gateway_order_id = str(data.get('id') or '')
    payment.gateway_payment_id = str(data.get('latest_charge') or data.get('id') or '')
    payment.save()
    if trip.payment_status == 'completed':
        return
    if trip.driver_id:
        TransactionHistory.objects.create(
            trip_id=trip, user_id=trip.user_id, driver_id=trip.driver_id, amount=payment.amount,
            method='online', payment_gateway=payment.gateway_metadata.get('provider') or payment.payment_gateway,
            user_name=trip.user_id.full_name or trip.user_id.phone_number or '', status='completed')
        # Already settled when the payment failed (or at the hold's capture): this writes nothing more.
        settle_paid_by_platform(trip, payment.amount_minor)
    if remainder_to_charge_minor(trip) > 0:
        return  # part paid (a capped automatic charge): the trip stays open for the rest
    trip.payment_status = 'completed'
    trip.save(update_fields=['payment_status'])  # the receipt follows (ride.receipt_on_payment)


def charge_due_cards(now=None, limit=100):
    """5-minute beat: the automatic retry of recent US card trips not charged at trip end."""
    from servers.ride.models import Trip

    now = now or timezone.now()
    trips = (Trip.objects.filter(status_id__status_code='completed', payment_status='failed', currency='USD',
                                 completed_at__gte=now - timedelta(days=1))
             .exclude(end_rule='platform_funded').exclude(payment_method__in=NOT_CARD_METHODS)
             .order_by('completed_at', 'id')[:limit])
    out = {}
    for trip in trips:
        try:
            result = retry_card(trip, now=now)
        except Exception:  # noqa: BLE001 - one bad trip never stops the rest
            logger.exception('unpaid trip card charge failed trip=%s', trip.id)
            result = 'error'
        if result != 'not_due':
            out[result] = out.get(result, 0) + 1
    _settle_paid_trip_charges(now, out, limit)
    return out


def _settle_paid_trip_charges(now, out, limit):
    """Pending saved-card charges on US trips paid another way (last week): settled, never resent."""
    from .card_hold import _gateway
    from .models import Payment

    gateway = _gateway()
    if gateway is None:
        return
    rows = (Payment.objects.filter(status='pending', trip_id__payment_status='completed', trip_id__currency='USD',
                                   created_at__gte=now - timedelta(days=7))
            .select_related('trip_id').order_by('created_at', 'id')[:limit])
    for row in rows:
        if (row.gateway_metadata or {}).get('kind') != CHARGE_KIND:
            continue
        try:
            result = 'late_' + _settle_on_paid_trip(row.trip_id, row, gateway, now)
        except Exception:  # noqa: BLE001 - one bad row never stops the rest
            logger.exception('late card charge settle failed payment=%s', row.pk)
            result = 'late_error'
        out[result] = out.get(result, 0) + 1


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
