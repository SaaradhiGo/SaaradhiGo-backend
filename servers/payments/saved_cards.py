"""Saved cards (22 Dec, owner): a US rider saves a card once with a Stripe SetupIntent ("You won't be
charged now"); nothing is paid before a driver accepts, and the accepted fare is charged to the saved
card at trip end (payments.card_hold.capture_for_trip, one retry, then the unpaid flow).

  POST   /payments/card/setup/                   -> {setup_intent_id, client_secret, publishable_key, test_mode}
  POST   /payments/card/setup/confirm/           {setup_intent_id} -> the saved card
  GET    /payments/card/methods/                 -> {cards: [...]}
  POST   /payments/card/methods/<id>/default/    -> the card, now the default
  DELETE /payments/card/methods/<id>/            -> removed (refused while a card trip is open)

Only Stripe's ids and the card's brand, last four digits and expiry are kept here.
"""
import logging

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from base.utils import success_response

from .card_hold import _gateway, error_response

logger = logging.getLogger(__name__)

#: A card trip in these states may still be charged to its card: the card cannot be removed.
OPEN_TRIP_PAYMENT = ('pending', 'processing', 'failed')


def default_card(user):
    """The rider's default saved card, else their newest, else None."""
    from .models import SavedCard

    return (SavedCard.objects.filter(user=user, removed_at__isnull=True)
            .order_by('-is_default', '-created_at').first())


def card_for_trip(trip):
    """The card a trip is charged to: the trip's own hold when it saved a card, else the rider's
    default saved card, else the card saved by their latest hold (older apps). Each has
    customer_id, payment_method_id and provider."""
    from .models import CardHold

    hold = CardHold.objects.filter(trip=trip).first()
    if hold is not None and hold.customer_id and hold.payment_method_id:
        return hold
    card = default_card(trip.user_id)
    if card is not None:
        return card
    if hold is not None and hold.customer_id:
        return hold  # its card may still arrive (refresh)
    return (CardHold.objects.filter(user=trip.user_id).exclude(customer_id='').exclude(payment_method_id='')
            .order_by('-created_at').first())


def known_customers(user):
    from .models import CardHold, SavedCard

    ids = set(SavedCard.objects.filter(user=user).values_list('customer_id', flat=True))
    ids |= set(CardHold.objects.filter(user=user).exclude(customer_id='').values_list('customer_id', flat=True))
    return ids


def customer_for(user, gateway):
    """The rider's Stripe customer: the one their cards already use, else a new one."""
    from .models import CardHold, SavedCard

    existing = (SavedCard.objects.filter(user=user).order_by('-created_at').values_list('customer_id', flat=True)
                .first()
                or CardHold.objects.filter(user=user).exclude(customer_id='').order_by('-created_at')
                .values_list('customer_id', flat=True).first())
    return existing or gateway.create_customer(user)


def card_json(card):
    return {'id': card.id, 'brand': card.brand, 'last4': card.last4, 'exp_month': card.exp_month,
            'exp_year': card.exp_year, 'is_default': card.is_default}


def _not_us(user):
    from base.countries import country_of_phone

    code = getattr(country_of_phone(getattr(user, 'phone_number', '') or ''), 'code', '') or ''
    return code.upper() not in ('', 'US')


def start_setup(user):
    """`(payload, None)` or `(None, (code, message))`."""
    from django.conf import settings

    gateway = _gateway()
    if gateway is None or _not_us(user):
        return None, ('CARD_UNAVAILABLE', 'Card payment is not offered here.')
    customer = customer_for(user, gateway)
    if not customer:
        return None, ('CARD_UNAVAILABLE', 'We could not reach the card processor. Try again.')
    reference = f'{user.id}_{timezone.now().strftime("%Y%m%d%H%M%S%f")}'
    intent = gateway.create_setup_intent(customer, reference=reference, metadata={'user_id': user.id})
    if not intent:
        return None, ('CARD_UNAVAILABLE', 'We could not reach the card processor. Try again.')
    return {'setup_intent_id': intent['id'], 'client_secret': intent.get('client_secret') or '',
            'customer_id': customer,
            'publishable_key': getattr(settings, 'STRIPE_PUBLISHABLE_KEY', '') or '',
            # QA without Stripe keys: no card form, the fake card is saved.
            'test_mode': gateway.get_name() == 'fake_card'}, None


def confirm_setup(user, setup_intent_id):
    """Save the card a succeeded SetupIntent of this rider set up. `(card, None)` or `(None, error)`."""
    from .models import SavedCard

    gateway = _gateway()
    if gateway is None:
        return None, ('CARD_UNAVAILABLE', 'Card payment is not offered here.', 409)
    intent = gateway.get_setup_intent(setup_intent_id) if setup_intent_id else None
    if not intent:
        return None, ('NOT_FOUND', 'No such card setup.', 404)
    owner = str((intent.get('metadata') or {}).get('user_id') or '')
    # The fake card (QA) intent id is client-visible: it must name this rider AND their customer.
    fake = gateway.get_name() == 'fake_card'
    if fake and (owner != str(user.id)
                 or intent.get('customer') not in known_customers(user) | {gateway.create_customer(user)}):
        return None, ('NOT_FOUND', 'No such card setup.', 404)
    if owner != str(user.id) and intent.get('customer') not in known_customers(user):
        return None, ('NOT_FOUND', 'No such card setup.', 404)
    if intent.get('status') != 'succeeded' or not intent.get('payment_method'):
        return None, ('CARD_NOT_SAVED', 'Your card was not saved. Try again.', 409)
    pm_id = intent['payment_method'] if isinstance(intent['payment_method'], str) else intent['payment_method']['id']
    card_info = (gateway.get_payment_method(pm_id) or {}).get('card') or {}
    with transaction.atomic():
        type(user).objects.select_for_update().filter(pk=user.pk).exists()  # one confirm at a time per rider
        has_default = SavedCard.objects.filter(user=user, removed_at__isnull=True, is_default=True).exists()
        fields = {'provider': gateway.get_name(), 'customer_id': intent.get('customer') or '',
                  'brand': str(card_info.get('brand') or ''), 'last4': str(card_info.get('last4') or '')[:4],
                  'exp_month': card_info.get('exp_month'), 'exp_year': card_info.get('exp_year'),
                  'removed_at': None}
        card, created = SavedCard.objects.get_or_create(user=user, payment_method_id=pm_id, defaults=fields)
        if not created:
            for key, value in fields.items():
                setattr(card, key, value)
        if not has_default:
            card.is_default = True
        card.save()
    return card, None


def set_default(user, card_id):
    from .models import SavedCard

    with transaction.atomic():
        card = SavedCard.objects.select_for_update().filter(pk=card_id, user=user, removed_at__isnull=True).first()
        if card is None:
            return None
        SavedCard.objects.filter(user=user, is_default=True).exclude(pk=card.pk).update(is_default=False)
        card.is_default = True
        card.save(update_fields=['is_default'])
    return card


def _open_card_trip(user):
    """A card trip of this rider still to be charged: booked and not ended, or ended and unpaid."""
    from servers.ride.models import Trip

    from servers.ride.admin_trips import ACTIVE_STATUSES

    trips = Trip.objects.filter(user_id=user, currency='USD', payment_method__iexact='card')
    ongoing = trips.filter(status_id__status_code__in=ACTIVE_STATUSES).exists()
    return ongoing or trips.filter(status_id__status_code='completed',
                                   payment_status__in=OPEN_TRIP_PAYMENT).exists()


def _charge_pending_on(user, payment_method_id):
    """A trip charge still waiting for Stripe's answer names this card: a resend must find it."""
    from .models import Payment
    from .unpaid import CHARGE_KIND

    rows = (Payment.objects.filter(user_id=user, status__in=('pending', 'processing'))
            .values_list('gateway_metadata', flat=True))
    return any((m or {}).get('kind') == CHARGE_KIND and (m or {}).get('payment_method_id') == payment_method_id
               for m in rows)


def remove_card(user, card_id):
    """`(True, None)` or `(None, error)`. The last card cannot go while a card trip may still be charged."""
    from .models import SavedCard

    gateway = _gateway()
    with transaction.atomic():
        card = SavedCard.objects.select_for_update().filter(pk=card_id, user=user, removed_at__isnull=True).first()
        if card is None:
            return None, ('NOT_FOUND', 'No such card.', 404)
        if _charge_pending_on(user, card.payment_method_id):
            return None, ('CARD_IN_USE', 'A payment on this card is still being confirmed. Try again in a '
                                         'few minutes.', 409)
        others = SavedCard.objects.filter(user=user, removed_at__isnull=True).exclude(pk=card.pk)
        if not others.exists() and _open_card_trip(user):
            return None, ('CARD_IN_USE', 'This card pays for a ride that is not settled yet. Add another card '
                                         'first, or remove it after the ride is paid.', 409)
        card.removed_at = timezone.now()
        card.is_default = False
        card.save(update_fields=['removed_at', 'is_default'])
        nxt = others.order_by('-is_default', '-created_at').first()
        if nxt is not None and not nxt.is_default:
            nxt.is_default = True
            nxt.save(update_fields=['is_default'])
        pm_id = card.payment_method_id
    if gateway is not None and not gateway.detach_payment_method(pm_id):
        logger.warning('saved card %s removed here but not detached at the processor', card_id)
    return True, None


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def setup_view(request):
    payload, err = start_setup(request.user)
    if err:
        return error_response(code=err[0], message=err[1], status=status.HTTP_409_CONFLICT)
    return success_response(payload, status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def confirm_view(request):
    card, err = confirm_setup(request.user, str(request.data.get('setup_intent_id') or ''))
    if err:
        return error_response(code=err[0], message=err[1], status=err[2], field='setup_intent_id')
    return success_response(card_json(card), status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def methods_view(request):
    from .models import SavedCard

    cards = (SavedCard.objects.filter(user=request.user, removed_at__isnull=True)
             .order_by('-is_default', '-created_at'))
    return success_response({'cards': [card_json(c) for c in cards]}, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def default_view(request, card_id):
    card = set_default(request.user, card_id)
    if card is None:
        return error_response(code='NOT_FOUND', message='No such card.', status=status.HTTP_404_NOT_FOUND)
    return success_response(card_json(card), status.HTTP_200_OK)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def remove_view(request, card_id):
    ok, err = remove_card(request.user, card_id)
    if err:
        return error_response(code=err[0], message=err[1], status=err[2])
    return success_response({'removed': True}, status.HTTP_200_OK)
