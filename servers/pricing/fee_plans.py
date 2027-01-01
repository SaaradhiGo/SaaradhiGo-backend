"""Driver fee plans: resolution, the day's fee, the end-of-day charge, the simulator (owner, 9 Nov).

ONE ARITHMETIC: `day_fee` is used by the end-of-day job, the driver's "today so far" line and the
console simulator, so the three can never disagree (a test holds them equal).

THE DAY'S FEE (for every plan type but percent_commission), in this order:
  1  launch waiver (before `waiver_until`, or in the driver's first `waiver_first_days`)  -> 0
  2  earnings floor: the day's completed fares below `earnings_floor_minor`              -> 0
  3  per trip: `per_trip_fee_minor` (per_trip_fee, fair_share) for each trip up to
     `fee_free_after_trips`; or `daily_pass_minor` once (daily_pass) on a day with a trip
  4  the legal guard: the driver keeps at least the MVAG share on every trip (80% today, from
     `regulation.commission_cap`): a trip's fee never exceeds cap% of its fare, a pass never
     exceeds cap% of the day's fares; a reduction is recorded on the day
  5  the daily cap `daily_cap_minor`

WHEN: settlement records each trip with no commission (the trip's commission snapshot is 0 when its
booking-time plan is not percent_commission); the hourly `pricing.charge_driver_fees` writes ONE
`platform_fee` ledger debit per driver and local day, the day after, idempotent per driver and day.
A cash driver's fee is owed and comes off the next earnings like cash-trip commission today.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Optional

from django.db import IntegrityError, transaction
from django.utils import timezone

from base.words import plural
from servers.notifications.i18n_copy import text as i18n_text
from .fee_plan_models import (
    ACTIVE, ARCHIVED, DAILY_PASS, FAIR_SHARE, PER_TRIP_FEE, PERCENT_COMMISSION, DriverDailyFee,
    DriverFeePlan,
)

logger = logging.getLogger(__name__)

PURPOSE = 'platform_fee'
#: A fee taken that the plan did not ask for, returned as its own credit (11 Nov).
REFUND_PURPOSE = 'platform_fee_refund'
NON_COMMISSION = (PER_TRIP_FEE, DAILY_PASS, FAIR_SHARE)


# ---------------------------------------------------------------------------
# Resolution: city -> state -> country, on a local day
# ---------------------------------------------------------------------------

def scope_codes_of_zone(zone):
    """`[zone_code, city_code, state_code]`, most specific first (22 Nov: plans may be set per zone).
    The zone's own code leads only when it differs from its city's."""
    node = getattr(zone, 'geo_node', None)
    out = []
    code = getattr(zone, 'code', '') or ''
    if code and code != getattr(node, 'code', None):
        out.append(code)
    while node is not None and node.kind in ('city', 'state'):
        out.append(node.code)
        node = node.parent
    return out


def class_offered(zone, vehicle_type):
    """May riders be offered `vehicle_type` in `zone`? (owner, 22 Nov: "don't offer a class to riders
    until its driver fee is approved"). False when an active driver fee plan covers the zone and sets
    no driver fee for the class ("to be decided"); True where no fee plan applies (a commission
    market) or the plan sets one. Never raises: an unreadable plan offers the class as before."""
    try:
        from servers.pricing.commission import country_code_of_zone

        country = country_code_of_zone(zone) or getattr(zone, 'country', '')
        scopes, day = scope_codes_of_zone(zone), local_day(country, zone=zone)
        plan = resolve(country, scopes, day, vehicle_type)
        if plan is None:
            # 24 Nov (owner): no fallback. Drivers are charged only through an approved fee plan,
            # so a class no plan covers is not offered.
            return False
    except Exception:  # noqa: BLE001
        logger.exception('class_offered: fee plan lookup failed')
        return True
    if plan.plan_type == PERCENT_COMMISSION:
        return True
    return any(v is not None for v in plan.amounts_for(vehicle_type).values())


def covers(plan, vehicle_type):
    """Does `plan` say anything for this class (its own row, or "*" for every class)? A row left
    blank ("to be decided") still covers it: the class is decided as undecided, not inherited."""
    table = plan.amounts or {}
    return str(vehicle_type or '').lower() in table or '*' in table


def resolve(country, scope_codes=(), day=None, vehicle_type=None):
    """The plan governing `day`. Without a class: the most specific scope that has one. With a class
    (22 Nov, "anything unset inherits from the level above"): the most specific scope whose plan
    covers that class -- a city plan for cars leaves the city's autos on the state's plan."""
    return resolve_with_source(country, scope_codes, day, vehicle_type)[0]


def resolve_with_source(country, scope_codes=(), day=None, vehicle_type=None):
    """`(plan, scope_code)`: the plan and the place it comes from ('' = the country)."""
    day = day or timezone.localdate()
    qs = (DriverFeePlan.objects.filter(country=str(country or '').upper(),
                                       status__in=(ACTIVE, ARCHIVED), effective_from__lte=day)
          .exclude(effective_to__lte=day))
    by_scope = {}
    for plan in qs.order_by('-effective_from', '-version'):
        by_scope.setdefault(plan.scope_code, plan)
    for code in list(scope_codes) + ['']:
        plan = by_scope.get(code)
        if plan is not None and (vehicle_type is None or covers(plan, vehicle_type)):
            return plan, code
    return None, None


def in_force(plan, day):
    """The plan governed `day`: active or archived, started on or before it, not ended by it."""
    return (plan.status in (ACTIVE, ARCHIVED) and plan.effective_from is not None
            and plan.effective_from <= day and not (plan.effective_to and plan.effective_to <= day))


def local_day(country, when=None, zone=None):
    """The local date; in the zone's own time zone when a zone is given (14 Nov: Boise)."""
    from zoneinfo import ZoneInfo

    from base.countries import get_country

    when = when or timezone.now()
    tz = (getattr(zone, 'timezone_name', '') or get_country(country or None).default_timezone)
    return when.astimezone(ZoneInfo(tz)).date()


def plan_for_zone(zone, when=None, vehicle_type=None):
    from servers.pricing.commission import country_code_of_zone

    if zone is None:
        return None
    country = country_code_of_zone(zone)
    return resolve(country, scope_codes_of_zone(zone), local_day(country, when, zone), vehicle_type)


def snapshot_for_booking(zone, vehicle_type=None, when=None):
    """Trip fields for the plan in force at booking. A non-commission plan zeroes the trip's
    commission snapshot, so settlement keeps the whole fare for the driver."""
    vt = getattr(vehicle_type, 'type', vehicle_type)
    try:
        plan = plan_for_zone(zone, when, vt) if vt else plan_for_zone(zone, when)
    except Exception:  # noqa: BLE001 - a snapshot never breaks a booking
        logger.exception('fee plan snapshot failed')
        return {}
    if plan is None:
        return {}
    if plan.plan_type in NON_COMMISSION and not plan.amounts_for(vt):
        # The plan sets nothing for this class (autos and bikes still to be decided): the class
        # keeps today's percentage commission.
        return {}
    out = {'fee_plan_id': plan.id, 'fee_plan_version': plan.version, 'fee_plan_type': plan.plan_type}
    if plan.plan_type == PERCENT_COMMISSION:
        # 22 Nov: a commission plan's own percentage, never above the legal cap (India 20%).
        pct = plan.amounts_for(vt).get('commission_percent')
        if pct is not None:
            from servers.pricing.regulation import state_code_of_zone

            cap = legal_cap_percent(plan.country, state_code_of_zone(zone) or '')
            out.update({'commission_percent_snapshot': min(Decimal(str(pct)), cap).quantize(Decimal('0.01')),
                        'commission_rule_id': None, 'commission_rule_version': None})
    if plan.plan_type in NON_COMMISSION:
        out.update({'commission_percent_snapshot': Decimal('0.00'), 'commission_rule_id': None,
                    'commission_rule_version': None})
    return out


# ---------------------------------------------------------------------------
# The day's fee
# ---------------------------------------------------------------------------

@dataclass
class DayFee:
    fee_minor: int
    reason: str                     # charged | waiver | under_floor | no_trips
    explanation: str
    trips: int
    fares_minor: int
    reduced_from_minor: Optional[int] = None
    per_trip_minor: list = field(default_factory=list)


TERMS = ('plan_type', 'waiver_until', 'waiver_first_days', 'earnings_floor_minor', 'daily_cap_minor')


def same_terms(old, new):
    """Same plan type, waivers, floor and cap: only amounts differ. `raises_fee` judges amounts
    alone, so a same-day start (owner, 24 Dec) is allowed only when these are untouched."""
    return old is not None and all(getattr(old, f) == getattr(new, f) for f in TERMS)


def in_force_at_place(plan, day):
    """The plan in force at `plan`'s own place on `day` (not inherited), or None."""
    from .fee_plan_models import DriverFeePlan

    rows = DriverFeePlan.objects.filter(country=plan.country, scope_code=plan.scope_code,
                                        status__in=(ACTIVE, ARCHIVED), effective_from__lte=day)
    return next((p for p in rows.exclude(pk=plan.pk).order_by('-effective_from', '-version')
                 if in_force(p, day)), None)


def raises_fee(plan, day=None):
    """Would `plan` make any driver pay more than the plan in force for its place and class? Judged
    at 5, 12 and 20 trips of a normal fare per class (the simulator's presets). 22 Nov: an increase
    starts only after the notice period (`commission.notice_days`, 7), a cut the next day."""
    from servers.admin_access.models import GeoNode
    from servers.payments.payout_scope import scope_codes_of_node

    day = day or local_day(plan.country)
    node = GeoNode.objects.filter(code=plan.scope_code).first() if plan.scope_code else None
    scopes = scope_codes_of_node(node) if node is not None else []
    from servers.driver.models import VehicleType

    # Every class, not only the rows the plan names (review, 24 Dec): a "*" row raises every class
    # it covers, and a class the new version no longer names falls to the plan above it.
    named = {k for k in (plan.amounts or {}) if k != '*'}
    above = scopes[1:] if scopes and scopes[0] == plan.scope_code else scopes
    for vt in sorted(named | set(VehicleType.objects.values_list('type', flat=True))):
        current = resolve(plan.country, scopes, day, vt)
        if not _charged_now(current, vt):
            # Round 14 (24 Dec): a class riders are not offered yet (no plan, or a plan that leaves
            # its fee "to be decided") has no driver paying anything, so its first fee is not an
            # increase. The editor's preview already judged it so; the approval now agrees.
            continue
        after = plan if covers(plan, vt) else resolve(plan.country, above, day, vt)
        if after is None:
            continue
        fare = normal_trip_fare_minor(plan.country, vt) or 15000
        for n in PRESETS.values():
            new = simulate(after, vt, n, fare)['driver_pays_day_minor']
            old = simulate(current, vt, n, fare)['driver_pays_day_minor']
            if new > old:
                return True
    return False


def _charged_now(plan, vehicle_type):
    """Does `plan` (the one in force) charge drivers of this class today? The same test as
    `class_offered`: no plan, or a plan with no amount set for the class, charges nobody."""
    if plan is None:
        return False
    if plan.plan_type == PERCENT_COMMISSION:
        return True
    return any(v is not None for v in plan.amounts_for(vehicle_type).values())


def legal_cap_percent(country, state_code=''):
    from servers.pricing.regulation import commission_cap

    cap = commission_cap(country, state_code or None)
    return Decimal(cap) if cap is not None else Decimal('20.00')


def _money(minor, currency):
    """Fee text: "₹10 a trip" (paise only when there are any), dollars with cents."""
    from base.money import format_minor

    return format_minor(minor, currency)


def day_fee(plan, vehicle_type, fares_minor, *, day=None, first_trip_day=None, state_code='', label='Today'):
    """The fee for one driver-day under `plan`. `fares_minor` is the day's completed trip fares;
    `label` starts the explanation ("Today" live, the date once the day is charged)."""
    from base.market_dates import day_month

    cur = plan.currency or 'INR'
    n, total = len(fares_minor), sum(int(f) for f in fares_minor)
    if plan.plan_type == PERCENT_COMMISSION:
        return DayFee(0, 'charged', 'Commission is taken on each trip.', n, total)
    if n == 0:
        return DayFee(0, 'no_trips', 'No trips, no fee.', 0, 0)
    if plan.waiver_until and day and day < plan.waiver_until:
        return DayFee(0, 'waiver', f'No fee: launch waiver until {day_month(plan.waiver_until, plan.country)}.', n, total)
    if plan.waiver_first_days and day and first_trip_day and \
            day < first_trip_day + timedelta(days=plan.waiver_first_days):
        until = first_trip_day + timedelta(days=plan.waiver_first_days)
        first = ('your first day is free' if plan.waiver_first_days == 1
                 else f'your first {plan.waiver_first_days} days are free')
        return DayFee(0, 'waiver', f'No fee: {first} (until {day_month(until, plan.country)}).', n, total)
    if plan.earnings_floor_minor and total < plan.earnings_floor_minor:
        when = 'today' if label == 'Today' else f'on {label}'
        return DayFee(0, 'under_floor', f'No fee {when}: earnings under {_money(plan.earnings_floor_minor, cur)}.',
                      n, total)
    a = plan.amounts_for(vehicle_type)
    cap_pct = legal_cap_percent(plan.country, state_code)
    # India money is whole rupees end to end (owner, 23 Nov): each trip's legal ceiling is floored to
    # a whole rupee (never above the cap) and the configured amounts are whole rupees, half up, so
    # the day's fee is whole. USD keeps cents (`round_minor` changes nothing there).
    from base.money import round_minor
    legal = [round_minor(int((Decimal(int(f)) * cap_pct / 100).to_integral_value(ROUND_FLOOR)), cur, ROUND_FLOOR)
             for f in fares_minor]
    if plan.plan_type == DAILY_PASS:
        raw = round_minor(int(a.get('daily_pass_minor') or 0), cur)
        allowed = sum(legal)
        fee, per_trip = min(raw, allowed), []
        reduced = raw if fee < raw else None
        text = f'{label}: daily pass {_money(fee, cur)}'
    else:
        unit = round_minor(int(a.get('per_trip_fee_minor') or 0), cur)
        free_after = a.get('fee_free_after_trips')
        per_trip, reduced_any, raw_sum = [], False, 0
        for i, cap in enumerate(legal):
            want = 0 if (free_after and i >= int(free_after)) else unit
            raw_sum += want
            got = min(want, cap)
            reduced_any = reduced_any or got < want
            per_trip.append(got)
        fee = sum(per_trip)
        reduced = raw_sum if reduced_any else None
        charged_trips = sum(1 for x in per_trip if x)
        text = f'{label}: {plural(charged_trips, "trip")} × {_money(unit, cur)} = {_money(fee, cur)}'
    if not fee:
        # Round 22: a zero-fee plan read "0 trips × $0.00" after trips; count the trips done, not charged.
        return DayFee(0, 'charged', f'{label}: {plural(n, "trip")}, no platform fee', n, total, reduced, per_trip)
    if plan.daily_cap_minor is not None and fee > plan.daily_cap_minor:
        fee = round_minor(plan.daily_cap_minor, cur, ROUND_FLOOR)
        text = f'{text} (cap {_money(plan.daily_cap_minor, cur)})'
    elif plan.daily_cap_minor is not None:
        text = f'{text} (cap {_money(plan.daily_cap_minor, cur)})'
    return DayFee(fee, 'charged', text, n, total, reduced, per_trip)


# ---------------------------------------------------------------------------
# The end-of-day charge
# ---------------------------------------------------------------------------

def driver_timezone(driver, country):
    """The IANA zone of the driver's city (its service zone), else the country's: a driver's day
    closes at midnight where they drive (15 Nov: Treasure Valley on Mountain time)."""
    from base.countries import get_country
    from servers.pricing.models import ServiceZone

    home = getattr(driver, 'home_city_id', None)
    name = ''
    if home:
        name = (ServiceZone.objects.filter(geo_node_id=home).exclude(timezone_name='')
                .order_by('id').values_list('timezone_name', flat=True).first() or '')
    return name or get_country(country or None).default_timezone


def _day_bounds(country, day, tz_name=None):
    """[start, end) of a local day. Built from the date at midnight, so a 23- or 25-hour day
    (daylight saving) is exactly that long."""
    from zoneinfo import ZoneInfo

    from base.countries import get_country

    tz = ZoneInfo(tz_name or get_country(country or None).default_timezone)
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    nxt = day + timedelta(days=1)
    return start, datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)


def _state_code(zone):
    node = getattr(zone, 'geo_node', None)
    while node is not None and node.kind != 'state':
        node = node.parent
    return node.code.split('-')[-1] if node is not None else ''


def trip_class(trip):
    """The ride class a trip's fee is worked out for (11 Nov): the class booked; with none (a trip
    written without one), the class of the vehicle that drove it, else the driver's active vehicle."""
    if trip.requested_vehicle_type_id:
        return getattr(trip.requested_vehicle_type, 'type', '') or ''
    for vehicle in (getattr(trip, 'vehicle_id', None), getattr(getattr(trip, 'driver_id', None), 'active_vehicle', None)):
        vt = getattr(getattr(vehicle, 'vehicle_type_id', None), 'type', '') if vehicle is not None else ''
        if vt:
            return vt
    return ''


def day_trips(driver, country, day):
    from servers.ride.models import Trip

    start, end = _day_bounds(country, day, driver_timezone(driver, country))
    return list(Trip.objects.filter(driver_id=driver, status_id__status_code='completed',
                                    completed_at__gte=start, completed_at__lt=end,
                                    fee_plan_type__in=NON_COMMISSION)
                .select_related('zone', 'requested_vehicle_type', 'vehicle_id__vehicle_type_id', 'driver_id__active_vehicle__vehicle_type_id').order_by('completed_at', 'id'))


def first_trip_day(driver, country):
    from servers.ride.models import Trip

    first = (Trip.objects.filter(driver_id=driver, status_id__status_code='completed')
             .order_by('completed_at').values_list('completed_at', flat=True).first())
    if not first:
        return None
    from zoneinfo import ZoneInfo
    return first.astimezone(ZoneInfo(driver_timezone(driver, country))).date()


def charge_day(driver, country, day):
    """Write the day's `platform_fee` row (once). Returns the DriverDailyFee or None (no plan trips)."""
    from servers.rider.models import Wallet, WalletTransaction, get_wallet

    existing = DriverDailyFee.objects.filter(driver=driver, day=day).first()
    if existing is not None:
        return existing
    trips = day_trips(driver, country, day)
    if not trips:
        return None
    plan = DriverFeePlan.objects.get(pk=trips[0].fee_plan_id)
    if not in_force(plan, day):
        # 15 Nov: a trip keeps the plan it was booked under, but a plan retired (or never in force)
        # for this day charges nothing. Recorded as a zero row so the day is not looked at again.
        try:
            with transaction.atomic():
                return DriverDailyFee.objects.create(
                    driver=driver, day=day, plan=plan, plan_version=plan.version, currency=plan.currency,
                    trips=len(trips), fares_minor=0, fee_minor=0, reason='not_in_force',
                    explanation='No fee: the plan was not in force on this day.', trip_ids=[t.id for t in trips])
        except IntegrityError:
            return DriverDailyFee.objects.filter(driver=driver, day=day).first()
    vt = trip_class(trips[0])
    fares = [t.final_fare_minor if t.final_fare_minor is not None else (t.estimated_fare_minor or 0)
             for t in trips]
    from base.market_dates import day_month
    result = day_fee(plan, vt, fares, day=day, first_trip_day=first_trip_day(driver, country),
                     state_code=_state_code(trips[0].zone), label=day_month(day, country))
    if result.reduced_from_minor is not None:
        logger.warning('platform_fee_legal_guard', extra={
            'event': 'platform_fee_legal_guard', 'driver_id': driver.id, 'day': str(day),
            'wanted_minor': result.reduced_from_minor, 'charged_minor': result.fee_minor})
    try:
        with transaction.atomic():
            row = DriverDailyFee.objects.create(
                driver=driver, day=day, plan=plan, plan_version=plan.version, currency=plan.currency,
                trips=result.trips, fares_minor=result.fares_minor, fee_minor=result.fee_minor,
                guard_reduced_from_minor=result.reduced_from_minor, reason=result.reason,
                explanation=result.explanation[:255], trip_ids=[t.id for t in trips])
            if result.fee_minor:
                wallet = get_wallet(driver.user_id, Wallet.SCOPE_DRIVER, lock=True)
                txn = WalletTransaction.objects.create(
                    user_id=driver.user_id, currency=plan.currency, amount_minor=result.fee_minor,
                    txn_type='debit', status='completed', purpose=PURPOSE,
                    reference_id=f'DAY_{day:%Y%m%d}', idempotency_key=f'PLATFORM_FEE_{driver.id}_{day:%Y%m%d}')
                wallet.balance_minor -= result.fee_minor
                wallet.save(update_fields=['balance_minor'])
                row.wallet_transaction_id = txn.id
                row.save(update_fields=['wallet_transaction_id'])
    except IntegrityError:
        return DriverDailyFee.objects.filter(driver=driver, day=day).first()
    return row


def charge_yesterday(now=None):
    """Hourly: each driver's local day that has just ended, in their city's own time zone (a day
    closes at midnight there, 23 or 25 hours long across a clock change). Idempotent."""
    from zoneinfo import ZoneInfo

    from base.countries import COUNTRIES
    from servers.driver.models import Driver
    from servers.ride.models import Trip

    now = now or timezone.now()
    out = {}
    for code in COUNTRIES:
        # Every driver with a plan trip in the last two days; each is charged for their own yesterday.
        drivers = (Trip.objects.filter(status_id__status_code='completed', completed_at__gte=now - timedelta(hours=50),
                                       completed_at__lt=now, fee_plan_type__in=NON_COMMISSION,
                                       zone__country=code)
                   .values_list('driver_id', flat=True).distinct())
        n, days = 0, {}
        for driver in Driver.objects.filter(pk__in=list(drivers)).select_related('user_id'):
            tz = driver_timezone(driver, code)
            day = now.astimezone(ZoneInfo(tz)).date() - timedelta(days=1)
            days[tz] = str(day)
            try:
                if charge_day(driver, code, day) is not None:
                    n += 1
            except Exception:  # noqa: BLE001 - one driver never stops the others
                logger.exception('platform fee failed driver=%s day=%s', driver.id, day)
        out[code] = {'drivers': n, 'days': days}
    return out


def today_so_far(driver, country, now=None):
    """The driver's fee for today's completed trips, as the end-of-day job will work it out."""
    from zoneinfo import ZoneInfo
    day = (now or timezone.now()).astimezone(ZoneInfo(driver_timezone(driver, country))).date()
    trips = day_trips(driver, country, day)
    if not trips:
        return None
    plan = DriverFeePlan.objects.filter(pk=trips[0].fee_plan_id).first()
    if plan is None:
        return None
    vt = trip_class(trips[0])
    fares = [t.final_fare_minor if t.final_fare_minor is not None else (t.estimated_fare_minor or 0)
             for t in trips]
    result = day_fee(plan, vt, fares, day=day, first_trip_day=first_trip_day(driver, country),
                     state_code=_state_code(trips[0].zone))
    return {'fee_minor': result.fee_minor, 'cap_minor': plan.daily_cap_minor, 'currency': plan.currency,
            'explanation': result.explanation, 'plan_type': plan.plan_type}


# ---------------------------------------------------------------------------
# Commission the plan did not ask for (11 Nov)
# ---------------------------------------------------------------------------

def _commission_minor(driver):
    """`{trip_id: commission_minor}` as the driver's ledger settled it (the same rows Trips and
    Earnings show), so a trip without a settlement record is not missed."""
    from base.money import to_minor
    from servers.driver.earnings import settlement_rows
    from servers.driver.services import driver_currency

    cur = driver_currency(driver)
    out = {}
    for row in settlement_rows(driver, refunds=False):
        if row.trip_id is not None and row.commission is not None:
            out[row.trip_id] = out.get(row.trip_id, 0) + to_minor(row.commission, cur)
    return out


def overcharged(driver, country):
    """Days on which a non-commission plan was in force for the trip's city and class (or, before any
    plan existed, the plan in force now) but the trip settled with a percentage commission. Each day:
    `(day, plan, [(trip, commission_minor, refund_minor)])`. The refund is the commission less any
    plan fee the day would have owed with those trips counted, so the driver ends where the plan
    puts them."""
    from servers.ride.models import Trip

    trips = list(Trip.objects.filter(driver_id=driver, status_id__status_code='completed', fee_plan_type='',
                                     completed_at__isnull=False)
                 .select_related('zone', 'requested_vehicle_type', 'vehicle_id__vehicle_type_id', 'driver_id__active_vehicle__vehicle_type_id').order_by('completed_at', 'id'))
    commission = _commission_minor(driver)
    by_day = {}
    for t in trips:
        if commission.get(t.id, 0) <= 0 or t.zone is None:
            continue
        day = local_day(country, t.completed_at, t.zone)
        # A driver never pays for configuration written late (owner ruling, 11 Nov): a day before any
        # plan existed is judged by the plan in force now, waiver included.
        plan = resolve(country, scope_codes_of_zone(t.zone), day)
        if plan is None:
            plan = resolve(country, scope_codes_of_zone(t.zone))
            if plan is not None:
                _late_plan_alert(driver, country, day, plan)
        vt = trip_class(t)
        if plan is None or plan.plan_type not in NON_COMMISSION or not plan.amounts_for(vt):
            continue
        by_day.setdefault(day, (plan, vt, []))[2].append(t)
    first = first_trip_day(driver, country)
    out = []
    for day, (plan, vt, extra) in sorted(by_day.items()):
        counted_trips = day_trips(driver, country, day) + extra
        fares = [t.final_fare_minor if t.final_fare_minor is not None else (t.estimated_fare_minor or 0)
                 for t in counted_trips]
        owed = day_fee(plan, vt, fares, day=day, first_trip_day=first,
                       state_code=_state_code(extra[0].zone)).fee_minor
        charged = DriverDailyFee.objects.filter(driver=driver, day=day).values_list('fee_minor', flat=True).first() or 0
        still_owed = max(owed - charged, 0)
        rows = []
        for t in extra:
            c = commission[t.id]
            keep = min(c, still_owed)
            still_owed -= keep
            rows.append((t, c, c - keep))
        out.append((day, plan, rows))
    return out


def _late_plan_alert(driver, country, day, plan):
    """Every time a day with no plan is judged by today's (11 Nov): logged and one console alert per
    driver and day. In production every driver has a plan from day one, so this should never fire."""
    logger.warning('fee_plan_missing_for_day', extra={
        'event': 'fee_plan_missing_for_day', 'driver_id': driver.id, 'country': country, 'day': str(day),
        'judged_by_plan': plan.id})
    try:
        from servers.command_centre.models import DATA_INTEGRITY
        from servers.command_centre.services import raise_alert

        raise_alert(DATA_INTEGRITY, title=f'No fee plan on {day} for driver {driver.id}: judged by plan {plan.id} '
                                          f'({plan.plan_type} v{plan.version})',
                    payload={'driver_id': driver.id, 'country': country, 'day': str(day), 'plan_id': plan.id},
                    source_type='fee_plan_missing_for_day', source_id=f'{driver.id}:{day}')
    except Exception:  # noqa: BLE001 - the alert never stops a refund
        logger.exception('fee plan late alert failed')


def refund_overcharged(driver, country, *, apply=False):
    """One `platform_fee_refund` credit per overcharged trip (append-only, idempotent per trip).
    Returns `[(trip_id, day, commission_minor, refund_minor, written)]`."""
    from servers.rider.models import Wallet, WalletTransaction, get_wallet

    report = []
    for day, plan, rows in overcharged(driver, country):
        for trip, commission, refund in rows:
            key = f'PLATFORM_FEE_REFUND_TRIP_{trip.id}'
            done = WalletTransaction.objects.filter(idempotency_key=key).exists()
            written = False
            if apply and refund > 0 and not done:
                with transaction.atomic():
                    wallet = get_wallet(driver.user_id, Wallet.SCOPE_DRIVER, lock=True)
                    WalletTransaction.objects.create(
                        user_id=driver.user_id, currency=plan.currency, amount_minor=refund, txn_type='credit',
                        status='completed', purpose=REFUND_PURPOSE, reference_id=f'TRIP_{trip.id}',
                        idempotency_key=key)
                    wallet.balance_minor += refund
                    wallet.save(update_fields=['balance_minor'])
                written = True
            report.append((trip.id, day, commission, refund, written or done))
    return report


def refund_day(driver, day, *, apply=False):
    """Return a day's plan fee (15 Nov: Nov 14's $3.00 under a plan never approved). The same
    append-only `platform_fee_refund` credit as a trip refund, against `DAY_<yyyymmdd>`, idempotent
    per driver and day. Returns `(charged_minor, refund_minor, written)`; nothing for a day with no fee."""
    from servers.rider.models import Wallet, WalletTransaction, get_wallet

    fee = DriverDailyFee.objects.filter(driver=driver, day=day).first()
    if fee is None or not fee.fee_minor:
        return 0, 0, False
    key = f'PLATFORM_FEE_REFUND_DAY_{driver.id}_{day:%Y%m%d}'
    if WalletTransaction.objects.filter(idempotency_key=key).exists():
        return fee.fee_minor, fee.fee_minor, True
    if not apply:
        return fee.fee_minor, fee.fee_minor, False
    with transaction.atomic():
        wallet = get_wallet(driver.user_id, Wallet.SCOPE_DRIVER, lock=True)
        WalletTransaction.objects.create(
            user_id=driver.user_id, currency=fee.currency, amount_minor=fee.fee_minor, txn_type='credit',
            status='completed', purpose=REFUND_PURPOSE, reference_id=f'DAY_{day:%Y%m%d}', idempotency_key=key)
        wallet.balance_minor += fee.fee_minor
        wallet.save(update_fields=['balance_minor'])
    return fee.fee_minor, fee.fee_minor, True


# ---------------------------------------------------------------------------
# The words on the driver's screens (11 Nov): always from the plan in force
# ---------------------------------------------------------------------------

def plan_words(plan, vehicle_type, country=None):
    """A plan for one class in plain words (22 Nov): "₹20 a day", "₹10 a trip, at most ₹149 a day",
    "10% of each fare", "To be decided", with "first 60 days free" when it waives new drivers."""
    if plan is None:
        return None
    a = plan.amounts_for(vehicle_type)
    cur = plan.currency
    if not any(v is not None for v in a.values()):
        return 'To be decided'
    if _charges_nothing(plan, a):
        return 'No platform fee'
    if plan.plan_type == DAILY_PASS:
        text = f"{_money(a.get('daily_pass_minor') or 0, cur)} a day, only on a day with a trip"
    elif plan.plan_type == PERCENT_COMMISSION:
        text = f"{a.get('commission_percent')}% of each fare"
    else:
        text = f"{_money(a.get('per_trip_fee_minor') or 0, cur)} a trip"
        if plan.daily_cap_minor is not None:
            text += f', at most {_money(plan.daily_cap_minor, cur)} a day'
    if plan.waiver_first_days:
        text += f'; first {plural(plan.waiver_first_days, "day")} free'
    return text


def _driver_place(driver):
    from servers.payments.payout_config import driver_payout_country
    from servers.payments.payout_scope import scope_codes_of_node

    country = driver_payout_country(driver) or 'IN'
    home = getattr(driver, 'home_city', None)
    vehicle = getattr(driver, 'active_vehicle', None)
    vt = getattr(getattr(vehicle, 'vehicle_type_id', None), 'type', '') if vehicle is not None else ''
    return country, (scope_codes_of_node(home) if home else []), vt


def fee_notice(driver, today=None, lang='en'):
    """An approved change that has not started yet, for the driver (22 Nov: "notices of upcoming
    changes"): "From 30 Nov: ₹49 daily fee, charged only if you complete a trip", or None."""
    country, scopes, vt = _driver_place(driver)
    today = today or local_day(country)
    upcoming = (DriverFeePlan.objects.filter(country=country, status=ACTIVE, effective_from__gt=today,
                                             scope_code__in=list(scopes) + [''])
                .order_by('effective_from'))
    order = {code: i for i, code in enumerate(list(scopes) + [''])}
    for plan in sorted(upcoming, key=lambda p: (p.effective_from, order.get(p.scope_code, 99))):
        if covers(plan, vt):
            from base.market_dates import day_month

            words = _line_words(plan, vt, lang)
            return i18n_text('plan.notice', lang, date=day_month(plan.effective_from, country), words=words)
    return None


def _charges_nothing(plan, a):
    """A plan whose fee for this class is zero (Treasure Valley's launch plan): no platform fee."""
    keys = {DAILY_PASS: 'daily_pass_minor', PERCENT_COMMISSION: 'commission_percent'}.get(
        plan.plan_type, 'per_trip_fee_minor')
    return a.get(keys) is not None and float(a.get(keys) or 0) == 0


#: The plan's name as drivers read it (2 Dec review), by its stored type: a catalogue key, and in English.
PLAN_NAME_KEYS = {DAILY_PASS: 'plan.name.daily', PER_TRIP_FEE: 'plan.name.per_trip',
                  FAIR_SHARE: 'plan.name.fair_share', PERCENT_COMMISSION: 'plan.name.commission'}
PLAN_NAMES = {k: i18n_text(v, 'en') for k, v in PLAN_NAME_KEYS.items()}


COMMISSION_WORDS = i18n_text('plan.commission', 'en')


def _line_words(plan, vt, lang='en'):
    """The plan's real rule, every part from its stored fields (2 Dec review), so a console edit
    changes it: "₹10 a trip on days you earn ₹1,000 or more, free after 12 trips, at most ₹149 a day"."""
    cur, a = plan.currency, plan.amounts_for(vt)
    if _charges_nothing(plan, a):
        return i18n_text('plan.none', lang)
    if plan.plan_type == PERCENT_COMMISSION:
        return i18n_text('plan.percent', lang, percent=a.get('commission_percent'))
    if plan.plan_type == DAILY_PASS:
        text = i18n_text('plan.daily', lang, amount=_money(a.get('daily_pass_minor') or 0, cur))
    else:
        text = i18n_text('plan.per_trip', lang, amount=_money(a.get('per_trip_fee_minor') or 0, cur))
    if plan.earnings_floor_minor:
        text += i18n_text('plan.floor', lang, amount=_money(plan.earnings_floor_minor, cur))
    if plan.plan_type != DAILY_PASS and a.get('fee_free_after_trips'):
        text += i18n_text('plan.free_after', lang, n=a.get('fee_free_after_trips'))
    if plan.daily_cap_minor is not None and plan.plan_type != DAILY_PASS:
        text += i18n_text('plan.cap', lang, amount=_money(plan.daily_cap_minor, cur))
    return text


def _charged_words(row, lang='en'):
    """One day's plan as charged (8 Dec review): the plan version stored on the fee row, for the
    class of that day's trips, never the driver's vehicle now."""
    from servers.ride.models import Trip

    plan = row.plan
    trips = (Trip.objects.filter(id__in=row.trip_ids or []).select_related(
        'requested_vehicle_type', 'vehicle_id__vehicle_type_id', 'driver_id__active_vehicle__vehicle_type_id')
        .order_by('completed_at', 'id'))
    vt = next((c for c in (trip_class(t) for t in trips) if c), '')
    name = i18n_text(PLAN_NAME_KEYS.get(plan.plan_type) or 'plan.name.platform', lang)
    if not plan.amounts_for(vt):
        return name
    text = _line_words(plan, vt, lang)
    return f'{name}: {text[0].lower()}{text[1:]}' if text != i18n_text('plan.none', lang) else text


def period_plan_words(driver, first, last, lang='en'):
    """The plan(s) the driver was charged under from `first` to `last` (8 Dec review), from the
    stored fee rows, with commission-only days as their own plan: "Daily plan: ₹49 a day, only on
    days you complete a trip". More than one plan lists each with its dates, oldest first:
    "Per-trip plan: … (1 Dec–2 Dec); Daily plan: … (7 Dec)". A period with no trips: the plan in force."""
    from base.market_dates import day_month
    from servers.ride.models import Trip

    country = _driver_place(driver)[0]
    days = {r.day: _charged_words(r, lang) for r in DriverDailyFee.objects.filter(
        driver=driver, day__gte=first, day__lte=last).select_related('plan')}
    tz = driver_timezone(driver, country)
    start, _ = _day_bounds(country, first, tz)
    _, end = _day_bounds(country, last, tz)
    from zoneinfo import ZoneInfo

    for at in (Trip.objects.filter(driver_id=driver, status_id__status_code='completed', completed_at__gte=start,
                                   completed_at__lt=end).exclude(fee_plan_type__in=NON_COMMISSION)
               .values_list('completed_at', flat=True)):
        days.setdefault(at.astimezone(ZoneInfo(tz)).date(), i18n_text('plan.commission', lang))
    if not days:
        return fee_words(driver, today=last, lang=lang)
    runs = []
    for day in sorted(days):
        if runs and runs[-1][0] == days[day]:
            runs[-1][2] = day
        else:
            runs.append([days[day], day, day])
    if len(runs) == 1:
        return runs[0][0]

    def span(a, b):
        return day_month(a, country) if a == b else f'{day_month(a, country)}–{day_month(b, country)}'
    return '; '.join(f'{words} ({span(a, b)})' for words, a, b in runs)


def fee_words(driver, today=None, lang='en'):
    """How the driver's platform fee works, in a few words, from the plan in force for their city
    and class: "No fee until 1 Jan, then ₹10.00 a trip, at most ₹149.00 a day". Never fixed text."""
    from servers.payments.payout_config import driver_payout_country
    from servers.payments.payout_scope import scope_codes_of_node

    country, scopes, vt = _driver_place(driver)
    today = today or local_day(country)
    plan = resolve(country, scopes, today, vt or None)
    if plan is None and _fee_plan_market(driver):
        # 15 Nov: a market that charges by fee plan (USA) with no plan in force charges nothing,
        # and says so; it never shows a rate the owner has not approved.
        return i18n_text('plan.none', lang)
    if plan is None or not plan.amounts_for(vt):
        return i18n_text('plan.commission', lang)
    if plan.plan_type == PERCENT_COMMISSION and plan.amounts_for(vt).get('commission_percent') is None:
        return i18n_text('plan.commission', lang)
    text = _line_words(plan, vt, lang)
    name = i18n_text(PLAN_NAME_KEYS[plan.plan_type], lang) if plan.plan_type in PLAN_NAME_KEYS else None
    until = None
    if plan.waiver_until and today < plan.waiver_until:
        until = plan.waiver_until
    first = first_trip_day(driver, country) or today
    if plan.waiver_first_days and today < first + timedelta(days=plan.waiver_first_days):
        until = max(until or today, first + timedelta(days=plan.waiver_first_days))
    if until:
        from base.market_dates import day_month

        text = i18n_text('plan.waiver', lang, date=day_month(until, country), words=text)
    if name and text != i18n_text('plan.none', lang):
        return f'{name}: {text[0].lower()}{text[1:]}'
    return text[0].upper() + text[1:]


def _fee_plan_market(driver):
    """Whether drivers here pay a fee plan instead of a commission (`fee_plan_required`, USA)."""
    from servers.driver.records import market_of
    from servers.pricing.regulation import market_rules

    try:
        country, state = market_of(driver)
        return bool(market_rules(country or 'IN', state)['fee_plan_required'])
    except Exception:  # noqa: BLE001 - the words fall back to the commission wording
        return False


# ---------------------------------------------------------------------------
# The simulator (B3)
# ---------------------------------------------------------------------------

PRESETS = {'basic': 5, 'medium': 12, 'heavy': 20}


def simulate(plan, vehicle_type, trips_per_day, average_fare_minor, *, cost_per_trip_minor=0,
             commission_percent=None, state_code=''):
    """One plan at one preset: what the driver pays per day and month, their share, our cost and
    what SaaradhiGo keeps. A percent_commission plan uses `commission_percent`."""
    fares = [int(average_fare_minor)] * int(trips_per_day)
    total = sum(fares)
    if plan.plan_type == PERCENT_COMMISSION:
        pct = Decimal(str(commission_percent if commission_percent is not None
                          else plan.amounts_for(vehicle_type).get('commission_percent') or 0))
        from base.money import round_minor
        cur = plan.currency or 'INR'
        fee = sum(round_minor(int((Decimal(f) * pct / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP)), cur)
                  for f in fares)
        legal_ok = pct <= legal_cap_percent(plan.country, state_code)
    else:
        result = day_fee(plan, vehicle_type, fares, state_code=state_code)
        fee = result.fee_minor
        legal_ok = result.reduced_from_minor is None
    cost = int(cost_per_trip_minor) * len(fares)
    return {'plan_type': plan.plan_type, 'trips_per_day': int(trips_per_day),
            'fares_per_day_minor': total, 'driver_pays_day_minor': fee,
            'driver_takes_home_day_minor': total - fee,
            'driver_pays_month_minor': fee * 30,
            'driver_share_percent': round(100 * (total - fee) / total, 1) if total else None,
            'our_cost_day_minor': cost, 'we_keep_day_minor': fee - cost,
            'loses_money': fee - cost < 0, 'breaks_legal_share': not legal_ok}


def normal_trip_fare_minor(country, vehicle_type):
    """A normal trip for the activation check: 5 km, 15 min on the market's active rate card."""
    from servers.pricing.models import RateCard

    fares = [max(c.base_fare + c.per_km_fare * 5 + c.per_min_fare * 15, c.min_fare)
             for c in RateCard.objects.filter(is_active=True, vehicle_type__type__iexact=vehicle_type,
                                              zone__country=country)]
    # The cheapest market's normal trip: the most protective check.
    return int(min(fares) * 100) if fares else None


def breaks_legal_share_on_normal_trip(plan):
    """Classes for which the plan takes more than the legal share of a normal trip (activation
    is refused). Classes with no rate card are skipped."""
    cap = legal_cap_percent(plan.country)
    bad = []
    for vt in [k for k in (plan.amounts or {}) if k != '*']:
        fare = normal_trip_fare_minor(plan.country, vt)
        if not fare:
            continue
        a = plan.amounts_for(vt)
        if plan.plan_type in (PER_TRIP_FEE, FAIR_SHARE) and int(a.get('per_trip_fee_minor') or 0) > fare * cap / 100:
            bad.append(vt)
        if plan.plan_type == DAILY_PASS and int(a.get('daily_pass_minor') or 0) > fare * PRESETS['basic'] * cap / 100:
            bad.append(vt)
        if plan.plan_type == PERCENT_COMMISSION and Decimal(str(a.get('commission_percent') or 0)) > cap:
            bad.append(vt)
    return bad



def dated_explanation(fee, country):
    """A charged day's explanation with its date, also for rows written as "Today: ..." before 15 Nov."""
    from base.market_dates import day_month

    text = fee.explanation or ''
    return f'{day_month(fee.day, country)}:{text[6:]}' if text.startswith('Today:') else text
