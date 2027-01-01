"""Earnings history for the driver web and app (10 Nov v2). See servers.driver.earnings_history.

  GET earnings/history/?period=day|week|month|year|taxyear|custom&date=YYYY-MM-DD[&start=&end=]
  GET earnings/months/                     every month since joining, newest first
  GET earnings/statement/?month=YYYY-MM&as=json|csv|pdf
  GET trips/<id>/                          one of the driver's trips: places, times, fare lines (11 Nov)

`as`, not `format`: DRF reads `format` as a renderer choice.
"""
import re
from datetime import date

from django.http import HttpResponse
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes

from base.utils import error_response, success_response

from servers.notifications.i18n_copy import language_of
from servers.ride import trip_figures

from . import earnings_history as eh
from .permissions import IsDriver


def _trip_zone_name(trip):
    """The trip's IANA zone name, or None when it cannot be resolved."""
    try:
        from base.market_time import trip_timezone

        return str(trip_timezone(trip))
    except Exception:  # noqa: BLE001 - a missing zone never fails the trip detail
        return None

MONTH_RE = re.compile(r'^(\d{4})-(\d{2})$')


def _bad(message, field):
    return error_response('INVALID_PERIOD', message, field, 'invalid', status.HTTP_400_BAD_REQUEST)


def _date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return False


@api_view(['GET'])
@permission_classes([IsDriver])
def driver_earnings_history(request):
    q = request.query_params
    period = q.get('period', 'month')
    if period not in eh.PERIODS:
        return _bad('period must be day, week, month, year, taxyear or custom', 'period')
    anchor, start, end = _date(q.get('date')), _date(q.get('start')), _date(q.get('end'))
    if False in (anchor, start, end):
        return _bad('Dates are YYYY-MM-DD.', 'date')
    try:
        body = eh.history(request.user.driver, period, anchor, start, end, language_of(request.user))
    except eh.BadPeriod as e:
        return _bad(str(e), 'start')
    return success_response(body, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsDriver])
def driver_earnings_months(request):
    return success_response(eh.months(request.user.driver), status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsDriver])
def driver_earnings_statement(request):
    match = MONTH_RE.match(request.query_params.get('month', ''))
    if not match or not 1 <= int(match.group(2)) <= 12:
        return _bad('month is YYYY-MM.', 'month')
    kind = request.query_params.get('as', 'json')
    # CSV and PDF stay English (documents; the PDF fonts carry no Telugu or Hindi).
    lang = language_of(request.user) if kind not in ('csv', 'pdf') else 'en'
    st = eh.statement(request.user.driver, int(match.group(1)), int(match.group(2)), lang)
    name = f"saaradhigo-statement-{st['month']}"
    if kind == 'csv':
        resp = HttpResponse(eh.statement_csv(st), content_type='text/csv; charset=utf-8')
        resp['Content-Disposition'] = f'attachment; filename="{name}.csv"'
        return resp
    if kind == 'pdf':
        resp = HttpResponse(eh.statement_pdf(st), content_type='application/pdf')
        resp['Content-Disposition'] = f'attachment; filename="{name}.pdf"'
        return resp
    return success_response(st, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsDriver])
def driver_trip_detail(request, trip_id):
    """One of the driver's own trips (11 Nov): places and times, distance and duration, the class,
    the fare lines from the ledger (fare, platform fee, any refund of it, tips, earned), how it was
    paid, and the rider's first name and rating. Another driver's trip is not found."""
    from base.market_time import driver_timezone
    from base.money import from_minor
    from servers.payments.models import TripSettlement
    from servers.pricing.fee_plans import REFUND_PURPOSE
    from servers.ride.models import Trip
    from servers.rider.models import WalletTransaction
    from .earnings import SETTLEMENT_PURPOSES, _row_for
    from .paid_out import paid_out_at
    from .services import driver_currency

    driver = request.user.driver
    trip = (Trip.objects.select_related('user_id', 'requested_vehicle_type', 'status_id', 'zone')
            .filter(pk=trip_id, driver_id=driver).first())
    if trip is None:
        return error_response('NOT_FOUND', 'Trip not found.', 'trip_id', 'not found', status.HTTP_404_NOT_FOUND)
    tz = driver_timezone(driver)
    ref = f'TRIP_{trip.id}'
    entry = (WalletTransaction.objects.filter(user_id=driver.user_id, reference_id=ref, status='completed',
                                              purpose__in=SETTLEMENT_PURPOSES).order_by('id').first())
    settlement = TripSettlement.objects.filter(trip_id=trip.id).order_by('-version').first()
    row = _row_for(entry, trip, trip.id, settlement) if entry is not None else None
    cur = driver_currency(driver)
    refund = sum(WalletTransaction.objects.filter(user_id=driver.user_id, reference_id=ref, status='completed',
                                                  purpose=REFUND_PURPOSE).values_list('amount_minor', flat=True))
    refund = from_minor(refund, cur)
    rider = trip.user_id
    first = (rider.full_name or '').split()[0] if rider is not None and rider.full_name else ''
    rating = getattr(getattr(rider, 'rider', None), 'rating', None)
    at = lambda t: t.astimezone(tz).isoformat() if t else None  # noqa: E731
    s = lambda v: None if v is None else str(v)  # noqa: E731
    earned = (row.net + refund) if row is not None and row.net is not None else None
    return success_response({
        'id': trip.id, 'status': getattr(trip.status_id, 'status_code', ''), 'currency': cur,
        # 1 Dec (apps catch-up): the trip's reference ("HYD-261201-JA3W") and its zone, so the app
        # names the trip as the website does and reads its times in the city, not the phone's zone.
        'public_ref': trip.public_ref, 'timezone': _trip_zone_name(trip),
        'pickup_address': trip.pickup_address or '', 'destination_address': trip.destination_address or '',
        'pickup_label': trip.pickup_label, 'destination_label': trip.destination_label,  # 13 Nov
        'requested_at': at(trip.requested_at), 'started_at': at(trip.started_at), 'completed_at': at(trip.completed_at),
        # 1 Dec review: the one distance and time every screen shows (servers/ride/trip_figures.py).
        **trip_figures.as_strings(trip),
        'ride_class': getattr(trip.requested_vehicle_type, 'type', '') or '',
        'payment_method': row.method if row is not None else (trip.payment_method or ''),
        # The fee net of its refund, as the Trips row shows it; the refund itself is tagged.
        'fare': s(row.gross) if row else None,
        'platform_fee': s(row.commission - refund) if row and row.commission is not None else None,
        'platform_fee_refunded': s(refund) if refund else None, 'tips': s(_trip_tip(trip)) if _tips_shown(driver, trip) else None,
        'tips_enabled': _tips_shown(driver, trip),
        'earned': s(earned + _trip_tip(trip)) if earned is not None else None,
        'cash_in_hand': s(row.cash_in_hand()) if row is not None and row.driver_holds_cash else None,
        # Step 3 (29 Nov): tolls and gate fees paid back in full, and fees SaaradhiGo pays; not earnings.
        'tolls_fees_paid_back': s(row.extras_paid_back) if row is not None else None,
        'tolls_fees_remitted': s(row.extras_remitted) if row is not None else None,
        'rider': {'first_name': first, 'rating': s(rating)},
        # 15 Nov (trip 219): the rider's card payment failed, so nothing is settled for it yet.
        'payment': 'not_collected' if row is None and trip.payment_status == 'failed' else 'settled',
        # 15 Nov (US round 4): when the money was settled, and the payout that carried it to the bank.
        'settled_at': at(entry.created_at) if entry is not None else None,
        'paid_out_at': at(paid_out_at(driver, entry)),
    }, status.HTTP_200_OK)


def _tips_shown(driver, trip):
    """1 Dec review: a Tips line only where the market has tips, or this trip was tipped."""
    return bool(eh._tips_enabled(driver) or _trip_tip(trip))


def _trip_tip(trip):
    """14 Nov (USA): the rider's tip on this trip, all of it the driver's."""
    from decimal import Decimal

    from base.money import from_minor
    from servers.payments.models import Tip

    tip = Tip.objects.filter(trip=trip, status='succeeded').first()
    return from_minor(tip.amount_minor, tip.currency) if tip else Decimal('0.00')
