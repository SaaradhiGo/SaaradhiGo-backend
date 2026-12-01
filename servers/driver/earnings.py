"""What a driver earned, read from the settlement ledger that already exists.

A cash-only driver saw zero earnings. Not "slightly wrong" -- zero, for every
ride they had ever completed. The cause is a read, not a write, which is why this
module only reads.

How settlement is actually recorded
-----------------------------------
`driver.utils.credit_driver_wallet` writes one `WalletTransaction` per completed
trip, and the direction depends on who is holding the money:

* **online / wallet trip** -- the platform collected the fare and owes the driver
  the net, so the row is a **credit** of `fare - commission`,
  `purpose='trip_earnings'`.
* **cash trip** -- the driver already has the whole fare in hand and owes the
  platform its cut, so the row is a **debit** of the commission,
  `purpose='trip_commission'`.

Both are settlement. Reading only `txn_type='credit'` therefore drops every cash
trip, which is the ₹0 defect exactly.

Two things follow, and they are why the totals move even for online drivers.
The credit row holds the **net**, not the fare. The old summary summed those
credits into `total_earned` and then subtracted a hardcoded 20% from it, so an
online driver's commission was deducted twice: once by settlement and once by
the report. And the driver app itself computes `netEarned = totalEarned -
totalCommission`, so `total_earned` has to mean the **gross fare** for that
subtraction to be right.

Where each number comes from
----------------------------
* **gross** -- the trip's own fare. This is the one number not in the ledger.
* **commission** -- derived from the ledger row, never recomputed from today's
  rate card. Re-deriving it would mean a rate card edited in March silently
  rewrites what a driver was told they earned in January.
* **net** -- gross minus commission, the same definition for cash and online, so
  the two are comparable in one list.

This module performs no writes. It cannot alter settlement history, a wallet
balance or a commission, and it is deliberately not able to: fixing the report is
separable from fixing the ledger, and the ledger's own gaps are written up in the
driver-earnings report rather than patched here.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Optional

from django.db.models import Q

logger = logging.getLogger(__name__)

# The two purposes `credit_driver_wallet` writes. Anything else in the driver's
# wallet -- withdrawals, payouts, refunds of rejected withdrawals -- is movement
# of already-earned money and must not be counted as a trip.
PURPOSE_ONLINE = 'trip_earnings'
PURPOSE_CASH = 'trip_commission'
SETTLEMENT_PURPOSES = (PURPOSE_ONLINE, PURPOSE_CASH)
# 23 Nov: a stored INR trip taken from paise to whole rupees (`round_inr_money_to_rupees`). Append-only,
# keyed TRIP_<id>; a credit raises the trip's net and lowers its commission, a debit the reverse.
PURPOSE_WHOLE_RUPEE = 'whole_rupee_correction'

_REFERENCE_PREFIX = 'TRIP_'
PROMO_PAID_LABEL = 'Promo paid by SaaradhiGo'
# US pass-through (owner ruling AUDIT 27.62 item 1; US accountant to confirm, go-live blocker #15):
# the rider's sales tax and per-trip regulatory fee are collected and remitted by SaaradhiGo. They are
# never earnings. On a CASH trip the driver holds them, so they are shown as deductions with these labels.
TAX_COLLECTED_LABEL = 'Sales tax collected (remitted by SaaradhiGo)'
FEE_COLLECTED_LABEL = 'Regulatory fee collected (remitted by SaaradhiGo)'


# Step 3 (29 Nov): the earnings line for tolls and gate fees the driver paid.
EXTRAS_PAID_BACK_LABEL = 'Tolls and fees paid back'
EXTRAS_REMIT_LABEL = 'Airport and permit fees collected (paid by SaaradhiGo)'


@dataclass
class EarningRow:
    """One trip's settlement, as the driver should see it."""

    ledger_id: int
    trip_id: Optional[int]
    gross: Optional[Decimal]
    commission: Optional[Decimal]
    net: Optional[Decimal]
    method: str
    created_at: Optional[datetime]
    rider_name: str
    # True when the driver physically holds the fare and owes the commission.
    driver_holds_cash: bool
    # The percent the settlement APPLIED (TripSettlement.commission_percent: the
    # trip's booking-time snapshot). None only for a ledger row with no settlement
    # row. The fee rule (AUDIT 27.43): what is shown is what was charged.
    commission_percent: Optional[Decimal] = None
    # A rider promo is platform-funded (module 12): `gross`, `commission` and `net` above are on
    # the FULL fare and do not move. This is the discount the rider did not pay, so a cash driver
    # can see how much less they collected; the platform paid it to them.
    promo_discount: Optional[Decimal] = None
    # US pass-through (None on India and on every settlement written before it existed, which read
    # exactly as before). NOT part of `gross`, `commission` or `net`.
    tax_collected: Optional[Decimal] = None
    fee_collected: Optional[Decimal] = None
    fee_name: str = ''
    # A platform fee returned for this trip (`platform_fee_refund`, 11 Nov), whenever it was written:
    # already taken off `commission` and added to `net`, so every view shows it on the trip's day.
    refunded: Decimal = Decimal('0.00')
    # 15 Nov (US round 4): `created_at` above is when the trip ENDED (the date every driver screen
    # shows and buckets by); this is when its money was settled, which is later for a trip whose
    # card payment failed first (trip 219 ended on the 14th and settled on the 15th).
    settled_at: Optional[datetime] = None
    # Step 3 (29 Nov): tolls and gate fees the driver paid, paid back in full (credited online, kept
    # from the cash on a cash trip), and fees SaaradhiGo remits. Never earnings, never commissioned;
    # NOT part of `gross`, `commission` or `net`.
    extras_paid_back: Optional[Decimal] = None
    extras_remitted: Optional[Decimal] = None

    def _fee_label(self):
        return (f'{self.fee_name} collected (remitted by SaaradhiGo)' if self.fee_name
                else FEE_COLLECTED_LABEL)

    def pass_through(self):
        return self.tax_collected is not None

    def deductions(self):
        """A cash trip's collected-and-owed lines (the driver holds the rider's tax and fee and owes
        both to SaaradhiGo). Empty for an online trip, where neither touches the driver at all."""
        if not self.driver_holds_cash:
            return []
        out = []
        if self.extras_remitted:
            # Step 3: a fee SaaradhiGo pays the authority (a permit), collected in the cash fare.
            out.append({'kind': 'trip_extras_remit', 'label': EXTRAS_REMIT_LABEL,
                        'amount': _s(self.extras_remitted)})
        if not self.pass_through():
            return out
        if self.tax_collected:
            out.append({'kind': 'tax_collected', 'label': TAX_COLLECTED_LABEL,
                        'amount': _s(self.tax_collected)})
        if self.fee_collected:
            out.append({'kind': 'regulatory_fee_collected', 'label': self._fee_label(),
                        'amount': _s(self.fee_collected)})
        return out

    def cash_in_hand(self):
        """What a cash driver physically holds from the rider: the fare, plus the tax and fee on a US
        trip, less a platform-funded promo discount."""
        if self.gross is None:
            return None
        return (self.gross + (self.tax_collected or Decimal('0.00'))
                + (self.fee_collected or Decimal('0.00')) - (self.promo_discount or Decimal('0.00'))
                + (self.extras_paid_back or Decimal('0.00')) + (self.extras_remitted or Decimal('0.00')))

    def to_api(self):
        """The shape the driver app already parses, with nothing removed."""
        return {
            'id': self.ledger_id,
            'trip_id_val': self.trip_id,
            # `amount` is the fare for the trip. The app falls back to
            # `net_amount` when absent, so both are always sent.
            'amount': _s(self.gross if self.gross is not None else self.net),
            'commission': _s(self.commission),
            'net_amount': _s(self.net),
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'settled_at': self.settled_at.isoformat() if self.settled_at else None,
            'method': self.method,
            'user_name': self.rider_name,
            'cash_in_hand': self.driver_holds_cash,
            'commission_percent': _s(self.commission_percent),
            # Additive (module 12).
            'promo_discount': _s(self.promo_discount or Decimal('0.00')),
            'cash_to_collect': (_s(self.cash_in_hand())
                                if self.driver_holds_cash and self.gross is not None else None),
            # US pass-through: never earnings. `amount`, `commission` and `net_amount` above are on
            # the fare before tax and fees; these are what the platform collected for remittance.
            'tax_collected': _s(self.tax_collected),
            'regulatory_fee_collected': _s(self.fee_collected),
            'tax_collected_label': TAX_COLLECTED_LABEL if self.tax_collected else None,
            'regulatory_fee_collected_label': (self._fee_label() if self.fee_collected else None),
            'deductions': self.deductions(),
            # The same discount, named for the earnings screen: SaaradhiGo paid it, never the
            # driver. On a cash trip it is credited to the driver's wallet as its own ledger line
            # (`promo_discount_platform_funded`); on an online trip the platform simply collected
            # less from the rider. Either way `net_amount` is unchanged.
            'promo_paid_by_platform': _s(self.promo_discount) if self.promo_discount else None,
            'promo_paid_label': PROMO_PAID_LABEL if self.promo_discount else None,
            'promo_credited_to_wallet': bool(self.promo_discount) and self.driver_holds_cash,
            # Additive (11 Nov): the fee returned for this trip, already in `commission` and `net_amount`.
            'platform_fee_refunded': _s(self.refunded) if self.refunded else None,
            # Step 3 (29 Nov): "Tolls and fees paid back" and "Fees SaaradhiGo pays", outside earnings.
            'tolls_fees_paid_back': _s(self.extras_paid_back),
            'tolls_fees_paid_back_label': (EXTRAS_PAID_BACK_LABEL if self.extras_paid_back else None),
            'tolls_fees_remitted': _s(self.extras_remitted),
        }


def _s(value):
    return None if value is None else str(value)


def _trip_id_from_reference(reference_id):
    """`TRIP_1234` -> 1234. Returns None for anything else.

    The reference is written by `credit_driver_wallet` and is the only link from
    a wallet row back to a trip -- `WalletTransaction` has no trip FK. That gap
    is a real modelling weakness and is recorded in the report; parsing is what
    is available without changing settlement.
    """
    if not reference_id or not str(reference_id).startswith(_REFERENCE_PREFIX):
        return None
    try:
        return int(str(reference_id)[len(_REFERENCE_PREFIX):])
    except ValueError:
        return None


def settlement_rows(driver, since=None, until=None, limit=None, refunds=True):
    """Every settled trip for this driver, newest first.

    Two queries regardless of how many trips: the ledger rows, then the trips
    they reference. With `refunds` (every driver view), a `platform_fee_refund` for a trip is
    applied to that trip's row: the fee goes down and the earning up on the trip's own day, while the
    refund's ledger row keeps the date it was written. `refunds=False` gives the fee as charged.
    """
    from servers.ride.models import Trip
    from servers.rider.models import WalletTransaction

    qs = (
        WalletTransaction.objects
        .filter(user_id=driver.user_id,
                purpose__in=SETTLEMENT_PURPOSES,
                status='completed')
        .order_by('-created_at', '-id')
    )
    if since is not None or until is not None:
        # A trip belongs to the day it ENDED (15 Nov): its ledger row may have been written later.
        qs = qs.filter(_written_in(since, until) | Q(reference_id__in=_ended_in(driver, since, until)))
    if limit is not None:
        qs = qs[:limit]

    ledger = list(qs)
    trip_ids = {
        tid for tid in (_trip_id_from_reference(r.reference_id) for r in ledger)
        if tid is not None
    }
    trips = {
        t.id: t for t in Trip.objects
        .filter(id__in=trip_ids)
        .select_related('user_id', 'zone')
    }
    # The percent each settlement applied: the highest version per trip is the
    # current one. One query, however many trips.
    from servers.payments.models import TripSettlement

    percents = {}
    current = {}
    for st in TripSettlement.objects.filter(trip_id__in=trip_ids).order_by('trip_id', 'version'):
        percents[st.trip_id] = st.commission_percent
        current[st.trip_id] = st

    from base.money import from_minor
    from servers.promotions.models import DISCOUNT_FUNDED, LedgerEntry

    discounts = {}
    for trip_pk, minor, currency in (LedgerEntry.objects
                                     .filter(kind=DISCOUNT_FUNDED, trip_id__in=trip_ids)
                                     .values_list('trip_id', 'amount_minor', 'currency')):
        discounts[trip_pk] = discounts.get(trip_pk, Decimal('0.00')) + from_minor(minor, currency)

    rows = []
    for entry in ledger:
        trip_id = _trip_id_from_reference(entry.reference_id)
        trip = trips.get(trip_id)
        row = _row_for(entry, trip, trip_id, current.get(trip_id))
        row.commission_percent = percents.get(trip_id)
        row.promo_discount = discounts.get(trip_id)
        rows.append(row)
    if refunds and trip_ids:
        _apply_refunds(driver, rows, trip_ids)
    if trip_ids:
        _apply_whole_rupee_corrections(driver, rows, trip_ids)
    rows = [r for r in rows if r.created_at is None
            or ((since is None or r.created_at >= since) and (until is None or r.created_at < until))]
    rows.sort(key=lambda r: (r.created_at is not None, r.created_at, r.ledger_id), reverse=True)
    return rows


def _written_in(since, until):
    q = Q()
    if since is not None:
        q &= Q(created_at__gte=since)
    if until is not None:
        q &= Q(created_at__lt=until)
    return q


def _ended_in(driver, since, until):
    """Ledger references of the driver's trips that ended in the window."""
    from servers.ride.models import Trip

    trips = Trip.objects.filter(driver_id=driver, completed_at__isnull=False)
    if since is not None:
        trips = trips.filter(completed_at__gte=since)
    if until is not None:
        trips = trips.filter(completed_at__lt=until)
    return [f'{_REFERENCE_PREFIX}{t}' for t in trips.values_list('id', flat=True)]


def _apply_refunds(driver, rows, trip_ids):
    from base.money import from_minor
    from servers.rider.models import WalletTransaction

    back = {}
    for ref, minor, cur in (WalletTransaction.objects.filter(
            user_id=driver.user_id, purpose='platform_fee_refund', status='completed',
            reference_id__in=[f'{_REFERENCE_PREFIX}{t}' for t in trip_ids])
            .values_list('reference_id', 'amount_minor', 'currency')):
        tid = _trip_id_from_reference(ref)
        back[tid] = back.get(tid, Decimal('0.00')) + from_minor(minor, cur)
    for row in rows:
        got = back.pop(row.trip_id, None) if row.trip_id is not None else None
        if not got:
            continue
        row.refunded = got
        if row.commission is not None:
            row.commission -= got
        if row.net is not None:
            row.net += got


def _apply_whole_rupee_corrections(driver, rows, trip_ids):
    """A trip's `whole_rupee_correction` (23 Nov) on its row: the commission and net it rounded."""
    from base.money import from_minor
    from servers.rider.models import WalletTransaction

    by_trip = {}
    for ref, minor, cur, kind in (WalletTransaction.objects.filter(
            user_id=driver.user_id, purpose=PURPOSE_WHOLE_RUPEE, status='completed',
            reference_id__in=[f'{_REFERENCE_PREFIX}{t}' for t in trip_ids])
            .values_list('reference_id', 'amount_minor', 'currency', 'txn_type')):
        tid = _trip_id_from_reference(ref)
        amount = from_minor(minor, cur)
        by_trip[tid] = by_trip.get(tid, Decimal('0.00')) + (amount if kind == 'credit' else -amount)
    for row in rows:
        got = by_trip.pop(row.trip_id, None) if row.trip_id is not None else None
        if not got:
            continue
        if row.commission is not None:
            row.commission -= got
        if row.net is not None:
            row.net += got


def _row_for(entry, trip, trip_id, settlement=None):
    amount = Decimal(str(entry.amount or '0.00'))
    is_cash = entry.purpose == PURPOSE_CASH

    # `final_fare` is never written by the current completion path, so the fare
    # in practice is the estimate. That is a known gap in the chain and is why
    # fare finalisation exists as its own piece of work -- it is surfaced here
    # rather than papered over.
    gross = None
    if trip is not None:
        gross = trip.final_fare if trip.final_fare is not None else trip.estimated_fare
        gross = Decimal(str(gross)) if gross is not None else None

    if is_cash:
        commission = amount
        net = (gross - commission) if gross is not None else None
    else:
        net = amount
        commission = (gross - net) if gross is not None else None

    method = (trip.payment_method if trip is not None and trip.payment_method
              else ('cash' if is_cash else 'online'))

    rider_name = ''
    if trip is not None and trip.user_id is not None:
        rider_name = trip.user_id.full_name or ''

    tax = fee = None
    fee_name = ''
    paid_back = remitted = None
    if settlement is not None and (settlement.extras_paid_back_minor or settlement.extras_remit_minor):
        # Step 3 (29 Nov): the trip's fare includes tolls and fees that are not earnings, so the
        # settlement's own gross, commission and net are the truth (fare minus net would show the
        # toll as platform fee).
        from base.money import from_minor

        cur = settlement.currency
        gross = from_minor(settlement.gross_fare_minor, cur)
        commission = from_minor(settlement.commission_amount_minor, cur)
        net = from_minor(settlement.driver_net_minor, cur)
        paid_back = from_minor(settlement.extras_paid_back_minor, cur) if settlement.extras_paid_back_minor else None
        remitted = from_minor(settlement.extras_remit_minor, cur) if settlement.extras_remit_minor else None
    if settlement is not None and settlement.tax_collected_minor is not None:
        # A US settlement under the pass-through rule: the settlement's own gross (the fare before
        # tax and fees), commission and net are the truth; the trip's full charge includes the
        # rider's tax and fee, which are not earnings. Older rows keep the reading above.
        from base.money import from_minor

        cur = settlement.currency
        gross = from_minor(settlement.gross_fare_minor, cur)
        commission = from_minor(settlement.commission_amount_minor, cur)
        net = from_minor(settlement.driver_net_minor, cur)
        tax = from_minor(settlement.tax_collected_minor, cur)
        fee = from_minor(settlement.regulatory_fee_collected_minor or 0, cur)
        fee_name = getattr(getattr(trip, 'zone', None), 'per_trip_fee_label', '') or ''

    return EarningRow(
        ledger_id=entry.id,
        trip_id=trip_id,
        gross=gross,
        commission=commission,
        net=net,
        method=method,
        created_at=(trip.completed_at if trip is not None and trip.completed_at else entry.created_at),
        settled_at=entry.created_at,
        rider_name=rider_name,
        # A cash trip the rider then paid from the wallet (AUDIT 27.71): the driver holds nothing.
        driver_holds_cash=is_cash and not (trip is not None and trip.payment_method
                                           and trip.payment_method != 'cash'),
        tax_collected=tax,
        fee_collected=fee,
        fee_name=fee_name,
        extras_paid_back=paid_back,
        extras_remitted=remitted,
    )


def _settled_ledger():
    from servers.rider.models import WalletTransaction

    return WalletTransaction.objects.filter(purpose__in=SETTLEMENT_PURPOSES, status='completed')


def trip_count(driver):
    """How many trips the driver has done: the settled trips, as Earnings and the statement count
    them (one settlement ledger row per trip, `settlement_rows`). The one count every screen shows,
    the driver's and the console's (12 Nov)."""
    return _settled_ledger().filter(user_id=driver.user_id).count()


def trip_count_annotation():
    """`trip_count` for a Driver queryset, in the same query: `.annotate(trip_count=...)`."""
    from django.db.models import Count, IntegerField, OuterRef, Subquery
    from django.db.models.functions import Coalesce

    rows = (_settled_ledger().filter(user_id=OuterRef('user_id')).order_by()
            .values('user_id').annotate(n=Count('id')).values('n'))
    return Coalesce(Subquery(rows, output_field=IntegerField()), 0)


def summarise(rows):
    """Totals over settlement rows.

    `total_gross` is the fare the driver's trips were worth, `total_commission`
    what the platform actually charged, and `total_net` the difference. Reporting
    all three means nobody has to guess which one a single "earnings" number
    meant.
    """
    totals = {
        'total_gross': Decimal('0.00'),
        'total_commission': Decimal('0.00'),
        'total_net': Decimal('0.00'),
        'cash_collected': Decimal('0.00'),
        # Rider promo discounts SaaradhiGo paid on these trips (module 12). Not in gross or net.
        'promo_paid_by_platform': Decimal('0.00'),
        # US pass-through (AUDIT 27.62 item 1): collected for remittance, in none of gross/net.
        'tax_collected': Decimal('0.00'),
        'regulatory_fees_collected': Decimal('0.00'),
        'total_trips': 0,
        # 1 Dec review: tolls and fees the rider paid that the driver gets back, so the card can
        # show "You earned + Tolls paid back - Cash you collected = Today's balance".
        'extras_paid_back': Decimal('0.00'),
        # Trips whose fare could not be resolved. Counted rather than dropped:
        # a driver noticing a missing trip trusts the number less than a driver
        # seeing that one trip is unresolved.
        'unresolved_trips': 0,
    }
    for row in rows:
        totals['total_trips'] += 1
        totals['promo_paid_by_platform'] += row.promo_discount or Decimal('0.00')
        totals['extras_paid_back'] += row.extras_paid_back or Decimal('0.00')
        if row.gross is None:
            totals['unresolved_trips'] += 1
            # A row with no resolvable fare still contributes what it does know.
            if row.driver_holds_cash and row.commission is not None:
                totals['total_commission'] += row.commission
            elif row.net is not None:
                totals['total_net'] += row.net
            continue

        totals['total_gross'] += row.gross
        totals['tax_collected'] += row.tax_collected or Decimal('0.00')
        totals['regulatory_fees_collected'] += row.fee_collected or Decimal('0.00')
        if row.commission is not None:
            totals['total_commission'] += row.commission
        if row.net is not None:
            totals['total_net'] += row.net
        if row.driver_holds_cash:
            # What the driver actually holds: the fare less a platform-funded promo discount.
            totals['cash_collected'] += row.cash_in_hand()

    if totals['total_gross'] > 0:
        totals['effective_commission_percent'] = (
            totals['total_commission'] / totals['total_gross'] * Decimal('100')
        ).quantize(Decimal('0.01'))
    else:
        # No gross means no rate to report. Zero is the honest answer here
        # precisely because a hardcoded 20 was the old bug.
        totals['effective_commission_percent'] = Decimal('0.00')
    # The percent the settlements applied, when they all applied the same one;
    # None when they differ (a rule changed between trips) or none is known.
    applied = {r.commission_percent for r in rows if r.commission_percent is not None}
    totals['settled_commission_percent'] = applied.pop() if len(applied) == 1 else None
    totals['settled_commission_percents'] = sorted(applied) if len(applied) > 1 else None
    return totals
