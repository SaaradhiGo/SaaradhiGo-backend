from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from base.utils import success_response, error_response
from base.permissions import IsAdmin
from servers.admin_access.bridge import ScopedPermission
from servers.admin_access.scoping import (
    ScopeNotHeld, scoped, scoped_or_none, scoped_to_request,
)
from servers.ride.models import Trip, Receipt, ChatMessage, PromoRedemption, FarePricing, Rating
from servers.ride.admin_trips import detail_extras
from base.money import format_totals, sum_by_currency
from servers.command_centre.services import open_alert_count

@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('trip.read')])
def admin_list_trips(request):
    """Admin trip list: scoped, filtered, sorted and paged server-side.

    Filters (all optional, combinable): status (csv), id, driver_id,
    rider_id (alias user_id), payment_method (csv), vehicle_type (csv),
    date_from / date_to (YYYY-MM-DD, each trip's own city day), has_sos,
    has_ticket, flagged, stale; `?scope=` narrows to a held city or country;
    `?ordering=` one of requested_at, completed_at, fare, status, id (prefix
    `-` for descending). Pages: `?page=`, `?page_size=` (max 100).

    The body lives in `admin_trips.list_response`; this view keeps the gate
    and the URL the console already calls.
    """
    from .admin_trips import annotate_markers, list_response

    try:
        trips = scoped_to_request(request, annotate_markers(Trip.objects.select_related(
            'status_id', 'driver_id', 'driver_id__user_id', 'vehicle_id',
            'vehicle_id__vehicle_type_id', 'user_id', 'requested_vehicle_type',
            'zone', 'zone__geo_node',
        )))
        return list_response(request, trips)
    except ScopeNotHeld as exc:
        # A refused scope is an authorization answer, not a server fault.
        return error_response(
            code='SCOPE_NOT_HELD',
            message=str(exc),
            field='scope',
            issue='Requested scope is outside your assignments',
            status=status.HTTP_403_FORBIDDEN,
        )


def _fleet_payload(trip):
    """The shift and fleet owner a fleet car's trip ran under (None for a driver-owned car)."""
    snap = trip.vehicle_snapshot or {}
    if not trip.shift_id and snap.get('owner_kind') != 'fleet':
        return None
    shift = trip.shift
    owner = shift.vehicle.fleet_owner if shift else None
    return {'shift_id': trip.shift_id, 'shift_status': shift.status if shift else None,
            'planned_start': shift.planned_start.isoformat() if shift else None,
            'planned_end': shift.planned_end.isoformat() if shift else None,
            'fleet_owner_id': owner.id if owner else snap.get('fleet_owner_id'),
            'fleet_owner_name': str(owner) if owner else None, 'plate': snap.get('plate')}

@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('trip.read')])
def admin_trip_detail(request, trip_id):
    """Single endpoint returning everything ops needs to investigate
    one trip.

    Aggregates across nine tables in a single response so the ops
    console doesn't have to make a fan-out of N requests for every
    detail screen. Heavy fields (full chat history) are paged via
    `?chat_offset=` and `?chat_limit=` query params; by default the
    last 50 messages come inline.

    Permission: IsAdmin only. Riders/drivers use the existing
    /api/v1/ride/trip/<id>/ endpoint for their own trip view.
    """
    chat_limit = max(1, min(int(request.query_params.get('chat_limit', 50)), 200))
    chat_offset = max(0, int(request.query_params.get('chat_offset', 0)))

    try:
        # A trip is the gateway to its rider's and driver's details, so it
        # is fetched through scope: out of scope reports NOT_FOUND, the
        # same answer as a trip that does not exist.
        trip = scoped_or_none(request.user, Trip.objects.select_related(
            'status_id', 'driver_id', 'driver_id__user_id',
            'vehicle_id', 'vehicle_id__vehicle_type_id', 'user_id',
            'requested_vehicle_type', 'zone', 'zone__geo_node', 'shift__vehicle__fleet_owner',
        ), id=trip_id)
        if trip is None:
            raise Trip.DoesNotExist
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND', message='Trip not found.',
            field='trip_id', issue=f'No trip {trip_id}',
            status=status.HTTP_404_NOT_FOUND,
        )

    # ---- rider ----
    rider_user = trip.user_id
    rider_payload = None
    if rider_user:
        from servers.rider.models import Rider
        rider_profile = Rider.objects.filter(user_id=rider_user).first()
        rider_payload = {
            'user_id': rider_user.id,
            'rider_ref': getattr(rider_profile, 'public_ref', None) if rider_profile else None,
            'phone_number': getattr(rider_user, 'phone_number', None),
            'full_name': getattr(rider_user, 'full_name', None),
            'email': getattr(rider_user, 'email', None),
            'rating': str(rider_profile.rating) if rider_profile and rider_profile.rating_count else None,
            'rating_count': rider_profile.rating_count if rider_profile else 0,
            'flagged_for_review': bool(rider_profile.flagged_for_review) if rider_profile else False,
            'review_flagged_at': rider_profile.review_flagged_at.isoformat() if rider_profile and rider_profile.review_flagged_at else None,
            'review_cleared_at': rider_profile.review_cleared_at.isoformat() if rider_profile and rider_profile.review_cleared_at else None,
        }

    # ---- driver ----
    driver_payload = None
    if trip.driver_id:
        d = trip.driver_id
        driver_payload = {
            'driver_id': d.id,
            'driver_ref': d.public_ref,
            'user_id': d.user_id.id if d.user_id else None,
            'phone_number': d.user_id.phone_number if d.user_id else None,
            'full_name': d.user_id.full_name if d.user_id else None,
            'status': d.status,
            'approved': d.approved,
            'ratings': str(d.ratings),
            'total_trips': d.total_trips,
            'license_expiry': d.license_expiry.isoformat() if d.license_expiry else None,
            'fatigue_lockout_until': d.fatigue_lockout_until.isoformat() if d.fatigue_lockout_until else None,
        }

    # ---- vehicle ----
    vehicle_payload = None
    if trip.vehicle_id:
        v = trip.vehicle_id
        vehicle_payload = {
            'id': v.id,
            'type': v.vehicle_type_id.type if v.vehicle_type_id else None,
            'brand': v.brand,
            'model': v.model,
            'color': v.color,
            'year': v.year,
            'vehicle_number': v.vehicle_number,
            'insurance_expiry': v.insurance_expiry.isoformat() if v.insurance_expiry else None,
            'permit_expiry': v.permit_expiry.isoformat() if v.permit_expiry else None,
            'fitness_expiry': v.fitness_expiry.isoformat() if v.fitness_expiry else None,
            'puc_expiry': v.puc_expiry.isoformat() if v.puc_expiry else None,
        }

    # ---- timeline ----
    timeline = {
        'requested_at': trip.requested_at.isoformat() if trip.requested_at else None,
        'accepted_at': trip.accepted_at.isoformat() if trip.accepted_at else None,
        'reached_at': trip.reached_at.isoformat() if trip.reached_at else None,
        'started_at': trip.started_at.isoformat() if trip.started_at else None,
        'completed_at': trip.completed_at.isoformat() if trip.completed_at else None,
        'cancelled_at': trip.cancelled_at.isoformat() if trip.cancelled_at else None,
    }

    # ---- fare breakdown ----
    fp = FarePricing.objects.filter(trip_id=trip).order_by('-id').first()
    fare_breakdown = None
    if fp:
        fare_breakdown = {
            'base_fare': str(fp.base_fare),
            'distance_fare': str(fp.distance_fare),
            'time_fare': str(fp.time_fare),
            'surge_multiplier': str(fp.surge_multiplier),
            'total_fare': str(fp.total_fare),
        }
    fare_payload = {
        'estimated_fare': str(trip.estimated_fare) if trip.estimated_fare is not None else None,
        'final_fare': str(trip.final_fare) if trip.final_fare is not None else None,
        'estimated_distance_km': str(trip.estimated_distance_km) if trip.estimated_distance_km is not None else None,
        'actual_distance_km': str(trip.actual_distance_km) if trip.actual_distance_km is not None else None,
        # 1 Dec review: what every screen shows; `distance_estimated` true when the recorded GPS
        # was not plausible and the planned route is shown instead (servers/ride/trip_figures.py).
        **_trip_figures_strings(trip),
        'surge_multiplier': str(trip.surge_multiplier) if trip.surge_multiplier is not None else None,
        'payment_method': trip.payment_method,
        'payment_status': trip.payment_status,
        'breakdown': fare_breakdown,
    }

    # ---- payments ----
    payments_payload = []
    try:
        from servers.payments.models import Payment
        for p in Payment.objects.filter(trip_id=trip).order_by('-created_at'):
            payments_payload.append({
                'id': p.id,
                'amount': str(p.amount),
                'method': p.method,
                'status': p.status,
                'payment_gateway': getattr(p, 'payment_gateway', None),
                'gateway_order_id': getattr(p, 'gateway_order_id', None) or getattr(p, 'cashfree_order_id', None),
                'gateway_payment_id': getattr(p, 'gateway_payment_id', None) or getattr(p, 'cashfree_payment_id', None),
                'created_at': p.created_at.isoformat() if hasattr(p, 'created_at') and p.created_at else None,
            })
    except Exception:
        # Payment model shape may vary slightly across deploys; never let
        # this break the detail call.
        pass

    # ---- ratings (both sides) ----
    ratings_payload = []
    for r in Rating.objects.filter(trip_id=trip).select_related('rater_id'):
        rater = r.rater_id
        # Derive direction: if rater is the trip's rider, this is
        # rider->driver. Vice versa.
        direction = 'unknown'
        if rater and trip.user_id and rater.id == trip.user_id_id:
            direction = 'rider_to_driver'
        elif rater and trip.driver_id and trip.driver_id.user_id_id and rater.id == trip.driver_id.user_id_id:
            direction = 'driver_to_rider'
        ratings_payload.append({
            'id': r.id,
            'direction': direction,
            'score': r.score,
            'comments': r.comments,
            'created_at': r.created_at.isoformat() if r.created_at else None,
        })

    # ---- receipts ----
    receipts_payload = []
    for rcpt in Receipt.objects.filter(trip_id=trip).order_by('-version'):
        receipts_payload.append({
            'id': rcpt.id,
            'receipt_number': rcpt.receipt_number,
            'version': rcpt.version,
            'total_fare': str(rcpt.total_fare),
            'gst_amount': str(rcpt.gst_amount),
            'sent_to_email': rcpt.sent_to_email,
            'last_sent_at': rcpt.last_sent_at.isoformat() if rcpt.last_sent_at else None,
            'send_failure_reason': rcpt.send_failure_reason or None,
            # 24 Dec (owner): never a storage (S3) link; the console fetches the file from the API.
            'pdf_available': bool(rcpt.pdf_file),
            'pdf_path': f'/ride/trip/{trip.id}/receipt/file/' if rcpt.pdf_file else None,
        })

    # ---- chat ----
    chat_qs = ChatMessage.objects.filter(trip=trip).order_by('created_at')
    chat_count = chat_qs.count()
    chat_messages = []
    for m in chat_qs[chat_offset:chat_offset + chat_limit]:
        chat_messages.append({
            'id': m.id,
            'sender_role': m.sender_role,
            'body': m.body,
            'is_system': m.is_system,
            'created_at': m.created_at.isoformat() if m.created_at else None,
            'read_at': m.read_at.isoformat() if m.read_at else None,
        })

    # ---- masked calls (25 Nov, owner): who called whom, when and for how long; never a number ----
    calls_payload = [
        {'id': c.id, 'from_role': c.from_role, 'to_role': c.to_role, 'started_at': c.started_at.isoformat(),
         'ended_at': c.ended_at.isoformat() if c.ended_at else None, 'duration_seconds': c.duration_seconds}
        for c in trip.calls.all().order_by('started_at')[:50]
    ]

    # ---- driver cancellations on THIS trip ----
    cancellations_payload = []
    try:
        from servers.driver.models import DriverCancellation
        for c in DriverCancellation.objects.filter(trip=trip).order_by('-created_at'):
            cancellations_payload.append({
                'id': c.id,
                'reason': c.reason,
                'note': c.note,
                'created_at': c.created_at.isoformat() if c.created_at else None,
            })
    except Exception:
        pass

    # ---- SOS events ----
    sos_payload = []
    try:
        from servers.sos.models import SOSEvent
        for e in SOSEvent.objects.filter(trip=trip).order_by('-created_at'):
            sos_payload.append({
                'id': e.id,
                'status': getattr(e, 'status', None),
                'created_at': e.created_at.isoformat() if e.created_at else None,
                'acknowledged_at': getattr(e, 'acknowledged_at', None).isoformat() if getattr(e, 'acknowledged_at', None) else None,
                'resolved_at': getattr(e, 'resolved_at', None).isoformat() if getattr(e, 'resolved_at', None) else None,
            })
    except Exception:
        pass

    # ---- promo redemption ----
    promo_payload = None
    pr = PromoRedemption.objects.filter(trip=trip).select_related('promo').first()
    if pr:
        promo_payload = {
            'code': pr.promo.code,
            'discount_type': pr.promo.discount_type,
            'discount_amount': str(pr.discount_amount),
            'created_at': pr.created_at.isoformat() if pr.created_at else None,
        }

    # ---- pricing zone (where the pickup landed) ----
    zone_payload = None
    try:
        from servers.pricing.services import find_zone_for_point
        z = find_zone_for_point(trip.pickup_lat, trip.pickup_long)
        if z:
            zone_payload = {
                'code': z.code,
                'name': z.name,
                'city': z.city,
                'state_code': z.state_code,
            }
    except Exception:
        pass

    return success_response(
        {
            'id': trip.id,
            'ref': trip.public_ref or f'T-{trip.id}',  # 24 Nov: the reference people see
            'status': trip.status_id.status_code if trip.status_id else None,
            'pickup': {
                'address': trip.pickup_address,
                'lat': str(trip.pickup_lat) if trip.pickup_lat is not None else None,
                'lng': str(trip.pickup_long) if trip.pickup_long is not None else None,
            },
            'destination': {
                'address': trip.destination_address,
                'lat': str(trip.destination_lat) if trip.destination_lat is not None else None,
                'lng': str(trip.destination_long) if trip.destination_long is not None else None,
            },
            'timeline': timeline,
            'rider': rider_payload,
            'driver': driver_payload,
            'vehicle': vehicle_payload,
            'fleet': _fleet_payload(trip),
            'fare': fare_payload,
            'payments': payments_payload,
            'ratings': ratings_payload,
            'receipts': receipts_payload,
            'chat': {
                'total': chat_count,
                'offset': chat_offset,
                'limit': chat_limit,
                'messages': chat_messages,
            },
            'calls': calls_payload,
            'driver_cancellations': cancellations_payload,
            'sos_events': sos_payload,
            'promo': promo_payload,
            'zone': zone_payload,
            # No 'otp': the pickup code is the rider's alone, never shown to any admin role
            # (owner ruling, AUDIT 27.74). Support re-sends it with resend-pickup-code.
            # Trips module (console module 2): timeline, fare in minor units,
            # payment summary, tickets, flags, notes, money actions, audit.
            **detail_extras(request, trip),
        },
        status.HTTP_200_OK,
    )


def build_admin_dashboard_kpis(day_date=None):
    """Compute the daily ops dashboard KPI payload.

    Pure helper (no request / no HTTP) so both the DRF API view
    (`admin_dashboard`) and the server-rendered admin web console
    (`admin_dashboard.views.dashboard`) can share the exact same numbers.

    Args:
        day_date: a ``date`` object for the reporting day. Defaults to
            "today in the project's current timezone" -- the deployment's day,
            deliberately, since these are platform-wide ops tiles. See the
            note on `admin_dashboard` about which "today" this is and why the
            money tiles are per currency.

    Returns:
        dict with the same shape the API endpoint returns, with all
        Decimal values coerced to ``str`` so it is JSON/template safe.
    """
    from datetime import datetime, time, timedelta
    from decimal import Decimal
    from django.utils import timezone
    from django.db.models import Count, Sum
    from servers.driver.models import Driver, DriverCancellation, WithdrawalRequest
    from servers.ride.models import Trip, Receipt
    from base.money import charged_fare

    tz = timezone.get_current_timezone()
    if day_date is None:
        day_date = timezone.localtime(timezone.now()).date()

    day_start = timezone.make_aware(datetime.combine(day_date, time.min), tz)
    day_end = day_start + timedelta(days=1)
    last_24h = timezone.now() - timedelta(hours=24)

    trip_qs_today = Trip.objects.filter(requested_at__gte=day_start, requested_at__lt=day_end)
    by_status = dict(
        trip_qs_today.values('status_id__status_code')
        .annotate(c=Count('id'))
        .values_list('status_id__status_code', 'c')
    )
    completed_today = Trip.objects.filter(
        completed_at__gte=day_start, completed_at__lt=day_end,
    )
    # GMV, per currency.
    #
    # A single Sum() here was correct while the platform served one market and
    # becomes a meaningless number the moment it serves two -- it would add
    # dollars to rupees and present the result as money. `gmv` keeps the old
    # shape for a single-market deployment so nothing downstream breaks, and
    # `gmv_by_currency` is the honest answer that an operator reading a
    # multi-market dashboard needs.
    # `charged_fare()`, not 'final_fare': that column is only written when a
    # promo is applied, so summing it reported GMV of zero for every ordinary
    # trip. Trip #81 settled 135.68 INR in cash and this tile said 0.00.
    gmv_by_currency = sum_by_currency(completed_today, charged_fare())
    gmv = (next(iter(gmv_by_currency.values()), Decimal('0.00'))
           if len(gmv_by_currency) <= 1 else None)

    online_now = Driver.objects.filter(status='online').count()
    online_24h = Driver.objects.filter(sessions__started_at__gte=last_24h).distinct().count()
    riders_active_24h = (
        Trip.objects.filter(requested_at__gte=last_24h)
        .values('user_id').distinct().count()
    )
    driver_cancels_24h = DriverCancellation.objects.filter(created_at__gte=last_24h).count()

    withdrawals_pending = WithdrawalRequest.objects.filter(
        status__in=('pending', 'approved', 'processing'),
    ).count()
    _withdrawals_today = WithdrawalRequest.objects.filter(
        status='completed', processed_at__gte=day_start, processed_at__lt=day_end,
    )
    withdrawals_completed_today_by_currency = sum_by_currency(
        _withdrawals_today, 'amount_minor')
    withdrawals_completed_today_amount = (
        next(iter(withdrawals_completed_today_by_currency.values()),
             Decimal('0.00'))
        if len(withdrawals_completed_today_by_currency) <= 1 else None
    )

    receipts_today = Receipt.objects.filter(issued_at__gte=day_start, issued_at__lt=day_end)
    receipts_issued = receipts_today.count()
    receipts_failed = receipts_today.exclude(send_failure_reason='').count()

    return {
        'date': day_date.isoformat(),
        'trips': {
            'requested': by_status.get('requested', 0),
            'accepted': by_status.get('accepted', 0),
            'completed': by_status.get('completed', 0),
            'cancelled': by_status.get('cancelled', 0),
            'total': sum(by_status.values()),
        },
        # str(None) would print the literal 'None' on a multi-market dashboard.
        'gmv': (str(gmv) if gmv is not None else None),
        # The honest shape. Always present, and the only one an operator should
        # read once a second market exists.
        'gmv_by_currency': {k: str(v) for k, v in gmv_by_currency.items()},
        'gmv_display': format_totals(gmv_by_currency),
        'drivers': {
            'online_now': online_now,
            'online_24h': online_24h,
        },
        'riders': {
            'active_24h': riders_active_24h,
        },
        'cancellations': {
            'driver_24h': driver_cancels_24h,
        },
        'withdrawals': {
            'pending': withdrawals_pending,
            # `completed_today_amount` is None when the day spans markets,
            # so a console rendering it bare printed "None" there and a
            # symbol-less number everywhere else. `_display` is the same
            # treatment GMV already gets, and is what a screen should show.
            'completed_today_amount': (
                str(withdrawals_completed_today_amount)
                if withdrawals_completed_today_amount is not None else None),
            'completed_today_by_currency': {
                k: str(v) for k, v in withdrawals_completed_today_by_currency.items()},
            'completed_today_display': format_totals(
                withdrawals_completed_today_by_currency),
        },
        'receipts': {
            'issued_today': receipts_issued,
            'send_failures_today': receipts_failed,
        },
        # Command Centre: alerts nobody has acknowledged yet (an SOS with
        # no anchor, for now). Counted here so the shift's shared picture
        # shows "something is waiting on a person" without a second poll.
        'alerts': {
            'open': open_alert_count(),
        },
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated, ScopedPermission('trip.read')])
def admin_dashboard(request):
    """Daily ops dashboard KPIs.

    Returns a single payload the admin web console can render as
    headline tiles. A `?date=` query param (YYYY-MM-DD) lets ops backfill
    yesterday's numbers.

    WHICH "TODAY"
    -------------
    The DEPLOYMENT's day, not any one market's -- this is a platform-wide ops
    view and the team reading it sits in one place, so one cut-off is what
    makes the tiles comparable day to day. That is a reporting convention and
    it is stated here rather than implied: with two markets live, a day
    boundary at Indian midnight splits a US afternoon.

    The money tiles are NOT a single number for this reason. `gmv_by_currency`
    and `withdrawals.completed_today_by_currency` give one amount per market;
    the flat `gmv` is `None` when the day spans currencies rather than adding
    them. For per-market revenue over a date range, the executive revenue
    report scopes to one market at a time.

    Tile set:
      trips.requested / accepted / completed / cancelled
      gmv / gmv_by_currency (completed trips' final_fare)
      drivers.online_now / online_24h
      riders.active_24h
      cancellations.driver_24h (counter for the rolling penalty rule)
      withdrawals.pending / completed_today_by_currency
      receipts.issued_today / send_failures_today

    WHO SEES WHAT
    -------------
    Gated on `trip.read`, which every operational role holds, because this
    is the shift's shared picture -- a Support Agent who cannot see how
    many trips are running is working blind. It is NOT gated on
    `report.read`: that would refuse Support, KYC and Safety, which is what
    the strict-mode rehearsal caught.

    The MONEY tiles are a different question. GMV and payout totals are
    withheld unless the caller holds `finance.read`, so the shared picture
    does not quietly hand every operator the day's revenue. The keys are
    removed from the payload rather than zeroed: a zero is a number
    somebody will act on.
    """
    from datetime import datetime
    from django.utils import timezone

    date_str = request.query_params.get('date')
    if date_str:
        try:
            day_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return error_response(
                code='INVALID_DATE', message='date must be YYYY-MM-DD',
                field='date', issue=f'Got {date_str!r}',
                status=status.HTTP_400_BAD_REQUEST,
            )
    else:
        day_date = timezone.localtime(timezone.now()).date()

    payload = build_admin_dashboard_kpis(day_date)

    # Money is finance's, even on a shared dashboard.
    from servers.admin_access.bridge import granted

    may_see_money, _how = granted(request.user, 'finance.read')
    if not may_see_money:
        for key in ('gmv', 'gmv_by_currency', 'gmv_display',
                    'withdrawals', 'receipts'):
            payload.pop(key, None)

    return success_response(
        payload,
        status.HTTP_200_OK,
    )


def _trip_figures_strings(trip):
    from servers.ride.trip_figures import as_strings

    return as_strings(trip)
