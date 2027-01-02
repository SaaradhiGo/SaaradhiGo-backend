"""Card payments held at booking and captured at trip end; tips (14 Nov, USA from day 1).

Where cash is not allowed (Idaho Code 49-3712) the rider pays in the app. The flow:

1. Fares: the rider sees a locked quote (`ride.quotes`).
2. Hold:  POST /payments/card/hold/ {quote_id} -> a Stripe PaymentIntent for exactly the quoted
          fare, `capture_method=manual`, Apple Pay, Google Pay and cards (automatic payment
          methods), saved to the rider's Stripe customer for the tip. The browser confirms it with
          Stripe.js; the card never reaches this server. The hold is `authorised` once Stripe says
          `requires_capture`.
3. Book:  the booking socket links the hold to the trip (`link_to_trip`).
4. End:   at completion the trip's payable amount (never more than the hold) is captured
          (`capture_for_trip`, a task after commit) and the trip settles as any online payment.
          A failed capture leaves the trip `failed`; the driver is paid all the same and the saved
          card is charged for the accepted fare (`payments.unpaid`, rulings of 15 Nov and 18 Dec).
5. Cancel: an uncaptured hold is released.
6. Tip:   POST /ride/trips/<id>/tip/ {percent | amount} after the trip, charged off-session to the
          saved card; 100% is credited to the driver (`WalletTransaction` purpose `tip`).
"""
import logging
from decimal import ROUND_HALF_UP, Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from base.utils import error_response as _error_response, success_response

logger = logging.getLogger(__name__)

TIP_PURPOSE = 'tip'
#: A tip is at most the fare (a fat-finger guard, not a policy) and at least one minor unit.
TIP_MAX_OF_FARE = Decimal('1.00')


def error_response(*, code, message, status, field=''):
    return _error_response(code=code, message=message, field=field, issue=message, status=status)


def _gateway():
    """Stripe when configured for the US; on QA without keys, the fake card processor."""
    from integrations.payments.fake_card import FakeCardGateway, allowed
    from servers.payments.payment_gateways.factory import get_payment_gateway_for_payments

    gw = get_payment_gateway_for_payments('US')
    if gw and gw.get_name() == 'stripe':
        return gw
    return FakeCardGateway() if allowed() else None


def card_available(country):
    """Card payment can be offered in this country (Stripe, or the QA fake)."""
    return str(country or '').upper() == 'US' and _gateway() is not None


def _customer_for(user, gateway):
    """The rider's Stripe customer: the one their saved cards or holds use, else created."""
    from .saved_cards import customer_for

    return customer_for(user, gateway)


def create_hold(user, quote_id):
    """`(hold, None)` or `(None, (code, message))`; UNPAID_LAST_TRIP adds the refusal's details."""
    from servers.ride import quotes

    from .models import CardHold

    quote = quotes.cache.get(quotes.KEY.format(quote_id)) if quote_id else None
    if quote is None or (quote['rider_id'] is not None and quote['rider_id'] != user.id):
        return None, ('QUOTE_EXPIRED', 'This fare has expired. Get a new one.')
    from .unpaid import refusal_for
    unpaid = refusal_for(user)
    if unpaid is not None:
        return None, (unpaid['code'], unpaid['message'], unpaid)
    fare = quote['fare']
    currency = str(fare.get('currency') or '').upper()
    gateway = _gateway()
    if gateway is None or currency != 'USD':
        return None, ('CARD_UNAVAILABLE', 'Card payment is not available here yet.')
    from base.money import to_minor

    amount_minor = to_minor(Decimal(str(fare['total_fare'])), currency)
    customer = _customer_for(user, gateway)
    if not customer:
        return None, ('CARD_UNAVAILABLE', 'We could not reach the card processor. Try again.')
    # One Stripe key per attempt: after a release (no driver, a closed sheet) the same locked quote
    # must get a fresh intent, not Stripe's cancelled one again (16 Nov, emulator).
    ended = CardHold.objects.filter(user=user, quote_id=quote_id,
                                    status__in=(CardHold.RELEASED, CardHold.FAILED)).count()
    intent = gateway.create_hold(amount_minor, currency=currency, customer_id=customer,
                                 reference=f'hold_{user.id}_{quote_id}' + (f'_{ended}' if ended else ''),
                                 metadata={'quote_id': quote_id, 'rider_id': user.id})
    if not intent:
        return None, ('CARD_UNAVAILABLE', 'We could not reach the card processor. Try again.')
    fake = gateway.get_name() == 'fake_card'
    hold, _ = CardHold.objects.get_or_create(intent_id=intent['id'], defaults={
        'user': user, 'provider': gateway.get_name(), 'amount_minor': amount_minor, 'currency': currency,
        'quote_id': quote_id, 'customer_id': customer,
        # The QA fake authorises at once (no browser step); Stripe waits for the browser.
        'status': CardHold.AUTHORISED if fake else CardHold.CREATED,
        'payment_method_id': 'pm_fake_visa_4242' if fake else ''})
    hold.test_mode = fake
    hold.client_secret = intent.get('client_secret')
    return hold, None


def refresh(hold):
    """Read the intent's state from Stripe (money moves on Stripe's word only)."""
    gateway = _gateway()
    data = gateway.get_intent(hold.intent_id) if gateway else None
    if not data:
        return hold
    state = data.get('status')
    fields = []
    if data.get('payment_method') and data['payment_method'] != hold.payment_method_id:
        hold.payment_method_id = str(data['payment_method'])
        fields.append('payment_method_id')
    new = {'requires_capture': hold.AUTHORISED, 'succeeded': hold.CAPTURED,
           'canceled': hold.RELEASED}.get(state)
    if new and new != hold.status:
        hold.status = new
        fields.append('status')
    if fields:
        hold.save(update_fields=fields + ['updated_at'])
    return hold


def link_to_trip(user, hold_id, trip):
    """Attach an authorised hold to the trip just booked. Returns an error string or None."""
    from .models import CardHold

    with transaction.atomic():
        hold = CardHold.objects.select_for_update().filter(pk=hold_id, user=user).first()
        if hold is None or hold.trip_id is not None:
            return 'This card hold cannot be used. Confirm your card again.'
        if hold.status != CardHold.AUTHORISED:
            refresh(hold)
        if hold.status != CardHold.AUTHORISED:
            return 'Your card has not been confirmed yet.'
        payable = _payable_minor(trip)
        if payable and payable > hold.amount_minor:
            return 'The fare is more than the amount held on your card. Confirm again.'
        hold.trip = trip
        hold.save(update_fields=['trip', 'updated_at'])
    return None


def _payable_minor(trip):
    from servers.promotions.rider_promos import payable

    from base.money import to_minor

    amount = payable(trip)
    return to_minor(Decimal(str(amount)), trip.currency) if amount else 0


def capture_for_trip(trip_id):
    """Capture the held amount for a completed trip and settle it. Idempotent: the same Stripe
    idempotency key and amount every time, and a trip paid here is never marked failed."""
    from servers.ride.models import Trip

    from .models import CardHold

    trip = Trip.objects.select_related('driver_id', 'user_id').filter(pk=trip_id).first()
    hold = CardHold.objects.filter(trip_id=trip_id).first()
    if trip is not None and hold is None:
        return _no_hold(trip)
    if trip is None:
        return 'nothing to do'
    gateway = _gateway()
    amount = min(_payable_minor(trip), hold.amount_minor)
    if hold.status == CardHold.CAPTURED:
        if trip.payment_status == 'completed':
            return 'nothing to do'
        # Captured at Stripe, never recorded here (a lost reply): settle it as a capture, at what
        # Stripe actually took (review of #478: the recorded amount now decides the remainder).
        captured = hold.captured_minor
        if not captured and gateway:
            captured = _received(gateway.get_intent(hold.intent_id), amount)
        return _then_remainder(trip, _record_capture(trip_id, hold, captured or amount, {}, gateway))
    data = gateway.capture_hold(hold.intent_id, amount, reference=f'capture_trip_{trip.id}') if gateway else None
    if not data or data.get('status') != 'succeeded':
        seen = gateway.get_intent(hold.intent_id) if gateway else None
        if seen and seen.get('status') == 'succeeded':
            data = seen  # another run's capture, or a lost reply: Stripe has the money
        elif unclear(data):
            # Stripe's idempotency 409 (a concurrent capture in flight), a 5xx or no answer at all:
            # not a decline. Never mark the trip failed (nor raise a false fraud-pair flag); the overdue
            # sweep captures again with the same key.
            logger.info('card capture not settled yet trip=%s', trip.id)
            return 'in_progress'
    if data and data.get('status') == 'succeeded':
        return _then_remainder(trip, _record_capture(trip_id, hold, _received(data, amount), data, gateway))
    from .unpaid import HARD_DECLINES

    result = _record_failure(trip_id, hold, amount, data, gateway)
    if result == 'failed' and (data or {}).get('decline_code') not in HARD_DECLINES:
        return _charge_saved_card(trip)
    return result


def _received(data, fallback):
    """What Stripe says it captured (`amount_received`), else the amount we asked for."""
    try:
        return int((data or {}).get('amount_received') or 0) or fallback
    except (TypeError, ValueError):
        return fallback


#: `_record_capture`'s answer when the hold was captured but the trip still owes more (the
#: waiting charge, added at the end, above the hold): the rest is charged on the saved card.
CAPTURED_PART = 'captured_part'


def _then_remainder(trip, result):
    """Round 22 (owner): what the hold could not cover (waiting above the quote) is charged to
    the saved card at once as a second charge; a decline puts the trip in the normal unpaid flow
    for that remainder only (`unpaid.amount_due_minor`)."""
    if result != CAPTURED_PART:
        return result
    return _charge_saved_card(trip)


def _charge_saved_card(trip):
    """18 Dec (owner): not charged at trip end, so the saved card is charged off-session now
    ('charged'); else the trip stays failed and the 5-minute beat makes the one retry."""
    from .unpaid import retry_card

    try:
        result = retry_card(trip)
    except Exception:  # noqa: BLE001 - the beat retries; the trip is already in the unpaid flow
        logger.exception('card charge after trip end failed trip=%s', trip.id)
        return 'failed'
    # No answer from Stripe: the charge may have gone through, so the trip is not known unpaid.
    return {'paid': 'charged', 'in_progress': 'in_progress'}.get(result, 'failed')


def unclear(data):
    """Stripe's answer leaves the outcome unknown: resend the same request (same key), never a new one."""
    return bool(data) and bool(data.get('transport') or data.get('conflict') or data.get('unknown'))


def clear_hold_before_charge(trip, gateway):
    """Before the saved card is charged, the trip's own hold must be neither captured nor still
    authorised at Stripe: None to go ahead, 'paid' when the hold was (or now is) captured, and
    'in_progress' when Stripe cannot say (the next run asks again)."""
    from .models import CardHold, Payment

    hold = CardHold.objects.filter(trip=trip).first()
    if hold is None or not hold.intent_id:
        return None
    if hold.status == CardHold.CAPTURED and Payment.objects.filter(
            trip_id=trip, gateway_order_id=hold.intent_id, status='completed').exists():
        return None  # captured AND recorded: only the remainder is left to charge
    # Captured per Stripe but not recorded here (refresh() saw it, review of #472): ask Stripe and
    # record the capture below, never charge the fare again.
    seen = gateway.get_intent(hold.intent_id)
    if not seen:
        return 'in_progress'
    amount = min(_payable_minor(trip), hold.amount_minor)
    if seen.get('status') == 'succeeded':
        result = _record_capture(trip.id, hold, seen.get('amount_received') or amount, seen, gateway)
        return None if result == CAPTURED_PART else 'paid'
    if seen.get('status') != 'requires_capture':
        return None
    data = gateway.capture_hold(hold.intent_id, amount, reference=f'capture_trip_{trip.id}')
    if data and data.get('status') == 'succeeded':
        result = _record_capture(trip.id, hold, amount, data, gateway)
        return None if result == CAPTURED_PART else 'paid'
    if not data or unclear(data) or not gateway.release_hold(hold.intent_id):
        return 'in_progress'
    hold.status = CardHold.RELEASED
    hold.save(update_fields=['status', 'updated_at'])
    return None


def _locked_payment(trip, hold, amount, gateway):
    from .models import Payment

    payment = Payment.objects.select_for_update().filter(trip_id=trip, gateway_order_id=hold.intent_id).first()
    if payment is None:
        payment = Payment.objects.create(trip_id=trip, user_id=trip.user_id, amount_minor=amount,
                                         method='online', status='pending',
                                         payment_gateway=gateway.get_name() if gateway else hold.provider,
                                         gateway_order_id=hold.intent_id)
    return payment


def _record_failure(trip_id, hold, amount, data, gateway):
    from servers.ride.models import Trip

    from .models import CardHold

    with transaction.atomic():
        trip = Trip.objects.select_for_update(of=('self',)).select_related('driver_id', 'user_id').get(pk=trip_id)
        if trip.payment_status == 'completed':
            return 'captured'  # a concurrent run captured it: never mark a paid trip failed
        payment = _locked_payment(trip, hold, amount, gateway)
        payment.status = 'failed'
        payment.gateway_metadata = {**(payment.gateway_metadata or {}), 'capture_error':
                                    (data or {}).get('error', 'no answer'),
                                    'decline_code': (data or {}).get('decline_code', '')}
        payment.save(update_fields=['status', 'gateway_metadata'])
        hold.status = CardHold.FAILED
        hold.save(update_fields=['status', 'updated_at'])
        trip.payment_status = 'failed'
        trip.save(update_fields=['payment_status'])
        logger.error('card capture failed trip=%s', trip.id)
        # 15 Nov ruling: the driver is still paid; the card is retried (payments.unpaid).
        from .unpaid import on_payment_failed
        failed_trip = trip
        transaction.on_commit(lambda: on_payment_failed(failed_trip))
    return 'failed'


def _record_capture(trip_id, hold, amount, data, gateway):
    from servers.ride.models import Trip

    from .models import CardHold, TransactionHistory

    from .unpaid import remainder_to_charge_minor

    with transaction.atomic():
        trip = Trip.objects.select_for_update(of=('self',)).select_related('driver_id', 'user_id').get(pk=trip_id)
        if trip.payment_status == 'completed':
            return 'captured'
        payment = _locked_payment(trip, hold, amount, gateway)
        if payment.status != 'completed':  # recorded once: a later run only looks at what is left
            payment.gateway_payment_id = str(data.get('latest_charge') or hold.intent_id)
            payment.status = 'completed'
            # Round 22 re-run: trip end already wrote this row at the FINAL fare (ride/utils.py).
            # It records what the card actually gave, so waiting above the hold stays owed.
            payment.amount_minor = amount
            payment.save(update_fields=['gateway_payment_id', 'status', 'amount_minor'])
            hold.status = CardHold.CAPTURED
            hold.captured_minor = amount
            if data.get('payment_method'):
                hold.payment_method_id = str(data['payment_method'])
            hold.save(update_fields=['status', 'captured_minor', 'payment_method_id', 'updated_at'])
            if trip.driver_id:
                TransactionHistory.objects.create(
                    trip_id=trip, user_id=trip.user_id, driver_id=trip.driver_id, amount=payment.amount,
                    method='online', payment_gateway=hold.provider,
                    user_name=trip.user_id.full_name or trip.user_id.phone_number or '', status='completed')
                # The driver is settled on the whole trip (waiting included) whatever the card paid:
                # on a trip first settled as cash, the platform now owes the driver the whole payable
                # (the remainder is the platform's to collect; review of #478).
                from servers.driver.utils import settle_paid_by_platform
                settle_paid_by_platform(trip, max(payment.amount_minor, _payable_minor(trip)))
        if remainder_to_charge_minor(trip) > 0:
            # Round 22: the hold did not cover the fare (waiting above the quote). Open until the
            # remainder is charged, so the usual unpaid flow (retry, "Pay now", booking block) has it.
            if trip.payment_status != 'failed':
                trip.payment_status = 'failed'
                trip.save(update_fields=['payment_status'])
            return CAPTURED_PART
        trip.payment_status = 'completed'
        trip.save(update_fields=['payment_status'])
    return 'captured'


def capture_overdue_holds(now=None, limit=100):
    """Beat: capture every completed trip's hold still authorised past the booking grace, so a
    booking rarely has to ask Stripe. Same idempotency key and amount as the trip-end capture."""
    from datetime import timedelta

    from servers.ride.models import Trip

    from .models import CardHold
    from .unpaid import grace_minutes

    cutoff = (now or timezone.now()) - timedelta(minutes=grace_minutes())
    from django.db.models import Q

    # RELEASED: an expired hold, charged on the saved card instead. No hold at all (22 Dec): a card
    # trip charged to the saved card, whose trip-end task was lost.
    with_hold = Q(card_hold__status__in=(CardHold.CREATED, CardHold.AUTHORISED, CardHold.CAPTURED,
                                         CardHold.RELEASED))
    # Only recent ones (never a backlog from before saved cards). Two days: a charge still unanswered
    # after 23 hours is looked up at Stripe (unpaid._settle_stale_charge) inside this window.
    saved_card = (Q(card_hold__isnull=True, currency='USD', payment_method__iexact='card',
                    completed_at__gte=(now or timezone.now()) - timedelta(days=2))
                  & ~Q(end_rule='platform_funded'))
    trip_ids = (Trip.objects.filter(with_hold | saved_card, status_id__status_code='completed',
                                    completed_at__lte=cutoff, payment_status__in=('pending', 'processing'))
                .order_by('completed_at', 'id').values_list('id', flat=True)[:limit])  # oldest due first
    out = {}
    for trip_id in trip_ids:
        try:
            result = capture_for_trip(trip_id)
        except Exception:  # noqa: BLE001 - one bad hold never stops the rest
            logger.exception('overdue hold capture failed trip=%s', trip_id)
            result = 'error'
        out[result] = out.get(result, 0) + 1
        if result not in ('captured', 'charged', 'nothing to do'):
            _count_stuck_capture(trip_id, result)
    return out


#: Sweeps (5 minutes apart) a hold may fail before Finance is alerted: 30 minutes.
CAPTURE_STUCK_AFTER = 6


def _count_stuck_capture(trip_id, result):
    """One more failed sweep for this trip's hold; at `CAPTURE_STUCK_AFTER`, one critical alert."""
    from django.core.cache import cache

    key = f'card_capture_stuck:{trip_id}'
    cache.add(key, 0, timeout=7 * 24 * 3600)
    try:
        attempts = cache.incr(key)
    except ValueError:  # evicted between add and incr
        cache.set(key, 1, timeout=7 * 24 * 3600)
        attempts = 1
    if attempts != CAPTURE_STUCK_AFTER:
        return
    from base import refs
    from servers.command_centre.models import CRITICAL, FINANCE_CARD_CAPTURE_STUCK
    from servers.command_centre.services import raise_alert
    from servers.payments.unsettled import city_node_of
    from servers.ride.models import Trip

    trip = Trip.objects.get(pk=trip_id)
    logger.error('card capture stuck trip=%s attempts=%s last=%s', trip_id, attempts, result)
    city = city_node_of(trip)
    raise_alert(FINANCE_CARD_CAPTURE_STUCK, severity=CRITICAL,
                title=f'{refs.trip_ref(trip)}: card not captured after {attempts} tries'[:200],
                payload={'trip_id': trip_id, 'attempts': attempts, 'last_result': result,
                         'city': city.code if city is not None else None},
                source_type='card_capture', source_id=trip_id, city=city)


def _no_hold(trip):
    """A US card trip that ended with no hold: the accepted fare is charged to the rider's saved card
    now (22 Dec, owner: card saved once, charged at trip end). Only a decline (or no card) puts the
    trip in the unpaid flow (driver paid, one automatic retry by the 5-minute beat, then the rider
    pays it). No answer from Stripe is not a decline: the trip stays pending and the overdue sweep
    sends the same charge again with the same key. Trip 226 (16 Nov) and payments.unpaid (18 Dec)
    are the history."""
    from servers.ride.models import Trip

    if trip.currency != 'USD' or (trip.payment_method or '').lower() != 'card':
        return 'nothing to do'
    with transaction.atomic():
        trip = Trip.objects.select_for_update(of=('self',)).get(pk=trip.pk)
        if trip.payment_status in ('completed', 'failed') or trip.status_id.status_code != 'completed':
            return 'nothing to do'
    result = _charge_saved_card(trip)
    if result == 'in_progress':
        logger.info('card charge at trip end not answered yet trip=%s', trip.id)
        return result
    with transaction.atomic():
        trip = Trip.objects.select_for_update(of=('self',)).get(pk=trip.pk)
        _supersede_placeholder(trip)
        if result == 'charged' or trip.payment_status == 'completed':
            return 'charged'
        if trip.payment_status != 'failed':
            trip.payment_status = 'failed'
            trip.save(update_fields=['payment_status'])
            from .unpaid import on_payment_failed
            transaction.on_commit(lambda: on_payment_failed(trip))
    logger.warning('card trip not charged at trip end trip=%s result=%s', trip.id, result)
    return result


def _supersede_placeholder(trip):
    """The completion's pending online row (no gateway order) is replaced by the charge's own row:
    closed as a system switch, so it is never read as a failed payment (fraud pair) nor as open."""
    from .models import Payment
    from .unpaid import CHARGE_KIND

    rows = (Payment.objects.filter(trip_id=trip, status='pending').exclude(method='cash')
            .values_list('pk', 'gateway_metadata'))
    # In Python: excluding a JSON key also drops rows without the key on some databases.
    ids = [pk for pk, meta in rows if (meta or {}).get('kind') != CHARGE_KIND]
    Payment.objects.filter(pk__in=ids).update(status='failed', switch_reason='system_error')


def release_for_trip(trip):
    """A cancelled trip's uncaptured hold is released (the rider is never charged for it)."""
    from .models import CardHold

    hold = CardHold.objects.filter(trip=trip, status__in=(CardHold.CREATED, CardHold.AUTHORISED)).first()
    if hold is None:
        return False
    gateway = _gateway()
    if gateway and gateway.release_hold(hold.intent_id):
        hold.status = CardHold.RELEASED
        hold.save(update_fields=['status', 'updated_at'])
        return True
    return False


# ---------------------------------------------------------------------------
# Tips
# ---------------------------------------------------------------------------

def tip_amount_minor(trip, *, percent=None, amount=None):
    from base.money import to_minor

    fare = _payable_minor(trip)
    if percent is not None:
        value = (Decimal(fare) * Decimal(str(percent)) / Decimal(100)).quantize(Decimal('1'), ROUND_HALF_UP)
        return int(value)
    return to_minor(Decimal(str(amount)), trip.currency)


def give_tip(user, trip, *, percent=None, amount=None):
    """`(tip, None)` or `(None, (code, message, http))`. 100% goes to the driver."""
    from servers.pricing.regulation import rules_for_zone

    from .models import CardHold, Tip

    rules = rules_for_zone(getattr(trip, 'zone', None))
    if not rules['tips_enabled']:
        return None, ('TIPS_OFF', 'Tips are not offered here.', 409)
    if (trip.status_id.status_code if trip.status_id else '') != 'completed' or trip.driver_id is None:
        return None, ('NOT_COMPLETED', 'You can tip once the trip has ended.', 409)
    if Tip.objects.filter(trip=trip, status=Tip.SUCCEEDED).exists():
        return None, ('ALREADY_TIPPED', 'You have already tipped for this trip.', 409)
    try:
        minor = tip_amount_minor(trip, percent=percent, amount=amount)
    except Exception:  # noqa: BLE001
        return None, ('INVALID_VALUE', 'Enter a tip amount.', 400)
    fare = _payable_minor(trip)
    if minor <= 0 or minor > int(Decimal(fare) * TIP_MAX_OF_FARE) + 0:
        return None, ('INVALID_VALUE', 'A tip must be more than zero and at most the fare.', 400)
    from .saved_cards import card_for_trip

    hold = card_for_trip(trip)  # the trip's hold, else the rider's saved card (22 Dec)
    if isinstance(hold, CardHold) and not hold.payment_method_id:
        refresh(hold)
    gateway = _gateway()
    if hold is None or not hold.payment_method_id or gateway is None:
        return None, ('TIP_UNAVAILABLE', 'We cannot charge a tip to this trip\'s card.', 409)
    try:
        tip = Tip.objects.create(trip=trip, rider=user, driver=trip.driver_id, amount_minor=minor,
                                 currency=trip.currency, percent=percent, status=Tip.PENDING)
    except IntegrityError:
        return None, ('ALREADY_TIPPED', 'You have already tipped for this trip.', 409)
    data = gateway.charge_saved(hold.customer_id, hold.payment_method_id, minor, currency=trip.currency,
                                reference=f'tip_trip_{trip.id}', metadata={'trip_id': trip.id, 'kind': 'tip'})
    if not data or data.get('status') != 'succeeded':
        tip.status = Tip.FAILED
        tip.save(update_fields=['status'])
        return None, ('TIP_FAILED', 'Your card declined the tip. Nothing was charged.', 402)
    with transaction.atomic():
        tip.status = Tip.SUCCEEDED
        tip.intent_id = str(data.get('id') or '')
        tip.save(update_fields=['status', 'intent_id'])
        _credit_driver(tip)
    try:
        from servers.ride.receipts import reissue_receipt
        reissue_receipt(trip)
    except Exception:  # noqa: BLE001 - the tip is paid either way; the receipt follows
        logger.exception('receipt reissue after tip failed trip=%s', trip.id)
    return tip, None


def _credit_driver(tip):
    """100% of the tip to the driver's wallet: append-only and keyed per trip."""
    from servers.rider.models import Wallet, WalletTransaction, get_wallet

    user = tip.driver.user_id
    wallet = get_wallet(user, Wallet.SCOPE_DRIVER, lock=True)
    try:
        with transaction.atomic():
            WalletTransaction.objects.create(
                user_id=user, currency=tip.currency, amount_minor=tip.amount_minor, txn_type='credit',
                status='completed', purpose=TIP_PURPOSE, reference_id=f'TRIP_{tip.trip_id}',
                idempotency_key=f'TRIP_{tip.trip_id}_TIP')
    except IntegrityError:
        return
    wallet.balance_minor = wallet.balance_minor + tip.amount_minor
    wallet.save(update_fields=['balance_minor'])


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def hold_view(request):
    """POST /payments/card/hold/ {quote_id} -> {hold_id, client_secret, publishable_key, amount}"""
    from django.conf import settings

    hold, err = create_hold(request.user, str(request.data.get('quote_id') or ''))
    if err:
        response = error_response(code=err[0], message=err[1], status=status.HTTP_409_CONFLICT, field='quote_id')
        if len(err) > 2:
            # UNPAID_LAST_TRIP: which trip to pay, and how much (17 Dec).
            response.data['error']['unpaid'] = err[2]
        return response
    from base.money import to_major_string

    return success_response({
        'hold_id': hold.id, 'client_secret': hold.client_secret,
        'publishable_key': getattr(settings, 'STRIPE_PUBLISHABLE_KEY', '') or '',
        'amount': to_major_string(hold.amount_minor, hold.currency), 'currency': hold.currency,
        'status': hold.status,
        # QA without Stripe keys: no card is charged, and the web says so.
        'test_mode': bool(getattr(hold, 'test_mode', False)),
    }, status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def hold_status_view(request, hold_id):
    from .models import CardHold

    hold = CardHold.objects.filter(pk=hold_id, user=request.user).first()
    if hold is None:
        return error_response(code='NOT_FOUND', message='No such card hold.', status=status.HTTP_404_NOT_FOUND)
    refresh(hold)
    return success_response({'hold_id': hold.id, 'status': hold.status}, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def tip_view(request, trip_id):
    """POST /ride/trips/<id>/tip/ {percent} or {amount}"""
    from servers.ride.models import Trip
    from servers.ride.views import trip_not_found

    trip = Trip.objects.select_related('status_id', 'driver_id__user_id', 'zone').filter(
        id=trip_id, user_id=request.user).first()
    if trip is None:
        return trip_not_found(trip_id)
    percent = request.data.get('percent')
    amount = request.data.get('amount')
    if (percent is None) == (amount is None):
        return error_response(code='INVALID_VALUE', field='percent', message='Give a percent or an amount.',
                              status=status.HTTP_400_BAD_REQUEST)
    tip, err = give_tip(request.user, trip, percent=percent, amount=amount)
    if err:
        return error_response(code=err[0], message=err[1], status=err[2])
    from base.money import to_major_string

    return success_response({'tip_id': tip.id, 'amount': to_major_string(tip.amount_minor, tip.currency),
                             'currency': tip.currency, 'to_driver': '100%',
                             'at': timezone.now().isoformat()}, status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def pay_unpaid_view(request):
    """POST /payments/unpaid/pay/ {trip_id?} -> charge the card saved on the rider's unpaid trip now.

    15 Nov: a rider whose last trip was not paid cannot book until it is. In the US the card on
    the trip is charged again; in India the rider pays again from the trip (UPI, card, netbanking).
    """
    from .unpaid import retry_card, summary, unpaid_trip_for, unpaid_trips

    trip_id = request.data.get('trip_id') if hasattr(request, 'data') else None
    if trip_id not in (None, ''):
        # The trip the refusal named (17 Dec): only ever one of the caller's own unpaid trips.
        try:
            trip = unpaid_trips().filter(user_id=request.user, pk=int(trip_id)).first()
        except (TypeError, ValueError):
            trip = None
    else:
        trip = unpaid_trip_for(request.user)
    if trip is None:
        return success_response({'unpaid': None, 'result': 'nothing_to_pay'}, status.HTTP_200_OK)
    result = retry_card(trip, by_rider=True)
    if result == 'paid':
        return success_response({'unpaid': None, 'result': 'paid', 'trip_id': trip.id}, status.HTTP_200_OK)
    messages = {
        'declined': 'Your card was declined. Nothing was charged.',
        'not_due': 'We have tried this card too many times. Contact support to pay for this trip.',
        'no_card': 'This trip cannot be charged to a saved card. Open the trip to pay.',
        'in_progress': 'Your card payment is still being confirmed. Check again in a few minutes.',
    }
    if result == 'declined':
        return error_response(code='UNPAID_NOT_COLLECTED', message=messages[result],
                              status=status.HTTP_402_PAYMENT_REQUIRED, field='trip_id')
    if result == 'new_card':
        # The saved card was refused outright: the app opens Stripe's sheet for another card.
        return error_response(code='UNPAID_NEW_CARD_NEEDED', message="This card can't be used. Pay with another card.",
                              status=status.HTTP_402_PAYMENT_REQUIRED, field='trip_id')
    return success_response({'unpaid': summary(trip), 'result': result, 'message': messages[result]},
                            status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def unpaid_view(request):
    """GET /payments/unpaid/ -> {unpaid: {trip_id, amount, currency, can_retry_card} | null}."""
    from .unpaid import UNPAID_MESSAGE, blocking_trip_for, summary

    trip = blocking_trip_for(request.user)
    return success_response({'unpaid': summary(trip) if trip else None,
                             'message': UNPAID_MESSAGE if trip else ''}, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def unpaid_trips_view(request):
    """GET /payments/unpaid/trips/ -> {trips: [{trip_id, amount, currency, payment_method, completed_at}]}.

    Every completed trip the rider still pays by checkout, at any age (17 Dec, QA trip 1426)."""
    from base.money import to_major_string

    from .unpaid import amount_due_minor, checkout_trips_for

    trips = [{'trip_id': t.id, 'amount': to_major_string(amount_due_minor(t), t.currency),
              'currency': t.currency, 'payment_method': t.payment_method,
              'completed_at': t.completed_at.isoformat() if t.completed_at else None}
             for t in checkout_trips_for(request.user)]
    return success_response({'trips': trips}, status.HTTP_200_OK)
