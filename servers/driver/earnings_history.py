"""Earnings for any period since a driver joined (10 Nov v2), read from the settlement ledger.

Every figure comes from the same rows as /driver/earnings/period/: settled trips
(`earnings.settlement_rows`), the daily platform fee rows (`purpose='platform_fee'`), and payouts
paid (`TransactionHistory` against a withdrawal). So

    fares - platform fee + tips == you earned        (platform fee = commission + daily fee)
    ledger movement in the period == you earned - cash you collected

and the monthly statement (View, CSV, PDF) is this summary plus its trip and payout lines, with
the opening and closing balance from `payments.ledger.build_statement`. Tips do not exist (D5):
they are reported as zero with `tips_enabled: false`. Read only.
"""
import csv
import io
import logging
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import BigIntegerField, Q, Sum, Value
from django.db.models.functions import Coalesce

logger = logging.getLogger(__name__)

PERIODS = ('day', 'week', 'month', 'year', 'taxyear', 'custom')
MAX_CUSTOM_DAYS = 3 * 366
ZERO = Decimal('0.00')


class BadPeriod(ValueError):
    pass


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------

def _month_end(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def bounds(period, anchor, start=None, end=None):
    """First and last local date of the period holding `anchor`. The Indian tax year runs
    1 April to 31 March."""
    if period == 'day':
        return anchor, anchor
    if period == 'week':
        first = anchor - timedelta(days=anchor.weekday())
        return first, first + timedelta(days=6)
    if period == 'month':
        first = anchor.replace(day=1)
        return first, _month_end(first)
    if period == 'year':
        return date(anchor.year, 1, 1), date(anchor.year, 12, 31)
    if period == 'taxyear':
        y = anchor.year if anchor.month >= 4 else anchor.year - 1
        return date(y, 4, 1), date(y + 1, 3, 31)
    if period == 'custom':
        if start is None or end is None or end < start:
            raise BadPeriod('Choose a start date on or before the end date.')
        if (end - start).days > MAX_CUSTOM_DAYS:
            raise BadPeriod('Choose a range of at most three years.')
        return start, end
    raise BadPeriod('period must be day, week, month, year, taxyear or custom')


def shift(period, first, last, direction):
    """The anchor of the previous (-1) or next (+1) period."""
    if period == 'day':
        return first + timedelta(days=direction)
    if period == 'week':
        return first + timedelta(days=7 * direction)
    if period == 'month':
        return (first - timedelta(days=1)).replace(day=1) if direction < 0 else last + timedelta(days=1)
    if period in ('year', 'taxyear'):
        return first.replace(year=first.year + direction)
    span = (last - first).days + 1
    return first + timedelta(days=span * direction)


def _start(tz, d):
    return datetime.combine(d, time.min, tzinfo=tz)


def chart_unit(period, first, last):
    if period == 'day':
        return 'hour'
    if period in ('year', 'taxyear') or (last - first).days > 62:
        return 'month'
    return 'day'


def _bucket(unit, local_dt):
    if unit == 'hour':
        return f'{local_dt.hour:02d}'
    if unit == 'month':
        return local_dt.strftime('%Y-%m')
    return local_dt.date().isoformat()


def _bucket_keys(unit, first, last):
    if unit == 'hour':
        return [f'{h:02d}' for h in range(24)]
    keys, d = [], first
    while d <= last:
        key = d.strftime('%Y-%m') if unit == 'month' else d.isoformat()
        if key not in keys:
            keys.append(key)
        d += timedelta(days=1)
    return keys


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------

def _fee_rows(driver, since=None, until=None):
    from servers.payments.ledger import counted
    from servers.pricing.fee_plans import PURPOSE, REFUND_PURPOSE
    from servers.rider.models import WalletTransaction

    # A refund for a trip is on that trip's row (`settlement_rows`), on the trip's day; not here. A
    # refund of a whole day's fee (`DAY_<yyyymmdd>`, 15 Nov) is a fee line with the sign turned.
    qs = counted(WalletTransaction.objects.filter(
        Q(purpose=PURPOSE) | Q(purpose__in=(REFUND_PURPOSE, 'whole_rupee_correction'), reference_id__startswith='DAY_'),
        user_id=driver.user_id_id))
    if since is not None:
        qs = qs.filter(created_at__gte=since)
    if until is not None:
        qs = qs.filter(created_at__lt=until)
    return list(qs.order_by('created_at', 'id'))


def _payout_rows(driver, since=None, until=None):
    from servers.payments.models import TransactionHistory

    qs = TransactionHistory.objects.filter(driver_id=driver, withdrawal_request__isnull=False, status='completed')
    if since is not None:
        qs = qs.filter(created_at__gte=since)
    if until is not None:
        qs = qs.filter(created_at__lt=until)
    return list(qs.order_by('created_at', 'id'))


def _fee_note(row, notes):
    """The day's explanation for a fee line; a refund of a day's fee (15 Nov) says so."""
    from servers.pricing.fee_plans import REFUND_PURPOSE

    if row.purpose == REFUND_PURPOSE:
        from datetime import date

        from base.market_dates import day_month

        ref = row.reference_id or ''
        day = (day_month(date(int(ref[4:8]), int(ref[8:10]), int(ref[10:12])), 'US' if row.currency == 'USD' else 'IN')
               if ref.startswith('DAY_') and len(ref) == 12 else '')
        return f'Platform fee refunded{f" for {day}" if day else ""}'
    return notes.get(row.reference_id, '')


def _fee_amount(row):
    from base.money import from_minor

    amount = from_minor(row.amount_minor, row.currency)
    return amount if row.txn_type == 'debit' else -amount


def _payout_amount(row):
    from base.money import from_minor

    return from_minor(row.amount_minor, row.currency)


class _Data:
    """Settled trips, platform fee rows and payouts for `[since, until)`, loaded once."""

    def __init__(self, driver, since=None, until=None):
        from .earnings import settlement_rows

        self.trips = list(reversed(settlement_rows(driver, since=since, until=until)))
        self.fees = _fee_rows(driver, since, until)
        self.payouts = _payout_rows(driver, since, until)


def summarise_period(trips, fees, payouts, tz, currency=None):
    from base.money import round_money

    from .earnings import summarise

    t = summarise(trips)
    daily_fee = sum((_fee_amount(r) for r in fees), ZERO)
    commission = t['total_commission']
    paid = sum((_payout_amount(r) for r in payouts), ZERO)
    days = {r.created_at.astimezone(tz).date() for r in trips if r.created_at is not None}
    trips_n = t['total_trips']
    return {
        'trips': trips_n,
        'days_driven': len(days),
        'fares': t['total_gross'],
        # The average is worked out, then rounded: whole rupees for INR (owner, 23 Nov), cents for USD.
        'avg_fare': ((round_money(t['total_gross'] / trips_n, currency) if currency
                      else (t['total_gross'] / trips_n).quantize(Decimal('0.01'))) if trips_n else ZERO),
        'commission': commission,
        'daily_fee': daily_fee,
        'platform_fee': commission + daily_fee,
        'tips': ZERO,
        'tip_riders': 0,
        # 2 Dec review: "You earned" is trip earnings before the daily platform fees, as the
        # earnings card and the statement read it; "After platform fees" takes them off.
        'earned': t['total_net'],
        'after_fees': t['total_net'] - daily_fee,
        'paid_to_bank': paid,
        'payouts': len(payouts),
        'cash_collected': t['cash_collected'],
        'unresolved_trips': t['unresolved_trips'],
    }


def _tips_enabled(driver):
    """14 Nov: tips are a market rule (USA on, India off)."""
    from servers.pricing.regulation import market_rules

    from .records import market_of

    country, state = market_of(driver)
    return bool(market_rules(country or 'IN', state)['tips_enabled'])


def cash_allowed_for(driver):
    """14 Nov: cash is a market rule (Idaho 49-3712 bans it); the driver pages hide cash wording."""
    from servers.pricing.regulation import market_rules

    from .records import market_of

    country, state = market_of(driver)
    return bool(market_rules(country or 'IN', state)['cash_allowed'])


def _with_tips(driver, summary, first, last, tz):
    """Add the period's tips (100% the driver's) to the summary and to what they earned."""
    from datetime import datetime, time, timedelta

    from base.money import from_minor
    from servers.payments.models import Tip

    start = datetime.combine(first, time.min, tz)
    end = datetime.combine(last + timedelta(days=1), time.min, tz)
    tips = list(Tip.objects.filter(driver=driver, status='succeeded', created_at__gte=start, created_at__lt=end)
                .values_list('amount_minor', 'currency'))
    if not tips:
        return summary
    total = sum((from_minor(m, c) for m, c in tips), ZERO)
    return {**summary, 'tips': total, 'tip_riders': len(tips), 'earned': summary['earned'] + total,
            'after_fees': summary['after_fees'] + total}


def tips_by_trip(driver, trip_ids):
    """15 Nov: each trip's tip (100% the driver's), so every per-trip row adds up to the cards."""
    from base.money import from_minor
    from servers.payments.models import Tip

    ids = [i for i in trip_ids if i]
    if not ids:
        return {}
    return {t: from_minor(m, c) for t, m, c in Tip.objects.filter(driver=driver, status='succeeded', trip_id__in=ids)
            .values_list('trip_id', 'amount_minor', 'currency')}


def tips_between(driver, since, until):
    """[(created_at, amount)] of the driver's tips in `[since, until)`, as `_with_tips` counts them."""
    from base.money import from_minor
    from servers.payments.models import Tip

    qs = Tip.objects.filter(driver=driver, status='succeeded')
    if since is not None:
        qs = qs.filter(created_at__gte=since)
    if until is not None:
        qs = qs.filter(created_at__lt=until)
    return [(at, from_minor(m, c)) for at, m, c in qs.values_list('created_at', 'amount_minor', 'currency')]


def _strings(summary):
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in summary.items()}


def fee_note(driver, first=None, last=None):
    """How the platform fee is worked out (11 Nov): for a period, the plan(s) actually charged in it
    (8 Dec review); without one, the driver's plan now. Never fixed text."""
    from servers.pricing.fee_plans import fee_words, period_plan_words

    try:
        return period_plan_words(driver, first, last) if first and last else fee_words(driver)
    except Exception:  # noqa: BLE001 - the card shows without its note
        logger.exception('fee note failed driver=%s', driver.id)
        return ''


def joined_on(driver, tz):
    """The first local date there can be earnings: joining, or the first trip if earlier."""
    from servers.rider.models import WalletTransaction
    from .earnings import SETTLEMENT_PURPOSES

    days = []
    joined = getattr(driver.user_id, 'date_joined', None)
    if joined:
        days.append(joined.astimezone(tz).date())
    first = (WalletTransaction.objects.filter(user_id=driver.user_id_id, purpose__in=SETTLEMENT_PURPOSES,
                                              status='completed')
             .order_by('created_at').values_list('created_at', flat=True).first())
    if first:
        days.append(first.astimezone(tz).date())
    return min(days) if days else None


# ---------------------------------------------------------------------------
# The views' bodies
# ---------------------------------------------------------------------------

def history(driver, period, anchor=None, start=None, end=None):
    from base.market_time import driver_timezone
    from .services import driver_currency

    tz = driver_timezone(driver)
    today = datetime.now(tz).date()
    first, last = bounds(period, anchor or today, start, end)
    data = _Data(driver, _start(tz, first), _start(tz, last + timedelta(days=1)))
    summary = summarise_period(data.trips, data.fees, data.payouts, tz, driver_currency(driver))

    unit = chart_unit(period, first, last)
    # Each bar carries its breakdown (11 Nov), for the chart's tap or hover: fares, platform fee, earned.
    bars = {k: {'key': k, 'earned': ZERO, 'after_fees': ZERO, 'trips': 0, 'fares': ZERO, 'platform_fee': ZERO,
                'tips': ZERO}
            for k in _bucket_keys(unit, first, last)}
    for r in data.trips:
        if r.created_at is None:
            continue
        b = bars.get(_bucket(unit, r.created_at.astimezone(tz)))
        if b is not None:
            b['trips'] += 1
            b['earned'] += r.net or ZERO
            b['after_fees'] += r.net or ZERO
            b['fares'] += r.gross or ZERO
            b['platform_fee'] += r.commission or ZERO
    for f in data.fees:
        b = bars.get(_bucket(unit, f.created_at.astimezone(tz)))
        if b is not None:
            b['after_fees'] -= _fee_amount(f)
            b['platform_fee'] += _fee_amount(f)

    # 15 Nov: each bar's tips, so the bars add up to the cards (which count tips).
    for at, amount in tips_between(driver, _start(tz, first), _start(tz, last + timedelta(days=1))):
        b = bars.get(_bucket(unit, at.astimezone(tz)))
        if b is not None:
            b['tips'] += amount
            b['earned'] += amount
            b['after_fees'] += amount

    joined = joined_on(driver, tz)
    return {
        'period': period, 'start': first.isoformat(), 'end': last.isoformat(),
        'timezone': getattr(tz, 'key', str(tz)), 'currency': driver_currency(driver),
        'today': today.isoformat(), 'joined': joined.isoformat() if joined else None,
        'has_prev': joined is not None and first > joined,
        'has_next': last < today,
        'prev': shift(period, first, last, -1).isoformat(), 'next': shift(period, first, last, 1).isoformat(),
        'summary': {**_strings(_with_tips(driver, summary, first, last, tz)),
                    'fee_note': fee_note(driver, first, min(last, today)),
                    'tips_enabled': _tips_enabled(driver), 'cash_allowed': cash_allowed_for(driver)},
        'chart': {'unit': unit, 'bars': [{**b, 'earned': str(b['earned']), 'after_fees': str(b['after_fees']),
                                          'fares': str(b['fares']),
                                          'platform_fee': str(b['platform_fee']), 'tips': str(b['tips'])}
                                         for b in bars.values()]},
    }


def months(driver):
    """Every month since the driver joined, newest first; the current one is `so_far`."""
    from base.market_time import driver_timezone
    from .services import driver_currency

    tz = driver_timezone(driver)
    today = datetime.now(tz).date()
    joined = joined_on(driver, tz) or today
    data = _Data(driver)

    def month_of(dt):
        return dt.astimezone(tz).strftime('%Y-%m')

    out = []
    m = today.replace(day=1)
    while m >= joined.replace(day=1):
        key = m.strftime('%Y-%m')
        s = summarise_period([r for r in data.trips if r.created_at and month_of(r.created_at) == key],
                             [f for f in data.fees if month_of(f.created_at) == key],
                             [p for p in data.payouts if month_of(p.created_at) == key], tz,
                             driver_currency(driver))
        # 14 Nov: the month's tips too, as the history and the dashboard count them.
        s = _with_tips(driver, s, m, _month_end(m), tz)
        out.append({'month': key, 'so_far': m == today.replace(day=1), **_strings(s)})
        m = (m - timedelta(days=1)).replace(day=1)
    return {'currency': driver_currency(driver), 'joined': joined.strftime('%Y-%m'), 'months': out}


def statement(driver, year, month):
    """One month: who, the summary, every trip and payout line, and the ledger's opening and closing."""
    from base.market_time import driver_timezone
    from servers.payments.ledger import build_statement
    from . import requirements as req
    from .services import driver_currency

    tz = driver_timezone(driver)
    first = date(year, month, 1)
    last = _month_end(first)
    since, until = _start(tz, first), _start(tz, last + timedelta(days=1))
    data = _Data(driver, since, until)
    # 14 Nov: the statement counts the month's tips, as the screen does.
    summary = _with_tips(driver, summarise_period(data.trips, data.fees, data.payouts, tz, driver_currency(driver)),
                         first, last, tz)
    ledger = build_statement(driver, since, until)
    country = req.for_driver(driver)['country']
    from base.encrypted import mask

    pan = mask(driver.pan_number) if country == 'IN' and driver.pan_number else None
    from django.conf import settings
    from servers.admin_access.masking import mask_phone
    from servers.pricing.fee_plan_models import DriverDailyFee

    from servers.pricing.fee_plans import dated_explanation

    notes = {f'DAY_{r.day:%Y%m%d}': dated_explanation(r, country) for r in DriverDailyFee.objects.filter(
        driver=driver, day__gte=first - timedelta(days=1), day__lte=last)}
    today = datetime.now(tz).date()
    produced = datetime.now(tz)
    home = getattr(driver, 'home_city', None)
    tips = tips_by_trip(driver, [r.trip_id for r in data.trips])
    from servers.ride.models import Trip
    trip_refs = dict(Trip.objects.filter(id__in=[r.trip_id for r in data.trips]).values_list('id', 'public_ref'))
    from .earnings import summarise

    t = summarise(data.trips)
    # 2 Dec review: the summary is the earnings card's sum, every figure from the ledger.
    total = balance_sum(driver, since, until, t['total_net'], summary.get('tips') or ZERO,
                        t['extras_paid_back'], t['cash_collected'])
    trip_rows = [{'at': r.created_at.astimezone(tz).isoformat() if r.created_at else None,
                  'trip_id': r.trip_id, 'trip_ref': trip_refs.get(r.trip_id), 'method': r.method, 'fare': _s(r.gross),
                  'fee': _s(r.commission),
                  # 15 Nov: the trip's tip, and what it earned with it, as the cards count it.
                  'tip': _s(tips.get(r.trip_id, ZERO)),
                  'earned': _s(None if r.net is None else r.net + tips.get(r.trip_id, ZERO)),
                  # 2 Dec review: earned + tolls paid back = the cash the driver collected on a cash trip.
                  'tolls': _s(r.extras_paid_back or ZERO),
                  'cash': _s((r.cash_in_hand() or ZERO) if r.driver_holds_cash else ZERO)} for r in data.trips]
    return {
        'driver': driver.user_id.full_name or '', 'pan_masked': pan, 'country': country,
        # Who and from whom (11 Nov): a statement a bank or the tax office can read on its own.
        'phone_masked': mask_phone(driver.user_id.phone_number) or '',
        'city': getattr(home, 'name', '') or '',
        # The entity operating the driver's market (13 Nov, base/legal_entity.py).
        'company': _company(country),
        'number': f'SG-{first:%Y%m}-{driver.public_ref or driver.id}', 'produced_on': produced.date().isoformat(),
        'fee_note': fee_note(driver, first, min(last, today)),
        'plan': plan_line(driver, first, min(last, today)),
        'tz': getattr(tz, 'key', None) or str(tz),
        'month': first.strftime('%Y-%m'), 'start': first.isoformat(), 'end': last.isoformat(),
        'so_far': first <= today <= last, 'currency': driver_currency(driver),
        # 1 Dec review: no Tips lines where the market has no tips (India), unless one arrived.
        'tips_enabled': bool(_tips_enabled(driver) or summary.get('tips')),
        'summary': _strings(summary),
        'opening': ledger and str(_minor(ledger['opening_minor'], ledger['currency'])),
        'closing': ledger and str(_minor(ledger['closing_minor'], ledger['currency'])),
        'trips': trip_rows,
        # A Fee column only where the plan takes a fee from each trip (2 Dec review).
        'fee_column': any(Decimal(r['fee'] or 0) for r in trip_rows),
        # Fare only where it reads differently from what the driver earned (paise apart is the same).
        'fare_column': any(money_text(r['fare'], driver_currency(driver)) != money_text(r['earned'], driver_currency(driver))
                           for r in trip_rows),
        'tolls_column': any(Decimal(r['tolls'] or 0) for r in trip_rows),
        'cash_column': any(Decimal(r['cash'] or 0) for r in trip_rows),
        'sum': {k: _s(v) for k, v in total.items()},
        'fees': [{'at': f.created_at.astimezone(tz).isoformat(), 'day': _fee_day(f, tz), 'amount': str(_fee_amount(f)),
                  'note': _fee_note(f, notes)} for f in data.fees],
        'payouts': [{'at': p.created_at.astimezone(tz).isoformat(), 'amount': str(_payout_amount(p)),
                     'method': p.method, 'withdrawal_id': p.withdrawal_request_id} for p in data.payouts],
    }


def _s(v):
    return None if v is None else str(v)


def _fee_day(row, tz):
    """The day a daily fee is for (DAY_yyyymmdd), else the day it was taken."""
    ref = row.reference_id or ''
    if ref.startswith('DAY_') and len(ref) == 12:
        return f'{ref[4:8]}-{ref[8:10]}-{ref[10:12]}'
    return row.created_at.astimezone(tz).date().isoformat()


def plan_line(driver, first, last):
    """The plan(s) charged in the period, named (8 Dec review: from the fee rows, not the vehicle
    now): "Per-trip plan: ₹10 a trip, at most ₹149 a day"."""
    from servers.pricing import fee_plans

    try:
        return fee_plans.period_plan_words(driver, first, last)
    except Exception:  # noqa: BLE001 - the statement prints without its plan line
        logger.exception('plan line failed driver=%s', driver.id)
        return ''


def balance_sum(driver, since, until, net, tips, extras, cash):
    """The earnings card's sum (1 Dec review) for [since, until), from the ledger:
    balance before + earned + tolls paid back - cash collected + other changes = balance now.
    Other changes are payouts, daily fees and adjustments, so the lines always add up. {} without a wallet."""
    from base.money import from_minor
    from servers.driver.toll_claims import PURPOSE_TOLL_CLAIM
    from servers.payments.ledger import build_statement
    from servers.rider.models import WalletTransaction

    claims = WalletTransaction.objects.filter(
        user_id=driver.user_id_id, purpose=PURPOSE_TOLL_CLAIM, status='completed', txn_type='credit',
        created_at__gte=since, created_at__lt=until).aggregate(m=Sum('amount_minor'))['m'] or 0
    st = build_statement(driver, since, until)
    if st is None:
        return {}
    cur = st['currency']
    tolls = (extras or ZERO) + from_minor(claims, cur)
    earned = (net or ZERO) + (tips or ZERO)
    period = earned + tolls - (cash or ZERO)
    before, now = from_minor(st['opening_minor'], cur), from_minor(st['closing_minor'], cur)
    return {'balance_before': before, 'earned': earned, 'tolls_paid_back': tolls, 'cash_collected': cash or ZERO,
            'period_balance': period, 'other_changes': now - before - period, 'balance_now': now}


def money_text(v, currency, sign=False):
    """An amount as the driver reads it: "₹1,530" (India, whole rupees), "$12.50" elsewhere; a minus
    for a debit, and a plus too when sign is set. Never "INR" or "Rs" (2 Dec review)."""
    from base.money import format_money, normalize_currency

    if v in (None, ''):
        return ''
    v = Decimal(str(v))
    if normalize_currency(currency) == 'INR':
        v = v.quantize(Decimal('1'), ROUND_HALF_UP)
        text = f'₹{abs(v):,}'
    else:
        text = format_money(abs(v), currency)
    return ('−' if v < 0 else '+' if sign and v > 0 else '') + text


def _minor(v, currency):
    from base.money import from_minor

    return from_minor(v, currency)


def ledger_movement(driver, since, until):
    """The wallet movement from trips and platform fees in `[since, until)` (for the tests)."""
    from servers.payments.ledger import counted, SIGNED
    from servers.pricing.fee_plans import PURPOSE, REFUND_PURPOSE
    from servers.rider.models import WalletTransaction
    from .earnings import SETTLEMENT_PURPOSES

    rows = counted(WalletTransaction.objects.filter(
        user_id=driver.user_id_id, purpose__in=(*SETTLEMENT_PURPOSES, PURPOSE, REFUND_PURPOSE),
        created_at__gte=since, created_at__lt=until))
    return rows.aggregate(t=Coalesce(Sum(SIGNED), Value(0), output_field=BigIntegerField()))['t']


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def _tips_on(st):
    """Tips lines only where the market has tips (1 Dec review); older payloads keep them."""
    return st.get('tips_enabled', True)


def sum_rows(st):
    """The summary as a sum (2 Dec review): [label, amount] rows, signed, that add up.
    An older payload without the ledger sum falls back to its flat lines."""
    cur, x = st['currency'], st.get('sum') or {}
    if not x:
        s = st['summary']
        return [['Trips', str(s['trips'])], ['You earned', money_text(s['earned'], cur)],
                ['Cash you collected', money_text(s['cash_collected'], cur)]]
    return [['Trips', str(st['summary']['trips'])],
            ['Opening balance', money_text(x['balance_before'], cur)],
            ['You earned', money_text(x['earned'], cur, sign=True)],
            ['Tolls paid back', money_text(x['tolls_paid_back'], cur, sign=True)],
            ['Cash you collected', money_text(-Decimal(x['cash_collected']), cur, sign=True)],
            ['Payouts and fees', money_text(x['other_changes'], cur, sign=True)],
            ['Closing balance', money_text(x['balance_now'], cur)]]


def after_fees_rows(st):
    """You earned, Platform fee, After platform fees: the order of every Earnings screen (2 Dec
    review), under the sum; None when no daily fee was taken."""
    s, cur = st['summary'], st['currency']
    fee = Decimal(str(s.get('daily_fee') or 0))
    if s.get('after_fees') is None or not fee:
        return None
    return [['You earned', money_text(s['earned'], cur)], ['Platform fee', money_text(-fee, cur)],
            ['After platform fees', money_text(s['after_fees'], cur)]]


def _fee_on(st):
    return st.get('fee_column', True)


def _cols(st):
    """(header, cell) pairs for the trips table; older payloads keep Fare and drop the new columns."""
    cur = st['currency']
    m = lambda k: (lambda t: money_text(t.get(k), cur))  # noqa: E731
    cols = [('Date and time', lambda t: _when(st, t['at'])),
            ('Trip', lambda t: t.get('trip_ref') or (f"#{t['trip_id']}" if t['trip_id'] else '')),
            ('Paid by', lambda t: (t['method'] or '').capitalize())]
    if st.get('fare_column', True):
        cols.append(('Fare', m('fare')))
    if _fee_on(st):
        cols.append(('Fee', m('fee')))
    if _tips_on(st):
        cols.append(('Tip', m('tip')))
    cols.append(('You earned', m('earned')))
    if st.get('tolls_column'):
        cols.append(('Tolls paid back', m('tolls')))
    if st.get('cash_column'):
        cols.append(('Cash collected', m('cash')))
    return cols


def _trip_head(st):
    return [h for h, _ in _cols(st)]


def _trip_cells(st, t):
    return [f(t) for _, f in _cols(st)]


def _month_label(st):
    d = date.fromisoformat(st['start'])
    return d.strftime('%B %Y') + (' (so far)' if st['so_far'] else '')


def _day(st, iso):
    """A date in the market's order: "Nov 14, 2026" in the USA (15 Nov), "2 Dec 2026" in India (2 Dec)."""
    from base.market_dates import full_date, is_us

    d = date.fromisoformat(iso[:10])
    return full_date(d, 'US') if is_us(st['country']) else f'{d.day} {d:%b %Y}'


def _when(st, iso):
    """A local date and time as the files print it: "Nov 14, 2026, 7:30 PM" or "02/11/2026 09:10"."""
    from base.market_dates import clock, is_us

    if not iso:
        return ''
    if is_us(st['country']):
        return f"{_day(st, iso)}, {clock(datetime.fromisoformat(iso), 'US')}"
    from zoneinfo import ZoneInfo

    local = datetime.fromisoformat(iso).astimezone(ZoneInfo(st.get('tz') or 'Asia/Kolkata'))
    return f"{_day(st, local.date().isoformat())}, {local:%I:%M %p}".replace(', 0', ', ') + f' {local.tzname()}'


def _company(country):
    from base import legal_entity

    e = legal_entity.entity(country)
    return {'name': e.get('legal_name', ''), 'address': e.get('registered_address', ''),
            'cin': e.get('cin', ''), 'gstin': e.get('gstin', '') if e.get('gst_registered') else ''}


def _identity_rows(st):
    """The statement's header lines (11 Nov): the company, the statement, the driver, the period.
    A company line that is not configured is left out, never invented (docs/config-required.md)."""
    c = st['company']
    rows = [['Issued by', c['name']]] if c['name'] else []
    if c['address']:
        rows.append(['Registered address', c['address']])
    if c.get('cin'):
        rows.append(['CIN', c['cin']])
    if c['gstin']:
        rows.append(['GSTIN', c['gstin']])
    rows += [['Statement number', st['number']], ['Produced on', _day(st, st['produced_on'])], ['Driver', st['driver'] or '-'],
             ['Phone', st['phone_masked'] or '-']]
    if st['pan_masked']:
        rows.append(['PAN', st['pan_masked']])
    if st['city']:
        rows.append(['City', st['city']])
    rows.append(['Period', f"{_month_label(st)}: {_day(st, st['start'])} to {_day(st, st['end'])}"])
    if st.get('plan') or st.get('fee_note'):
        rows.append(['Plan', st.get('plan') or st['fee_note']])
    return rows


def statement_csv(st):
    """The statement as rows a spreadsheet opens (UTF-8 with a BOM, so Excel shows the rupee sign)."""
    buf = io.StringIO()
    buf.write('\ufeff')
    w = csv.writer(buf)
    cur = st['currency']
    w.writerow(['SaaradhiGo earnings statement'])
    for row in _identity_rows(st):
        w.writerow(row)
    w.writerow([])
    w.writerow(['Summary'])
    for row in sum_rows(st):
        w.writerow(row)
    w.writerows(after_fees_rows(st) or [])
    w.writerow([])
    w.writerow(['Trips'])
    w.writerow(_trip_head(st))
    for t in st['trips']:
        w.writerow(_trip_cells(st, t))
    w.writerow([])
    w.writerow(['Daily platform fees'])
    w.writerow(['Date', 'Amount', 'Note'])
    for f in st['fees']:
        w.writerow([_day(st, f.get('day') or f['at']), money_text(f['amount'], cur), f['note']])
    w.writerow([])
    w.writerow(['Payouts'])
    w.writerow(['Date and time', 'Amount', 'Method'])
    for p in st['payouts']:
        w.writerow([_when(st, p['at']), money_text(p['amount'], cur), p['method']])
    return buf.getvalue()


def statement_pdf(st):
    """The statement as a PDF on the receipt's type scale (2 Dec review): who and the plan at 12 pt,
    the summary as a sum at 12 pt with the closing balance at 15 pt, the detail tables at 10.5 pt."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table

    from base import pdf_style as sg

    cur = st['currency']
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=sg.TOP,
                            bottomMargin=14 * mm, title=f"SaaradhiGo statement {st['month']}", author='SaaradhiGo')
    ss = sg.styles(rupee=True)
    cell, value = ss['cell'], ss['value']
    # A section title never ends a page on its own (2 Dec QA proof).
    from reportlab.lib.styles import ParagraphStyle
    h2 = ParagraphStyle('sg-title-keep', parent=ss['title'], keepWithNext=1)
    story = [Paragraph('Earnings statement', ss['heading'])]
    who = [[k, Paragraph(str(v), value)] for k, v in _identity_rows(st)]
    story += [Spacer(1, 6), Table(who, colWidths=[44 * mm, 134 * mm], style=sg.facts(size=sg.BODY, rupee=True))]
    rows = sum_rows(st)
    story += [Paragraph('Summary', h2),
              Table(rows, colWidths=[80 * mm, 45 * mm], hAlign='LEFT',
                    style=sg.table(header=False, totals=[len(rows) - 1] if st.get('sum') else [], right_from=1,
                                   size=sg.BODY, total_size=sg.TITLE, rupee=True))]
    after = after_fees_rows(st)
    if after:
        story += [Spacer(1, 6), Table(after, colWidths=[80 * mm, 45 * mm], hAlign='LEFT',
                                      style=sg.table(header=False, totals=[2], right_from=1, size=sg.BODY, rupee=True))]
    head = _trip_head(st)
    fixed = [50, 36, 16]
    rest = (178 - sum(fixed)) / (len(head) - 3)
    widths = fixed + [rest] * (len(head) - 3)
    # Two-word headers wrap inside their column, bold like the rest of the header row; numbers right.
    hl = ParagraphStyle('sg-head', parent=cell, fontName=sg._fonts(True)[1], textColor=sg.TEXT_2)
    hr = ParagraphStyle('sg-head-r', parent=hl, alignment=2)
    head = [Paragraph(h, hr if i >= 3 else hl) if len(h) > 10 else h for i, h in enumerate(head)]
    trips = [head] + [[Paragraph(c, cell) if i == 0 else c for i, c in enumerate(_trip_cells(st, t))]
                      for t in st['trips']]
    story += [Paragraph(f"Trips ({len(st['trips'])})", h2),
              Table(trips, colWidths=[w * mm for w in widths], style=sg.table(right_from=3, rupee=True), repeatRows=1)]
    if st['fees']:
        fees = [['Date', 'Amount', 'Note']] + [[_day(st, f.get('day') or f['at']), money_text(f['amount'], cur),
                                                 Paragraph(f['note'], cell)] for f in st['fees']]
        story += [Paragraph('Daily platform fees', h2),
                  Table(fees, colWidths=[32 * mm, 26 * mm, 120 * mm], repeatRows=1, style=sg.table(rupee=True))]
    story.append(Paragraph(f"Payouts ({len(st['payouts'])})", h2))
    if st['payouts']:
        payouts = [['Date and time', 'Amount', 'Method']] + [
            [Paragraph(_when(st, p['at']), cell), money_text(p['amount'], cur), p['method']] for p in st['payouts']]
        story.append(Table(payouts, colWidths=[56 * mm, 30 * mm, 40 * mm], repeatRows=1, style=sg.table(rupee=True),
                           hAlign='LEFT'))
    else:
        story.append(Paragraph('No payouts in this period.', ss['text']))
    band = sg.band('Earnings statement', rupee=True)
    doc.build(story, onFirstPage=band, onLaterPages=band)
    return buf.getvalue()
