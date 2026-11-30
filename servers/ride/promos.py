"""Promo code service.

Two operations:

1. **Apply (preview)** -- the rider enters a code on the fare-estimate
   screen. We validate it against the current quote and return the
   computed discount; we do NOT yet decrement the global counter.

2. **Redeem (commit)** -- once the trip is created, we record a
   PromoRedemption row that ties the code to the trip. The atomic
   increment + per-user cap check happens here. If two riders race
   on the last available redemption, the second one gets
   `PROMO_LIMIT_REACHED`.

Validation rules (in this order; first failure wins):
  PROMO_NOT_FOUND       -- no such code, or inactive
  PROMO_NOT_YET_VALID   -- valid_from in the future
  PROMO_EXPIRED         -- valid_to in the past
  PROMO_WRONG_ZONE      -- code is zone-scoped and the pickup is
                           outside it
  PROMO_MIN_FARE        -- quoted fare < promo.min_fare
  PROMO_USER_LIMIT      -- this user already used the code N times
  PROMO_LIMIT_REACHED   -- global cap hit
  PROMO_BUDGET_EXHAUSTED -- the campaign behind the code has used its budget (module 12)

MODULE 12 (PROMOTIONS)
----------------------
A code whose `PromoCode` has a `promotions.Campaign` is served only while that campaign is
`live`, inside the campaign's place (a city campaign serves pickups in that city), and while
its budget admits the discount. The discount is RESERVED against the budget at redemption
(`committed`), honoured on that trip whatever happens to the campaign afterwards, and moved to
`spent` when the trip settles. A promo is platform-funded: it lowers what the RIDER pays, never
the fare the driver's earnings and commission are computed on (`promotions.rider_promos`).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from base.money import quantize, round_fare

logger = logging.getLogger(__name__)


@dataclass
class PromoResult:
    ok: bool
    code: str = ''
    discount_amount: Decimal = Decimal('0.00')
    final_fare: Decimal = Decimal('0.00')
    description: str = ''
    reason: str = ''   # error code; '' on success
    #: Additive-tax markets only (the US; None elsewhere): the tax charged on the fare AFTER the
    #: discount, and the tax no longer charged because of it (AUDIT 27.59 ruling 2).
    tax_amount: Optional[Decimal] = None
    tax_relief: Optional[Decimal] = None

    def to_dict(self):
        out = {
            'ok': self.ok,
            'code': self.code,
            'discount_amount': str(self.discount_amount),
            'final_fare': str(self.final_fare),
            'description': self.description,
            'reason': self.reason,
        }
        if self.tax_amount is not None:
            out['tax_amount'] = str(self.tax_amount)
            out['tax_relief'] = str(self.tax_relief)
        return out


def _two(v: Decimal, currency) -> Decimal:
    return quantize(v, currency)


def payable_discount(promo, fare: Decimal) -> Decimal:
    """The discount that leaves a whole-rupee payable for INR (owner, 2026-11-05)."""
    raw = _compute_discount(promo, fare)
    final = max(Decimal('0.00'), round_fare(fare - raw, promo.currency))
    return fare - final


def _compute_discount(promo, fare: Decimal) -> Decimal:
    if promo.discount_type == 'flat':
        return min(promo.discount_value, fare)
    # percent
    pct = promo.discount_value / Decimal('100.00')
    raw = quantize(fare * pct, promo.currency)
    if promo.max_discount_amount is not None:
        raw = min(raw, promo.max_discount_amount)
    # Discount can never exceed the fare itself. A discount that covers the whole fare leaves the
    # rider paying 0: the trip then settles with no payment (`ride.utils.create_payment_on_complete`).
    return min(raw, fare)


def _tax_adjust(promo, zone, fare, discount, tax):
    """The US rule (AUDIT 27.59 ruling 2): tax on what the rider is charged, so the discount lowers
    the taxable amount. None in an inclusive-tax market (India), where nothing changes.
    `tax` is `(percent, fee)` from the quote, False for "this quote is inclusive", or None to read
    the zone."""
    if tax is False:
        return None
    from servers.pricing import promo_tax

    ctx = tax if tax is not None else promo_tax.additive_context(zone)
    if ctx is None:
        return None
    percent, fee = ctx
    pretax, tax_before, fee = promo_tax.split_additive(fare, percent, fee, promo.currency)
    return promo_tax.adjust(pretax, percent, fee, discount, promo.currency, tax_before)


def apply_promo(code: str, user, fare: Decimal, zone=None, at=None, tax=None) -> PromoResult:
    """Compute the discount for a code WITHOUT redeeming it.

    Called from the fare-estimate screen so the rider can preview the
    final price before committing to the ride. The atomic redemption
    happens later via `redeem_promo`.
    """
    from servers.ride.models import PromoCode, PromoRedemption

    at = at or timezone.now()
    fare = Decimal(str(fare))

    promo = PromoCode.objects.filter(
        code__iexact=(code or '').strip(), is_active=True,
    ).first()
    if not promo:
        return PromoResult(ok=False, code=code, reason='PROMO_NOT_FOUND')

    if promo.valid_from > at:
        return PromoResult(ok=False, code=code, reason='PROMO_NOT_YET_VALID')
    if promo.valid_to <= at:
        return PromoResult(ok=False, code=code, reason='PROMO_EXPIRED')

    if promo.zone_id and zone is not None and zone.id != promo.zone_id:
        return PromoResult(ok=False, code=code, reason='PROMO_WRONG_ZONE')
    if promo.zone_id and zone is None:
        return PromoResult(ok=False, code=code, reason='PROMO_WRONG_ZONE')

    if fare < promo.min_fare:
        return PromoResult(
            ok=False, code=code, reason='PROMO_MIN_FARE',
            description=f'Minimum fare Rs.{promo.min_fare} required.',
        )

    user_count = (PromoRedemption.objects.filter(promo=promo, user=user)
                  .exclude(state=PromoRedemption.STATE_RELEASED).count())
    if user_count >= promo.max_per_user_redemptions:
        return PromoResult(ok=False, code=code, reason='PROMO_USER_LIMIT')

    if promo.max_total_redemptions is not None and promo.redemption_count >= promo.max_total_redemptions:
        return PromoResult(ok=False, code=code, reason='PROMO_LIMIT_REACHED')

    discount = _compute_discount(promo, fare)
    adj = _tax_adjust(promo, zone, fare, discount, tax)
    if adj is not None:
        discount = adj['discount']

    from servers.promotions import rider_promos
    refusal = rider_promos.preview_refusal(promo, user, discount, zone)
    if refusal:
        return PromoResult(ok=False, code=code, reason=refusal)

    final = max(Decimal('0.00'), round_fare(fare - discount, promo.currency))
    if adj is not None:
        final = adj['payable']
    else:
        discount = fare - final
    return PromoResult(
        ok=True, code=promo.code,
        discount_amount=_two(discount, promo.currency), final_fare=final,
        description=promo.description, reason='',
        tax_amount=adj['tax'] if adj is not None else None,
        tax_relief=adj['relief'] if adj is not None else None,
    )


def redeem_promo(code: str, user, trip, fare: Decimal, zone=None, at=None, tax=None) -> PromoResult:
    """Atomically claim a redemption for an existing trip.

    Re-validates the code (rules can have changed since apply_promo),
    then within a single transaction:
      * row-locks the promo
      * checks the global cap
      * inserts the PromoRedemption row
      * increments redemption_count

    The trip's final_fare is NOT updated here; the caller wires the
    discount into the trip's fare pricing. In an additive-tax market (the US) the tax is on the
    fare after the discount (AUDIT 27.59 ruling 2), so the trip's own fare (`estimated_fare`, the
    amount commission and driver earnings are computed on) drops by the tax no longer charged;
    that is done here, in the same transaction as the redemption.
    """
    from servers.ride.models import PromoCode, PromoRedemption

    at = at or timezone.now()
    fare = Decimal(str(fare))

    with transaction.atomic():
        try:
            promo = PromoCode.objects.select_for_update().get(
                code__iexact=(code or '').strip(),
            )
        except PromoCode.DoesNotExist:
            return PromoResult(ok=False, code=code, reason='PROMO_NOT_FOUND')

        if not promo.is_active:
            return PromoResult(ok=False, code=code, reason='PROMO_NOT_FOUND')
        if promo.valid_from > at:
            return PromoResult(ok=False, code=code, reason='PROMO_NOT_YET_VALID')
        if promo.valid_to <= at:
            return PromoResult(ok=False, code=code, reason='PROMO_EXPIRED')
        if promo.zone_id and (zone is None or zone.id != promo.zone_id):
            return PromoResult(ok=False, code=code, reason='PROMO_WRONG_ZONE')
        if fare < promo.min_fare:
            return PromoResult(ok=False, code=code, reason='PROMO_MIN_FARE')

        user_count = (PromoRedemption.objects.filter(promo=promo, user=user)
                      .exclude(state=PromoRedemption.STATE_RELEASED).count())
        if user_count >= promo.max_per_user_redemptions:
            return PromoResult(ok=False, code=code, reason='PROMO_USER_LIMIT')

        if (
            promo.max_total_redemptions is not None
            and promo.redemption_count >= promo.max_total_redemptions
        ):
            return PromoResult(ok=False, code=code, reason='PROMO_LIMIT_REACHED')

        discount = _compute_discount(promo, fare)
        adj = _tax_adjust(promo, zone, fare, discount, tax)
        if adj is not None:
            discount = adj['discount']
        final = max(Decimal('0.00'), round_fare(fare - discount, promo.currency))
        if adj is not None:
            final = adj['payable']
        else:
            # A whole-rupee fare means the discount is what the rounding left.
            discount = fare - final

        # Module 12: the campaign behind the code (state, place, budget). The reservation is
        # atomic with the redemption row: both commit, or neither does.
        from servers.promotions import rider_promos
        campaign, refusal = rider_promos.reserve_for_redemption(promo, user, discount, zone)
        if refusal:
            return PromoResult(ok=False, code=code, reason=refusal)

        PromoRedemption.objects.create(
            promo=promo, user=user, trip=trip, currency=promo.currency,
            discount_amount=_two(discount, promo.currency),
            campaign=campaign,
            state=(PromoRedemption.STATE_COMMITTED if campaign is not None
                   else PromoRedemption.STATE_LEGACY),
        )
        promo.redemption_count = F('redemption_count') + 1
        promo.save(update_fields=['redemption_count', 'updated_at'])
        if adj is not None and adj['relief'] > 0 and trip is not None:
            from base.money import to_minor
            from servers.ride.models import Trip

            new_fare = max(0, int(trip.estimated_fare_minor or 0) - to_minor(adj['relief'], promo.currency))
            Trip.objects.filter(pk=trip.pk).update(estimated_fare_minor=new_fare)
            trip.estimated_fare_minor = new_fare

    logger.info(
        'promo redeemed code=%s user=%s trip=%s amount=%s',
        promo.code, user.id, getattr(trip, 'id', None), discount,
    )
    return PromoResult(
        ok=True, code=promo.code,
        discount_amount=_two(discount, promo.currency), final_fare=final,
        description=promo.description, reason='',
        tax_amount=adj['tax'] if adj is not None else None,
        tax_relief=adj['relief'] if adj is not None else None,
    )
