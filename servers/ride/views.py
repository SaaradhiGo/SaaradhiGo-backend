from base import refs
import logging
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from base.utils import success_response, error_response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
)

from base.throttles import (
    GuestFareGlobalThrottle,
    GuestFareThrottle,
    GuestMapsGlobalThrottle,
    GuestMapsThrottle,
    GuestRouteGlobalThrottle,
    GuestRouteThrottle,
)
from servers.ride.models import Trip, FarePricing
from servers.ride.serializers import TripListSerializer, TripDetailSerializer
from servers.ride.utils import estimate_amount, validate_distance
from servers.driver.permissions import IsDriver
from servers.redis_client import nearby_drivers, publish_ride_request
from django.db import transaction

logger = logging.getLogger(__name__)


def _fare_lines(fare, pickup_lat=None, pickup_lng=None, user=None):
    from servers.ride import invoice_lines
    try:
        zone = None
        if pickup_lat is not None and pickup_lng is not None:
            from servers.pricing.services import find_zone_for_point
            zone = find_zone_for_point(float(pickup_lat), float(pickup_lng))
        from base import legal_entity
        shown = zone is None or legal_entity.tax_shown(zone)
        if not shown:
            # Not GST-registered (13 Nov): the same total, explained without a GST line.
            fare = {**fare, 'tax_amount': '0', 'tax_percent': '0'}
        from servers.notifications.i18n_copy import language_of
        lines = invoice_lines.from_quote(fare)
        lines['tax_shown'] = shown
        return invoice_lines.in_language(lines, language_of(user))
    except Exception:  # noqa: BLE001 - the quote must still answer
        logger.exception('fare lines failed')
        return None


def rider_extras(fare):
    """The trip extras the rider pays, as the apps read them (money as strings)."""
    from base.money import from_minor

    currency = fare.get('currency') or 'INR'
    return [{'kind': x['kind'], 'label': x['label'], 'amount': str(from_minor(x['amount_minor'], currency)),
             'estimated': x['estimated'], 'sample': x['sample'], 'km': x.get('km')}
            for x in fare.get('trip_extras') or [] if x.get('who_pays') == 'rider']


def _money_str(value):
    """Money as a string, or None when there is genuinely no value.

    Money crosses JSON as a string so a client's float parser cannot round
    0.01 off a fare. `None` is preserved rather than becoming "None": a field
    that is absent for a market is different from one that is zero, and
    str(None) would be rendered to a rider as a price.
    """
    return None if value is None else str(value)



def _cancellation_due(user):
    from .cancellation_penalty import due_for_rider

    try:
        return due_for_rider(user)
    except Exception:  # noqa: BLE001 - a quote never fails over the due line
        logger.exception('cancellation_due lookup failed')
        return None


def _rider_reason(fare):
    """"Higher demand near {area}" when the quote's demand multiplier is above 1, else None.

    Rider-facing copy for the choose-a-ride screen. Never the word "surge"
    (owner's ruling). The area is the pricing zone's name; with no zone it is
    "Higher demand right now". Reads the multiplier, never changes it.
    """
    try:
        multiplier = Decimal(str(fare.get('surge_multiplier') or '1'))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if multiplier <= 1:
        return None
    code = fare.get('zone_code') or ''
    name = ''
    if code:
        from servers.pricing.models import ServiceZone
        name = (ServiceZone.objects.filter(code=code).values_list('name', flat=True).first() or '').strip()
    return f'Higher demand near {name}' if name else 'Higher demand right now'

def trip_not_found(trip_id):
    """The one answer for a trip the caller may not see, the same as for a trip that does not
    exist (13 Nov): a stranger learns nothing, not even that the trip is there."""
    return error_response(
        code='NOT_FOUND', message='Trip not found.', field='trip_id',
        issue=f'No trip {trip_id}', status=status.HTTP_404_NOT_FOUND,
    )


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([GuestFareThrottle, GuestFareGlobalThrottle])
def estimate_fare(request):
    """
    Estimate fare for a trip before rider confirms.

    OPEN TO A VISITOR WHO HAS NOT SIGNED IN, DELIBERATELY. Asking someone to
    create an account before telling them what a ride costs is asking them
    to commit before they know the price, and it is the one number they came
    for. Sign-in moves to the point of CONFIRMING a trip, which is where it
    belongs: that is when a ride is actually being created against a person.

    What that does NOT mean is an open distance API. Each distinct trip
    costs one Google Distance Matrix call -- cached, so quoting four vehicle
    classes for one trip costs one call -- and anonymous callers are bounded
    by a per-IP cap and an un-evadable global ceiling. A signed-in rider
    skips both.

    Nothing here reads the caller's identity except `rider_id`, which is
    optional: it records a demand ping for surge and is simply absent for a
    guest.
    
    Expected request data:
    {
        "pickup_lat": float,
        "pickup_long": float,
        "destination_lat": float,
        "destination_long": float,
        "distance_km": float,
        "duration_min": float,
        "vehicle_type": str (e.g. "sedan", "suv")
    }
    """
    pickup_lat = request.data.get('pickup_lat')
    pickup_long = request.data.get('pickup_long')
    destination_lat = request.data.get('destination_lat')
    destination_long = request.data.get('destination_long')
    distance_km = request.data.get('distance_km')
    duration_min = request.data.get('duration_min')
    vehicle_type = request.data.get('vehicle_type')

    # Validate required fields
    required = {
        'pickup_lat': pickup_lat, 'pickup_long': pickup_long,
        'destination_lat': destination_lat, 'destination_long': destination_long,
        'distance_km': distance_km, 'duration_min': duration_min,
        # Round 17: without a class the fare engine raised, a 500 instead of this 400.
        'vehicle_type': vehicle_type or None,
    }
    missing = [k for k, v in required.items() if v is None]
    if missing:
        return error_response(
            code='MISSING_FIELDS',
            message=f'Missing required fields: {", ".join(missing)}',
            field='request_body',
            issue='All coordinate, distance, duration and vehicle_type fields are required',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Validate numeric types
    try:
        pickup_lat = float(pickup_lat)
        pickup_long = float(pickup_long)
        destination_lat = float(destination_lat)
        destination_long = float(destination_long)
        distance_km = float(distance_km)
        duration_min = float(duration_min)
    except (ValueError, TypeError):
        return error_response(
            code='INVALID_TYPE',
            message='All numeric fields must be valid numbers',
            field='coordinates',
            issue='pickup_lat, pickup_long, destination_lat, destination_long, distance_km, duration_min must be floats',
            status=status.HTTP_400_BAD_REQUEST
        )

    if distance_km <= 0 or duration_min <= 0:
        return error_response(
            code='INVALID_VALUE',
            message='Distance and duration must be positive values',
            field='distance_km / duration_min',
            issue='Values must be greater than 0',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Module 15: a rider build below the minimum supported version is told to update (426), but
    # ONLY when it sends X-App-Version. An absent header is allowed.
    from servers.platform_ops import versions as app_versions
    update = app_versions.check_request(request, 'rider')
    if update is not None:
        return app_versions.update_required_response(update)

    # Service-area enforcement: both pickup and drop must sit inside an active
    # ServiceZone polygon. Without this check, a tampered client can have us
    # produce fares for any city. The zone table is the authority -- the
    # message no longer says "Hyderabad", because which cities are served is
    # now a row, not a constant.
    from base.service_area import validate_service_area_detail
    area_ok, area_code, area_msg = validate_service_area_detail(
        pickup_lat, pickup_long, destination_lat, destination_long,
    )
    # A city not launched yet still shows its fares (13 Nov): riders sign up and see what a trip
    # costs; only Book is refused, with "We're launching in <city> soon".
    launching = None
    if not area_ok and area_code == 'CITY_NOT_LIVE':
        launching = {'code': area_code, 'message': area_msg}
        area_ok = True
    if not area_ok:
        return error_response(
            code=area_code,
            message=area_msg,
            field='pickup / destination',
            issue='Coordinates fall outside every active SaaradhiGo service zone',
            status=status.HTTP_400_BAD_REQUEST,
        )

    # 22 Nov (owner): a class whose driver fee is not approved is not offered to riders.
    if vehicle_type:
        from servers.pricing.fee_plans import class_offered
        from servers.pricing.services import find_zone_for_point

        quote_zone = find_zone_for_point(pickup_lat, pickup_long)
        if quote_zone is not None and not class_offered(quote_zone, vehicle_type):
            return error_response(
                code='CLASS_NOT_OFFERED',
                message='This ride type is not available here yet.',
                field='vehicle_type',
                issue='No driver fee is approved for this class in this city',
                status=status.HTTP_400_BAD_REQUEST,
            )
        # 25 Nov (owner ruling): a class with its own service area is offered only inside it.
        from servers.pricing.zone_areas import class_offered_at

        if quote_zone is not None and not class_offered_at(quote_zone, vehicle_type, pickup_lat, pickup_long):
            return error_response(
                code='CLASS_NOT_OFFERED_HERE',
                message='This ride type is not available at this pickup. Choose another ride type.',
                field='vehicle_type', issue='Outside the class service area',
                status=status.HTTP_400_BAD_REQUEST,
            )

    # Server-side distance + duration (authoritative for fare).
    is_valid, validated_km, validated_min, msg = validate_distance(
        distance_km, duration_min, pickup_lat, pickup_long, destination_lat, destination_long
    )
    if not is_valid:
        return error_response(
            code='DISTANCE_INVALID',
            message=msg,
            field='distance_km / duration_min',
            issue=f'Server could not validate distance: {msg}',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Fare is computed from the SERVER-computed validated_km/min, not the
    # client-supplied numbers. Trusting the client distance was the audit's
    # primary fare-tampering vector.
    from servers.pricing.services import PricingUnavailable
    try:
        fare = estimate_amount(
            validated_km,
            validated_min,
            vehicle_type=vehicle_type,
            pickup_lat=pickup_lat,
            pickup_long=pickup_long,
            # None for a guest. `estimate_amount` takes it as optional and
            # only uses it to record a demand ping for surge.
            rider_id=getattr(request.user, 'id', None),
            drop_lat=destination_lat,
            drop_long=destination_long,
        )
    except PricingUnavailable:
        # Round 17: a class with no rate card in this zone (Sedan in the Treasure Valley) was a 500.
        return error_response(
            code='CLASS_NOT_OFFERED',
            message='This ride type is not available here yet.',
            field='vehicle_type',
            issue='No rate card for this class in this zone',
            status=status.HTTP_400_BAD_REQUEST,
        )

    from .pickup_eta import pickup_eta
    eta_min, drivers_nearby = pickup_eta(pickup_lat, pickup_long, fare['vehicle_type'])
    from servers.notifications.i18n_copy import language_of, localize
    lang = language_of(request.user)
    rider_reason = localize(_rider_reason(fare), lang)

    # The fare shown is a quote the rider can book at, exactly (owner ruling, 2026-11-06).
    from .quotes import issue as issue_quote
    quote_id, quote_expires_at = issue_quote(
        fare, rider_id=getattr(request.user, 'id', None),
        pickup=(pickup_lat, pickup_long), drop=(destination_lat, destination_long),
        validated_km=validated_km, validated_min=validated_min)

    # Seats for the choose-a-ride row; None when the class has none set.
    from servers.driver.models import VehicleType
    seats = (
        VehicleType.objects.filter(type=fare['vehicle_type'])
        .values_list('seats', flat=True).first()
    )

    return success_response({
        'estimated_fare': str(fare['total_fare']),
        # Minutes to the nearest free driver of this class, or None with
        # drivers_nearby False. Never a position (pickup_eta).
        'pickup_eta_min': eta_min,
        'drivers_nearby': drivers_nearby,
        'seats': seats,
        # Additive (MVAG 2025): a cancellation fee from an earlier trip that this booking will
        # carry, shown BEFORE booking; None when there is none (or for a guest).
        'cancellation_due': _cancellation_due(request.user),
        # One plain line for the rider when demand pricing is above 1x, or None.
        # Copy only: the multiplier itself is untouched (2026-11-06).
        'rider_reason': rider_reason,
        # Book with this id before it expires and the trip is booked at exactly this fare.
        'quote_id': quote_id,
        'quote_expires_at': quote_expires_at.isoformat(),
        # The market this quote was priced in. A client that cannot see this
        # does not know whether 135.22 is rupees or dollars, and `distance_unit`
        # is what stops a US rider being quoted a per-kilometre rate.
        #
        # Same lesson as `fare_adjustments` below: quote_fare returning a field
        # is not enough, because this layer and `estimate_amount` both rebuild
        # the payload key by key. Verified at the HTTP boundary, not at the
        # service call -- the live QA quote returned null for all seven of these
        # while the service layer had been producing them correctly all along.
        'currency': fare.get('currency'),
        'distance_unit': fare.get('distance_unit'),
        'fare_breakdown': {
            'base_fare': str(fare['base_fare']),
            'distance_fare': str(fare['distance_fare']),
            'time_fare': str(fare['time_fare']),
            'surge_multiplier': str(fare['surge_multiplier']),
            # Additive (MVAG 2025 disclosure): "Higher demand" / "Lower demand" or None, and
            # the band the multiplier was held inside.
            'demand_label': localize(fare.get('demand_label'), lang),
            'fare_limits': fare.get('fare_limits'),
            'min_fare_applied': fare['min_fare_applied'],
            # `tax_mode` tells the client what `tax_amount` means: `inclusive`
            # (India) is already inside `estimated_fare`, `additive` (US) was
            # added on top of the metered components. Adding them without
            # knowing which would double-count the tax.
            'tax_mode': fare.get('tax_mode'),
            'tax_label': fare.get('tax_label'),
            'tax_percent': _money_str(fare.get('tax_percent')),
            'tax_amount': _money_str(fare.get('tax_amount')),
            'per_trip_fee': _money_str(fare.get('per_trip_fee')),
        },
        # Named lines that close the gap between the metered components and the
        # amount charged -- the surge uplift, a minimum-fare uplift, and at most a
        # paisa of rounding.
        #
        # This view builds its own response dict, so forwarding the field in
        # quote_fare and again in estimate_amount was not enough: the API still
        # returned three components beside a total they did not sum to. Verified
        # against the live QA quote, where base+distance+time came to 135.21 next
        # to a charged 169.02 and `fare_adjustments` was absent entirely.
        'fare_adjustments': [
            {'code': a['code'], 'label': localize(a['label'], lang), 'amount': str(a['amount'])}
            for a in fare.get('fare_adjustments', [])
        ],
        # 12 Nov: "How this fare is worked out" -- the lines before tax, the taxable value, the
        # tax and the total, adding up to the paisa, built as the tax invoice builds them.
        'fare_lines': _fare_lines(fare, pickup_lat, pickup_long, request.user),
        # 26 Nov: the tolls, airport fees and permits the rider pays on this route (each already a
        # `trip_extra` line above, inside estimated_fare), and the waiting rule for the class.
        'trip_extras': rider_extras(fare),
        'waiting_terms': fare.get('waiting_terms'),
        'vehicle_type': fare['vehicle_type'],
        'pricing_source': fare['source'],
        'distance_km': distance_km,
        'duration_min': duration_min,
        'validated_km': validated_km,
        'validated_min': validated_min,
        # 13 Nov: set when the pickup city has not launched yet (fares shown, booking refused).
        'launching': launching,
    }, status.HTTP_200_OK)


# @api_view(['POST'])
# @permission_classes([IsAuthenticated])
# def ride_request(request):
#     """
#     Create a new ride request.
    
#     Expected request data:
#     {
#         "pickup_lat": float,
#         "pickup_long": float,
#         "destination_lat": float,
#         "destination_long": float,
#         "pickup_address": str (optional),
#         "destination_address": str (optional),
#         "distance_km": float,
#         "duration_min": float,
#         "vehicle_type": str (optional, e.g. "sedan")
#     }
#     """
#     pickup_lat = request.data.get('pickup_lat')
#     pickup_long = request.data.get('pickup_long')
#     destination_lat = request.data.get('destination_lat')
#     destination_long = request.data.get('destination_long')
#     pickup_address = request.data.get('pickup_address', '')
#     destination_address = request.data.get('destination_address', '')
#     distance_km = request.data.get('distance_km')
#     duration_min = request.data.get('duration_min')
#     vehicle_type = request.data.get('vehicle_type')

#     # Validate pickup coordinates
#     if not pickup_lat or not pickup_long:
#         return error_response(
#             code='MISSING_FIELDS',
#             message='Pickup latitude and longitude are required',
#             field='pickup_coordinates',
#             issue='pickup_lat and pickup_long must be provided',
#             status=status.HTTP_400_BAD_REQUEST
#         )

#     # Validate destination coordinates
#     if not destination_lat or not destination_long:
#         return error_response(
#             code='MISSING_FIELDS',
#             message='Destination latitude and longitude are required',
#             field='destination_coordinates',
#             issue='destination_lat and destination_long must be provided',
#             status=status.HTTP_400_BAD_REQUEST
#         )

#     # Validate coordinate types
#     try:
#         pickup_lat = float(pickup_lat)
#         pickup_long = float(pickup_long)
#         destination_lat = float(destination_lat)
#         destination_long = float(destination_long)
#     except (ValueError, TypeError):
#         return error_response(
#             code='INVALID_TYPE',
#             message='Coordinates must be valid numbers',
#             field='coordinates',
#             issue='All coordinate fields must be floats',
#             status=status.HTTP_400_BAD_REQUEST
#         )

#     # Parse distance and duration (optional but recommended)
#     try:
#         distance_km = float(distance_km) if distance_km is not None else None
#         duration_min = float(duration_min) if duration_min is not None else None
#     except (ValueError, TypeError):
#         distance_km = None
#         duration_min = None

#     # Estimate fare
#     fare = estimate_amount(
#         distance_km=distance_km or 0,
#         duration_min=duration_min or 0,
#         vehicle_type=vehicle_type
#     )
#     estimated_fare = fare['total_fare']

#     # Resolve VehicleType for storing on Trip
#     from servers.driver.models import VehicleType, Vehicle
#     requested_vt = None
#     if vehicle_type:
#         requested_vt = VehicleType.objects.filter(type__iexact=vehicle_type).first()

#     try:
#         with transaction.atomic():
#             trip_obj = Trip.objects.create(
#                 user_id=request.user,
#                 pickup_lat=pickup_lat,
#                 pickup_long=pickup_long,
#                 destination_lat=destination_lat,
#                 destination_long=destination_long,
#                 pickup_address=pickup_address,
#                 destination_address=destination_address,
#                 estimated_fare=estimated_fare,
#                 estimated_distance_km=Decimal(str(distance_km)) if distance_km else None,
#                 surge_multiplier=fare['surge_multiplier'],
#                 requested_vehicle_type=requested_vt,
#             )

#             # Create FarePricing breakdown record
#             FarePricing.objects.create(
#                 trip_id=trip_obj,
#                 base_fare=fare['base_fare'],
#                 distance_fare=fare['distance_fare'],
#                 time_fare=fare['time_fare'],
#                 surge_multiplier=fare['surge_multiplier'],
#                 total_fare=fare['total_fare'],
#             )

#             # Publish ride request to Redis Stream
#             publish_ride_request(
#                 ride_id=trip_obj.id,
#                 rider_id=request.user.id,
#                 pickup_lng=pickup_long,
#                 pickup_lat=pickup_lat,
#                 destination_lng=destination_long,
#                 destination_lat=destination_lat,
#             )

#         # Find nearby drivers and filter by vehicle type
#         drivers = nearby_drivers(lng=pickup_long, lat=pickup_lat, radius=5000, count=50)
#         nearby_count = 0
#         if drivers:
#             if vehicle_type:
#                 # Extract driver IDs from Redis results
#                 driver_ids = []
#                 for d in drivers:
#                     dk = d[0] if isinstance(d, (list, tuple)) else d
#                     if isinstance(dk, str) and dk.startswith('driver:'):
#                         driver_ids.append(dk.split(':')[1])
#                 # Filter by vehicle type
#                 if driver_ids:
#                     nearby_count = Vehicle.objects.filter(
#                         driver_id__id__in=driver_ids,
#                         vehicle_type_id__type__iexact=vehicle_type,
#                         status='active',
#                     ).values('driver_id').distinct().count()
#             else:
#                 nearby_count = len(drivers)

#         return success_response(
#             {
#                 'trip_id': trip_obj.id,
#                 'estimated_fare': str(trip_obj.estimated_fare),
#                 'fare_breakdown': {
#                     'base_fare': str(fare['base_fare']),
#                     'distance_fare': str(fare['distance_fare']),
#                     'time_fare': str(fare['time_fare']),
#                     'surge_multiplier': str(fare['surge_multiplier']),
#                 },
#                 'nearby_drivers_count': nearby_count,
#                 'message': 'Ride request created successfully',
#             },
#             status.HTTP_201_CREATED
#         )

#     except Exception as e:
#         logger.error(f"Error creating ride request: {str(e)}")
#         return error_response(
#             code='INTERNAL_ERROR',
#             message='Failed to create ride request',
#             field='general',
#             issue=str(e),
#             status=status.HTTP_500_INTERNAL_SERVER_ERROR
#         )


class TripPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def ride_history(request):
    """
    Get ride history for the authenticated rider.
    Returns paginated list of past trips, newest first.
    
    Query params:
        ?page=1         - Page number
        ?page_size=10   - Items per page (max 50)
        ?status=completed - Filter by status (optional)
    """
    trips = Trip.objects.filter(
        user_id=request.user
    ).select_related(
        'status_id', 'driver_id', 'driver_id__user_id', 'vehicle_id', 'vehicle_id__vehicle_type_id', 'zone'
    ).prefetch_related('tips').order_by('-requested_at')

    # Optional status filter
    status_filter = request.query_params.get('status')
    if status_filter:
        trips = trips.filter(status_id__status_code=status_filter)

    paginator = TripPagination()
    page = paginator.paginate_queryset(trips, request)
    serializer = TripListSerializer(page, many=True)

    return success_response(paginator.get_paginated_response(serializer.data).data, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsDriver])
def driver_history(request):
    """
    Get trip history for the authenticated driver.
    Returns paginated list of past trips, newest first.
    
    Query params:
        ?page=1         - Page number
        ?page_size=10   - Items per page (max 50)
        ?status=completed - Filter by status (optional)
        ?start_date=YYYY-MM-DD - Filter trips requested from this day (inclusive) (optional)
        ?end_date=YYYY-MM-DD   - Filter trips requested up to this day (inclusive) (optional)
    """
    try:
        driver = request.user.driver
    except Exception:
        return error_response(
            code='NOT_DRIVER',
            message='No driver profile found for this user',
            field='user',
            issue='User does not have a driver profile',
            status=status.HTTP_403_FORBIDDEN
        )

    trips = Trip.objects.filter(
        driver_id=driver
    ).select_related(
        'status_id', 'user_id', 'vehicle_id', 'vehicle_id__vehicle_type_id', 'zone'
    ).prefetch_related('tips').order_by('-requested_at')

    # Optional status filter
    status_filter = request.query_params.get('status')
    if status_filter:
        trips = trips.filter(status_id__status_code=status_filter)

    # Optional date range filter (inclusive calendar days, matched on
    # requested_at — the field this endpoint orders by). Accepts either
    # a bare 'YYYY-MM-DD' or a full ISO-8601 datetime; invalid values
    # are ignored so a typo in one param never breaks the listing.
    from django.utils import timezone

    current_tz = timezone.get_current_timezone()
    start_date = (request.query_params.get('start_date') or '').strip()
    end_date = (request.query_params.get('end_date') or '').strip()
    if start_date:
        try:
            start_day = datetime.strptime(start_date, '%Y-%m-%d').date()
        except ValueError:
            try:
                start_day = datetime.fromisoformat(start_date.replace('Z', '+00:00')).date()
            except (ValueError, TypeError):
                start_day = None
        if start_day:
            trips = trips.filter(requested_at__gte=timezone.make_aware(
                datetime.combine(start_day, time.min), current_tz))
    if end_date:
        try:
            end_day = datetime.strptime(end_date, '%Y-%m-%d').date()
        except ValueError:
            try:
                end_day = datetime.fromisoformat(end_date.replace('Z', '+00:00')).date()
            except (ValueError, TypeError):
                end_day = None
        if end_day:
            trips = trips.filter(requested_at__lt=timezone.make_aware(
                datetime.combine(end_day + timedelta(days=1), time.min), current_tz))

    paginator = TripPagination()
    page = paginator.paginate_queryset(trips, request)
    serializer = TripListSerializer(page, many=True)

    return success_response(paginator.get_paginated_response(serializer.data).data, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def trip_detail(request, trip_id):
    """
    Get detailed info for a single trip, including fare breakdown and ratings.
    Only the rider or assigned driver can view.

    Served from Postgres, always. There used to be a Redis fast path here
    that (a) authorised the caller against *cached* rider/driver ids, so a
    stale hash granted access to a reassigned trip, (b) returned a
    different field set from the DB path — clients saw a trip with no OTP
    and no fare breakdown depending purely on cache state, and (c) dropped
    the rider's OTP entirely, which is the one field the rider needs at
    pickup. One indexed primary-key read is not worth those failure modes.
    """
    try:
        trip = Trip.objects.select_related(
            'status_id', 'driver_id', 'driver_id__user_id',
            'vehicle_id', 'vehicle_id__vehicle_type_id'
        ).prefetch_related(
            'fare_pricing', 'ratings', 'ratings__rater_id'
        ).get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found',
            field='trip_id',
            issue=f'No trip with id {trip_id}',
            status=status.HTTP_404_NOT_FOUND
        )

    # Access check: must be the rider or the assigned driver
    is_rider = trip.user_id_id == request.user.id
    is_driver = (
        trip.driver_id and
        hasattr(request.user, 'driver') and
        trip.driver_id_id == request.user.driver.id
    )
    if not is_rider and not is_driver:
        # 13 Nov: someone else's trip is answered exactly like a trip that does not exist.
        return trip_not_found(trip_id)

    serializer = TripDetailSerializer(trip, context={'request': request})
    return success_response(serializer.data, status.HTTP_200_OK)

def _ops_may(user, trip, permission='trip.read'):
    """Console staff reach a trip only inside their city scope, never by is_staff alone."""
    from servers.admin_access.bridge import granted, node_of
    return granted(user, permission, node_of(trip))[0]


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def trip_driver_details(request,trip_id):
    """Driver + vehicle details for a trip.

    Authorisation happens against the DB BEFORE anything is returned. This
    endpoint previously served the Redis hash — driver name, phone number,
    rating and number plate — to any authenticated caller who could guess a
    trip id, on both the cache and the DB path. That undid the whole
    "driver's phone number is never exposed" posture: you could enumerate
    trip ids and harvest driver phone numbers.

    NOTE: the rider's OTP is never returned here. It is only visible to the
    rider via /ride/active/ or /ride/trip/<id>/.
    """
    from servers.redis_client import get_cached_trip

    try:
        auth_trip = Trip.objects.only(
            'id', 'user_id', 'driver_id',
        ).get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found',
            field='trip_id',
            issue=f'No trip with id {trip_id}',
            status=status.HTTP_404_NOT_FOUND
        )

    is_rider = auth_trip.user_id_id == request.user.id
    is_driver = (
        auth_trip.driver_id_id
        and getattr(request.user, 'driver', None) is not None
        and auth_trip.driver_id_id == request.user.driver.id
    )
    if not (is_rider or is_driver or _ops_may(request.user, auth_trip)):
        # 13 Nov: someone else's trip is answered exactly like a trip that does not exist.
        return trip_not_found(trip_id)

    cached = get_cached_trip(trip_id)
    if cached and 'driver_id' in cached:
        return success_response({
            'id': trip_id,
            'public_ref': Trip.objects.filter(pk=trip_id).values_list('public_ref', flat=True).first(),
            'status': cached.get('status'),
            'driver_name': cached.get('driver_name'),
            # Masked calls only (9 Nov): the rider never receives the driver's number. The key
            # stays, always null, so installed apps parse the response as before.
            'driver_phone': None,
            'driver_rating': cached.get('driver_rating'),
            'vehicle_info': {
                'vehicle_number': cached.get('vehicle_number'),
                'brand': cached.get('vehicle_brand'),
                'model': cached.get('vehicle_model'),
                'color': cached.get('vehicle_color')
            },
            'source': 'cache'
        }, status.HTTP_200_OK)

    # Fall back to DB query
    try:
        trip = Trip.objects.select_related(
            'status_id', 'driver_id', 'driver_id__user_id',
            'vehicle_id', 'vehicle_id__vehicle_type_id'
        ).get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found',
            field='trip_id',
            issue=f'No trip with id {trip_id}',
            status=status.HTTP_404_NOT_FOUND
        )

    data = {
        'id': trip.id,
        'public_ref': trip.public_ref,  # 24 Nov: the reference the rider can share
        'status': trip.status_id.status_code if trip.status_id else 'pending',
        'driver_name': trip.driver_id.public_name if trip.driver_id else None,
        'driver_phone': None,  # masked calls only (9 Nov); see the cache path above
        'driver_rating': str(trip.driver_id.ratings) if trip.driver_id else None,
        'vehicle_info': None,
        'source': 'database'
    }

    if trip.vehicle_id:
        v = trip.vehicle_id
        data['vehicle_info'] = {
            'vehicle_number': v.vehicle_number,
            'brand': v.brand,
            'model': v.model,
            'color': v.color
        }
        
    return success_response(data, status.HTTP_200_OK)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def rate_trip(request):
    """
    Submit a rating for a completed trip.

    Expected: {
        "trip_id": int,
        "score": int (1-5),
        "comments": str (optional)
    }

    - Riders rate drivers, drivers rate riders.
    - One rating per user per trip.
    - Auto-updates the rated user's average rating.
    """
    from servers.ride.models import Rating
    from servers.driver.models import Driver
    from servers.rider.models import Rider
    from django.db.models import Avg, F

    trip_id = request.data.get('trip_id')
    score = request.data.get('score')
    comments = request.data.get('comments', '')

    if not trip_id or score is None:
        return error_response(
            code='MISSING_FIELDS',
            message='trip_id and score are required',
            field='trip_id,score',
            issue='Both trip_id and score must be provided',
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        score = int(score)
    except (ValueError, TypeError):
        return error_response(
            code='INVALID_SCORE',
            message='Score must be an integer',
            field='score',
            issue='Score must be a number between 1 and 5',
            status=status.HTTP_400_BAD_REQUEST
        )

    if score < 1 or score > 5:
        return error_response(
            code='INVALID_SCORE',
            message='Score must be between 1 and 5',
            field='score',
            issue=f'Received {score}, expected 1-5',
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        trip = Trip.objects.select_related('driver_id', 'user_id', 'status_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found',
            field='trip_id',
            issue=f'Trip {trip_id} does not exist',
            status=status.HTTP_404_NOT_FOUND
        )

    # Must be completed
    if not trip.status_id or trip.status_id.status_code != 'completed':
        return error_response(
            code='TRIP_NOT_COMPLETED',
            message='You can only rate a completed trip',
            field='trip_id',
            issue='Trip is not in completed status',
            status=status.HTTP_400_BAD_REQUEST
        )

    user = request.user
    is_rider = str(trip.user_id_id) == str(user.id)
    is_driver = trip.driver_id and str(trip.driver_id.user_id_id) == str(user.id)

    if not is_rider and not is_driver:
        return error_response(
            code='FORBIDDEN',
            message='You are not a participant of this trip',
            field='trip_id',
            issue='Only the rider or driver can rate this trip',
            status=status.HTTP_403_FORBIDDEN
        )

    # Check for duplicate rating
    if Rating.objects.filter(trip_id=trip, rater_id=user).exists():
        return error_response(
            code='ALREADY_RATED',
            message='You have already rated this trip',
            field='trip_id',
            issue='Duplicate rating not allowed',
            status=status.HTTP_409_CONFLICT
        )

    with transaction.atomic():
        rating = Rating.objects.create(
            trip_id=trip,
            rater_id=user,
            score=score,
            comments=comments
        )

        # Recompute the rated person's average across ALL their trips.
        #
        # The previous query filtered `rater_id=trip.user_id`, which scoped
        # the average to ratings given by *this single rider*, then excluded
        # the driver themselves. That meant a driver's "average score" was
        # actually "average score the current rider has given this driver"
        # — usually one or two data points, often the just-submitted score.
        #
        # The correct query for a driver's average is: every Rating whose
        # trip's driver was this driver AND whose rater was that trip's
        # rider. F('trip_id__user_id') checks the rater of each row equals
        # the rider of THAT row's trip — confirming it's a rider→driver
        # rating, not the other direction.
        if is_rider and trip.driver_id:
            driver = trip.driver_id
            avg = Rating.objects.filter(
                trip_id__driver_id=driver,
                rater_id=F('trip_id__user_id'),
            ).aggregate(avg_score=Avg('score'))['avg_score']
            if avg:
                driver.ratings = round(Decimal(str(avg)), 2)
                driver.save(update_fields=['ratings'])

        elif is_driver:
            # Driver -> rider rating. Routed through the rating-decay
            # service so flag-for-review + soft-block thresholds are
            # honoured. Previous code did a raw running average that
            # never touched flagged_for_review.
            try:
                rider = Rider.objects.get(user_id=trip.user_id)
                from servers.rider.rating_decay import apply_rider_rating
                apply_rider_rating(rider, score)
            except Rider.DoesNotExist:
                pass

    return success_response({
        'rating_id': rating.id,
        'trip_id': trip.id,
        'score': rating.score,
        'comments': rating.comments,
        'message': 'Rating submitted successfully',
    }, status.HTTP_201_CREATED)


def _latest_receipt_with_pdf(request, trip_id, *, file=False):
    """(receipt, None) for the trip's latest receipt with its PDF ready, else (None, error response).

    The trip's rider and console staff with the trip in scope. For the file itself (file=True) also
    the trip's driver; staff then need pii.view and ?reveal=1, with one audit row, because the PDF
    carries the rider's name and addresses unmasked (the console export rule). Anyone else gets the
    same answer as for a trip that does not exist.
    """
    from servers.ride.models import Receipt, Trip
    try:
        trip = Trip.objects.select_related('driver_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return None, error_response(
            code='NOT_FOUND', message='Trip not found.',
            field='trip_id', issue=f'No trip {trip_id}',
            status=status.HTTP_404_NOT_FOUND,
        )
    is_rider = trip.user_id_id == request.user.id
    is_driver = bool(file and trip.driver_id_id and trip.driver_id.user_id_id == request.user.id)
    if not (is_rider or is_driver or _ops_may(request.user, trip)):
        # 13 Nov: someone else's trip is answered exactly like a trip that does not exist.
        return None, trip_not_found(trip_id)
    if file and not (is_rider or is_driver):
        from servers.admin_access.bridge import node_of
        from servers.admin_access.masking import exports_unmasked
        if not exports_unmasked(request, target_type='trip', row_count=1, reason='receipt pdf',
                                node=node_of(trip)):
            return None, error_response(
                code='REVEAL_REQUIRED', message='Opening a receipt shows personal data. Ask to reveal it.',
                field='reveal', issue='staff need pii.view and ?reveal=1 for the receipt file',
                status=status.HTTP_403_FORBIDDEN,
            )
    from servers.ride.receipts import _licence_block
    if _licence_block(trip):
        # 13 Dec (owner): production holds the PDF too while the licence number is blank.
        return None, error_response(
            code='RECEIPT_HELD', message='Your receipt will be available soon. The fare is shown in the app.',
            field='trip_id', issue='receipt held: licence not configured',
            status=status.HTTP_409_CONFLICT,
        )
    receipt = Receipt.objects.filter(trip_id=trip).order_by('-version', '-id').first()
    if receipt:
        # 1 Dec: the PDF made at the drop said "pending"; rebuild it once the payment has settled.
        from servers.ride.receipts import refresh_receipt_pdf
        refresh_receipt_pdf(receipt)
    if not receipt or not receipt.pdf_file:
        return None, error_response(
            code='PDF_UNAVAILABLE',
            message='No PDF available for this trip yet. Try resending the receipt.',
            field='trip_id', issue='no pdf_file on latest Receipt',
            status=status.HTTP_404_NOT_FOUND,
        )
    return receipt, None


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def receipt_pdf(request, trip_id):
    """Facts about the latest receipt's PDF; the file itself comes from /receipt/file/.

    24 Dec (owner): no storage (S3) link is ever sent to an app or shown to a person, so this no
    longer returns pdf_url. Rider (or console staff) only, as before.
    """
    receipt, problem = _latest_receipt_with_pdf(request, trip_id)
    if problem:
        return problem
    return success_response(
        {
            'trip_id': receipt.trip_id_id,
            'receipt_number': receipt.receipt_number,
            'version': receipt.version,
            'file_path': f'/ride/trip/{receipt.trip_id_id}/receipt/file/',
        },
        status.HTTP_200_OK,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def receipt_file(request, trip_id):
    """The latest receipt's PDF bytes, for the in-app viewer (24 Dec, owner).

    The trip's rider or driver, or console staff with the trip in scope who asked to reveal it. The
    bytes are read from storage here, so the storage location never leaves the server.
    """
    from django.http import HttpResponse
    receipt, problem = _latest_receipt_with_pdf(request, trip_id, file=True)
    if problem:
        return problem
    trip = receipt.trip_id
    if trip.user_id_id != request.user.id and trip.driver_id_id \
            and trip.driver_id.user_id_id == request.user.id:
        # 24 Dec: the driver's copy greets the driver, never "Hi <rider>".
        from servers.ride.receipts import _build_receipt_pdf
        data = _build_receipt_pdf(receipt, reader='driver')
        if not data:
            return error_response(code='PDF_UNAVAILABLE', message='The receipt is not ready yet.', field='trip_id',
                                  issue='driver copy could not be made', status=status.HTTP_404_NOT_FOUND)
    else:
        receipt.pdf_file.open('rb')
        try:
            data = receipt.pdf_file.read()
        finally:
            receipt.pdf_file.close()
    import re
    # Server-made today; kept to safe characters anyway, since it goes into a header.
    name = re.sub(r'[^A-Za-z0-9._-]', '-', receipt.receipt_number or '') or f'receipt-{receipt.trip_id_id}'
    response = HttpResponse(data, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{name}.pdf"'
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def apply_promo_endpoint(request):
    """Preview a promo code against a fare quote.

    Body: {"code": str, "fare": "150.00",
           "pickup_lat": ..., "pickup_long": ..., "vehicle_type": optional}
    The pickup is used to scope zone-bound promos. We don't redeem
    yet; that happens once the trip is created. The response is the
    same shape as PromoResult.to_dict().
    """
    from servers.ride.promos import apply_promo
    from servers.pricing.services import find_zone_for_point
    code = (request.data.get('code') or '').strip()
    fare = request.data.get('fare')
    if not code or fare is None:
        return error_response(
            code='MISSING_FIELDS', message='code + fare required',
            field='code,fare', issue='Both required',
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        fare_dec = Decimal(str(fare))
    except Exception:
        return error_response(
            code='INVALID_TYPE', message='fare must be numeric',
            field='fare', issue=str(fare),
            status=status.HTTP_400_BAD_REQUEST,
        )
    zone = None
    p_lat = request.data.get('pickup_lat')
    p_lon = request.data.get('pickup_long')
    if p_lat is not None and p_lon is not None:
        try:
            zone = find_zone_for_point(float(p_lat), float(p_lon))
        except Exception:
            zone = None
    # US (additive tax): the preview shows tax on the fare AFTER the discount (AUDIT 27.59 ruling 2),
    # using the card of the vehicle class when the client names one. Inclusive tax: nothing changes.
    tax = None
    vt_name = (request.data.get('vehicle_type') or '').strip()
    if zone is not None and vt_name:
        from servers.driver.models import VehicleType
        from servers.pricing.promo_tax import additive_context
        tax = additive_context(zone, VehicleType.objects.filter(type__iexact=vt_name).first())
    result = apply_promo(code, request.user, fare_dec, zone=zone, tax=tax)
    http_status = status.HTTP_200_OK if result.ok else status.HTTP_400_BAD_REQUEST
    return success_response(result.to_dict(), http_status) if result.ok else error_response(
        code=result.reason or 'PROMO_INVALID',
        message=result.description or 'Promo could not be applied.',
        field='code', issue=result.reason,
        status=http_status,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def trip_chat_unread(request, trip_id):
    """How many of the other side's chat messages the caller has not read yet (22 Dec: the badge
    on the in-trip chat button). Read-only: unlike the history, it marks nothing read."""
    from servers.ride.models import ChatMessage
    try:
        trip = Trip.objects.select_related('driver_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return trip_not_found(trip_id)
    if trip.user_id_id == request.user.id:
        role = 'rider'
    elif trip.driver_id and trip.driver_id.user_id_id == request.user.id:
        role = 'driver'
    else:
        return trip_not_found(trip_id)
    unread = ChatMessage.objects.filter(trip=trip, read_at__isnull=True).exclude(sender_role=role).count()
    return success_response({'unread': unread}, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def trip_confirm_cash(request, trip_id):
    """REST fallback for the driver's "Cash collected" (22 Dec). The trip socket's `confirm_cash`
    stays the first way in; after completion that socket may be closed, and the button then did
    nothing. Same rule for both (servers/ride/cash_confirm.py), idempotent, assigned driver only.
    On success the rider and the trip group hear it exactly as from the socket."""
    from servers.ride.cash_confirm import confirm_cash_payment
    try:
        trip = Trip.objects.select_related('driver_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return trip_not_found(trip_id)
    if not (trip.driver_id and trip.driver_id.user_id_id == request.user.id):
        # Someone else's trip is answered exactly like a trip that does not exist.
        return trip_not_found(trip_id)
    result = confirm_cash_payment(trip_id)
    if not result.get('success'):
        return error_response(
            code='CASH_NOT_CONFIRMED', message=result.get('error') or 'Could not confirm the cash.',
            field='trip_id', issue='confirm_cash refused',
            status=(status.HTTP_503_SERVICE_UNAVAILABLE if result.get('retryable') else status.HTTP_409_CONFLICT),
        )
    if not result.get('already'):
        try:
            from asgiref.sync import async_to_sync
            from channels.layers import get_channel_layer
            layer = get_channel_layer()
            event = {'type': 'trip_status_update', 'trip_id': trip_id, 'status': 'confirm_cash',
                     'message': result.get('message', ''), 'driver_id': trip.driver_id_id}
            async_to_sync(layer.group_send)(f'trip_{trip_id}', event)
            if result.get('rider_id'):
                async_to_sync(layer.group_send)(f"rider_{result['rider_id']}", {
                    **event, 'type': 'trip_update', 'driver_name': ''})
        except Exception:  # noqa: BLE001 -- the money is committed; a missed live event is not an error
            logger.warning('confirm_cash_rest broadcast failed trip=%s', trip_id, exc_info=True)
    return success_response({'confirmed': True, 'message': result.get('message', '')}, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def trip_chat_history(request, trip_id):
    """Paginated chat history for a trip.

    Both rider and driver may read; admin too. Messages are returned
    in chronological order. Marks all the caller's unread messages as
    read on each fetch (cheap query, sets read_at).
    """
    from servers.ride.models import ChatMessage, Trip
    from django.utils import timezone
    try:
        trip = Trip.objects.select_related('driver_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND', message='Trip not found.',
            field='trip_id', issue=f'No trip {trip_id}',
            status=status.HTTP_404_NOT_FOUND,
        )
    is_rider = trip.user_id_id == request.user.id
    is_driver = trip.driver_id and trip.driver_id.user_id_id == request.user.id
    if not (is_rider or is_driver or _ops_may(request.user, trip)):
        # 13 Nov: someone else's trip is answered exactly like a trip that does not exist.
        return trip_not_found(trip_id)

    qs = ChatMessage.objects.filter(trip=trip).order_by('created_at')
    paginator = PageNumberPagination()
    paginator.page_size = 50
    page = paginator.paginate_queryset(qs, request)
    payload = [
        {
            'id': m.id,
            'sender_role': m.sender_role,
            'body': m.body,
            'is_system': m.is_system,
            'created_at': m.created_at.isoformat(),
            'read_at': m.read_at.isoformat() if m.read_at else None,
        }
        for m in page
    ]
    # Mark peer messages as read for this caller.
    role = 'rider' if is_rider else ('driver' if is_driver else None)
    if role:
        ChatMessage.objects.filter(trip=trip).exclude(
            sender_role=role,
        ).filter(read_at__isnull=True).update(read_at=timezone.now())
    return success_response(paginator.get_paginated_response(payload).data, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def resend_receipt(request, trip_id):
    """Re-send the rider's receipt for a completed trip.

    The rider, or an admin, may trigger this. Sends the most recent
    Receipt row's stored html_body via email; does NOT create a new
    Receipt version (for that, an admin uses Django admin to issue a
    new version after a fare adjustment).
    """
    from servers.ride.models import Trip, Receipt
    from servers.ride.receipts import issue_receipt

    try:
        trip = Trip.objects.select_related('user_id', 'status_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND', message='Trip not found.', field='trip_id',
            issue=f'No trip with id={trip_id}', status=status.HTTP_404_NOT_FOUND,
        )

    if not (trip.user_id_id == request.user.id or _ops_may(request.user, trip, 'support.reply')):
        # 13 Nov: someone else's trip is answered exactly like a trip that does not exist.
        return trip_not_found(trip_id)

    if not trip.status_id or trip.status_id.status_code != 'completed':
        return error_response(
            code='INVALID_STATE',
            message='Receipts are only available for completed trips.',
            field='trip_id',
            issue=f'Trip status is {trip.status_id.status_code if trip.status_id else "unknown"!r}',
            status=status.HTTP_400_BAD_REQUEST,
        )

    receipt = issue_receipt(trip, force_resend=True)
    if receipt and trip.user_id_id != request.user.id:
        # 25 Nov (owner): staff resends are in the audit log.
        from servers.admin_audit.services import record_admin_action
        record_admin_action(request, action='trip_receipt_resent', target_type='trip', target_id=trip.id,
                            after={'receipt': getattr(receipt, 'id', None)}, reason='Receipt resent by support')
    if not receipt:
        return error_response(
            code='RECEIPT_UNAVAILABLE', message='Could not issue receipt.',
            field='trip_id', issue='issue_receipt returned None',
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    return success_response(
        {
            'trip_id': trip.id,
            'receipt_number': receipt.receipt_number,
            'sent_to': receipt.sent_to_email,
            'last_sent_at': receipt.last_sent_at.isoformat() if receipt.last_sent_at else None,
            'failure_reason': receipt.send_failure_reason or None,
        },
        status.HTTP_200_OK,
    )


def _broadcast_cancel(trip_id, rider_id, cancelled_by, message):
    """Tell both apps' sockets a trip was cancelled over REST (2026-11-06).

    The socket cancel always broadcast; these REST cancels did not, so a rider
    whose driver cancelled here stayed on "on the way". Same frames as the socket.
    """
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        if layer is None:
            return
        event = {'trip_id': str(trip_id), 'status': 'cancel', 'message': message,
                 'driver_id': None, 'cancelled_by': cancelled_by}
        async_to_sync(layer.group_send)(f'trip_{trip_id}', {**event, 'type': 'trip_status_update'})
        async_to_sync(layer.group_send)(f'rider_{rider_id}',
                                        {**event, 'type': 'trip_update', 'driver_name': ''})
    except Exception:  # noqa: BLE001
        logger.warning('cancel socket event failed for trip %s', trip_id, exc_info=True)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsDriver])
def driver_cancel_trip(request, trip_id):
    """Driver cancels a trip AFTER accepting it (before the trip starts).

    Body: {"reason": "no_show|vehicle_issue|safety|personal|other",
           "note": "optional free-text"}

    Cancelling a trip carries a penalty:
        * Recorded in DriverCancellation (24h rolling counter).
        * 3 cancels in 24h -> 1-hour online lockout
          (Driver.fatigue_lockout_until).
        * Rating decremented by 0.1 (clamped at 0).

    Only the trip's driver may call this, and only while the trip is
    in 'accepted' or 'reached' state. Once the trip is in 'in_progress'
    the driver cannot cancel from the app -- they must use support.
    """
    from django.utils import timezone
    from servers.ride.models import Trip, TripStatus
    from servers.driver.fatigue import apply_cancellation_penalty
    from servers.rider.models import Notification

    # 13 Nov: a trip that is not this driver's is "not found", before anything about the body.
    if not Trip.objects.filter(id=trip_id, driver_id__user_id=request.user).exists():
        return trip_not_found(trip_id)

    reason = (request.data.get('reason') or '').strip()
    note = (request.data.get('note') or '').strip()
    valid_reasons = {'no_show', 'vehicle_issue', 'safety', 'personal', 'other'}
    if reason not in valid_reasons:
        return error_response(
            code='INVALID_REASON',
            message=f'reason must be one of: {", ".join(sorted(valid_reasons))}',
            field='reason',
            issue=f'Got reason={reason!r}',
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        with transaction.atomic():
            trip = Trip.objects.select_for_update(of=('self',)).select_related(
                'status_id', 'driver_id', 'driver_id__user_id', 'user_id',
            ).get(id=trip_id)

            if not trip.driver_id or trip.driver_id.user_id_id != request.user.id:
                return trip_not_found(trip_id)

            current_state = (trip.status_id.status_code if trip.status_id else '').lower()
            if current_state not in ('accepted', 'reached'):
                return error_response(
                    code='INVALID_STATE',
                    message=(
                        'A driver-initiated cancel is only allowed before the '
                        'trip starts. Use support if the trip is already in '
                        'progress.'
                    ),
                    field='trip_id',
                    issue=f'Trip is in {current_state!r}',
                    status=status.HTTP_400_BAD_REQUEST,
                )

            cancelled_status, _ = TripStatus.objects.get_or_create(
                status_code='cancelled',
                defaults={'description': 'Trip cancelled'},
            )
            trip.status_id = cancelled_status
            trip.cancelled_at = timezone.now()
            trip.cancelled_by = 'driver'
            trip.cancellation_reason = (f'{reason}: {note}'.strip(': ') if note else reason)[:255]
            trip.save(update_fields=[
                'status_id', 'cancelled_at', 'cancelled_by', 'cancellation_reason',
            ])

            driver = trip.driver_id
            penalty = apply_cancellation_penalty(driver, trip, reason, note)
            # MVAG 2025: an unjustified cancel also costs the driver 10% of the fare (capped).
            from .cancellation_penalty import assess as _assess_cancel
            _assess_cancel(trip)

        # Free the driver from the Redis active-trip map so they can be
        # offered new requests once any lockout expires.
        try:
            from servers.redis_client import clear_driver_active_trip
            clear_driver_active_trip(driver.id)
        except Exception:  # noqa: BLE001
            logger.exception('clear_driver_active_trip failed for driver=%s', driver.id)

        # Dismiss any candidate offer still outstanding for this trip. A
        # driver cancelling an already-assigned trip normally has no
        # candidates left, but a cancel racing a dispatch wave can, and the
        # helper is a no-op when the set is empty.
        try:
            from servers.ride.dispatch import dismiss_outstanding_offers
            dismiss_outstanding_offers(trip.id, reason='driver_cancelled')
        except Exception:  # noqa: BLE001
            logger.exception('offer dismissal failed for trip=%s', trip.id)

        from servers.notifications.ride_copy import ride_copy
        try:
            dc_title, dc_message = ride_copy(
                'driver_canceled_rider', trip.user_id, ref=refs.trip_ref(trip))
            Notification.objects.create(
                user_id=trip.user_id,
                title=dc_title,
                message=dc_message,
                notif_type='ride_event',
                trip=trip,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning('Rider cancel notification failed: %s', exc)

        transaction.on_commit(lambda t=trip: _broadcast_cancel(
            t.id, t.user_id_id, 'driver',
            ride_copy('driver_canceled_frame', t.user_id)[1]))

        return success_response(
            {
                'trip_id': trip.id,
                'status': 'cancelled',
                'penalty': penalty.to_dict(),
            },
            status.HTTP_200_OK,
        )

    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found.',
            field='trip_id',
            issue=f'No trip with id={trip_id}',
            status=status.HTTP_404_NOT_FOUND,
        )


#: Rider cancel reasons that only make sense once a driver is assigned (11 Nov).
DRIVER_ONLY_CANCEL_REASONS = ('no_show', 'wrong_location')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def rider_cancel_trip(request, trip_id):
    """Rider cancels their own trip.

    Body (optional):
        {"reason": "no_show|wrong_location|too_long|safety|other",
         "note": "optional free-text"}

    The rider can cancel in any active state: 'requested', 'accepted',
    'reached', or 'in_progress'. If a driver is assigned, they are
    notified via push + WebSocket and their active-trip flag is cleared.
    If an online payment was completed, a refund is initiated.
    """
    from django.utils import timezone
    from servers.ride.models import Trip, TripStatus
    from servers.ride.utils import process_refund_on_cancel
    from servers.rider.models import Notification
    from servers.auth_user.services import send_push_notification

    reason = (request.data.get('reason') or '').strip()
    note = (request.data.get('note') or '').strip()

    # Optional: validate reason if provided
    if reason:
        valid_reasons = {'no_show', 'wrong_location', 'too_long', 'safety', 'other',
                         'changed_plans', 'booked_by_mistake'}
        if reason not in valid_reasons:
            return error_response(
                code='INVALID_REASON',
                message=f'reason must be one of: {", ".join(sorted(valid_reasons))}',
                field='reason',
                issue=f'Got reason={reason!r}',
                status=status.HTTP_400_BAD_REQUEST,
            )

    try:
        with transaction.atomic():
            trip = Trip.objects.select_for_update(of=('self',)).select_related(
                'status_id', 'driver_id', 'driver_id__user_id', 'user_id',
            ).get(id=trip_id)

            # 1. Authorization: only the trip's rider
            if trip.user_id_id != request.user.id:
                return trip_not_found(trip_id)  # 13 Nov: not yours reads as not there

            # Before a driver is assigned there is no driver to be late or at the wrong point (11 Nov).
            if reason in DRIVER_ONLY_CANCEL_REASONS and not trip.driver_id_id:
                return error_response(
                    code='INVALID_REASON', message='That reason needs a driver on the way.',
                    field='reason', issue=f'Got reason={reason!r} before assignment',
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # 2. State validation
            current_state = (
                trip.status_id.status_code if trip.status_id else ''
            ).lower()
            if current_state in ('completed', 'cancelled'):
                return error_response(
                    code='INVALID_STATE',
                    message=f'Trip is already {current_state}.',
                    field='trip_id',
                    issue=f'Cannot cancel a {current_state} trip',
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if current_state not in ('requested', 'accepted', 'reached', 'in_progress'):
                return error_response(
                    code='INVALID_STATE',
                    message=f'Cannot cancel trip in {current_state!r} state.',
                    field='trip_id',
                    issue='Unexpected trip state',
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # 3. Apply cancellation
            cancelled_status, _ = TripStatus.objects.get_or_create(
                status_code='cancelled',
                defaults={'description': 'Trip cancelled'},
            )
            trip.status_id = cancelled_status
            trip.cancelled_at = timezone.now()
            # `reason` and `note` were collected, validated — and then
            # discarded. Ops had no way to tell a no-show from a rider who
            # cancelled because the driver was 20 minutes away.
            trip.cancelled_by = 'rider'
            trip.cancellation_reason = (f'{reason}: {note}'.strip(': ') if note else reason)[:255]
            trip.save(update_fields=[
                'status_id', 'cancelled_at', 'cancelled_by', 'cancellation_reason',
            ])
            # MVAG 2025: an unjustified cancel is due on the rider's next trip (never charged now).
            from .cancellation_penalty import assess as _assess_cancel
            cancel_penalty = _assess_cancel(trip)

            # 4. Process refund if applicable
            refund_result = process_refund_on_cancel(trip)
            from servers.notifications.ride_copy import ride_copy
            cancel_title, cancel_message = ride_copy('rider_canceled', trip.user_id)
            transaction.on_commit(lambda t=trip: _broadcast_cancel(
                t.id, t.user_id_id, 'rider', cancel_message))

            # 5. Notification for the rider
            try:
                Notification.objects.create(
                    user_id=trip.user_id,
                    title=cancel_title,
                    message=cancel_message,
                    notif_type='ride_event',
                    trip=trip,
                )
            except Exception as exc:
                logger.warning('Rider cancel notification failed: %s', exc)

            # 6. Push notification to rider
            try:
                send_push_notification(
                    trip.user_id,
                    cancel_title,
                    cancel_message,
                    {'trip_id': str(trip.id), 'type': 'ride_cancelled'},
                )
            except Exception as exc:
                logger.warning('Rider cancel push failed: %s', exc)

            driver_id = trip.driver_id_id

        # --- End of transaction.atomic() ---

        # 7. Clear driver's active trip in Redis (if assigned)
        if driver_id:
            try:
                from servers.redis_client import clear_driver_active_trip
                clear_driver_active_trip(driver_id)
            except Exception:
                logger.exception(
                    'clear_driver_active_trip failed for driver=%s', driver_id
                )

        # 8. Invalidate trip cache in Redis
        try:
            from servers.redis_client import invalidate_trip
            invalidate_trip(trip.id)

            # Candidate drivers were left holding a live request card by this
            # path: it cleared neither the offer set nor the cards, so a
            # cancelled trip stayed on screen until it timed out and the
            # driver tapped a dead ride.
            from servers.ride.dispatch import dismiss_outstanding_offers
            dismiss_outstanding_offers(trip.id, reason='rider_cancelled')
        except Exception:
            logger.exception('invalidate_trip failed for trip=%s', trip.id)

        # 9. Notify driver if assigned (push + in-app notification)
        if driver_id:
            try:
                from servers.notifications.i18n_copy import language_of, localize, text
                driver_user = trip.driver_id.user_id
                in_app_title, in_app_msg = ride_copy(
                    'driver_notified_in_app', driver_user, ref=refs.trip_ref(trip))
                push_title, push_msg = ride_copy(
                    'driver_notified_push', driver_user, ref=refs.trip_ref(trip))
                Notification.objects.create(
                    user_id=driver_user,
                    title=in_app_title,
                    message=(
                        in_app_msg
                        + (text('reason.suffix', language_of(driver_user),
                                reason=localize(reason.replace('_', ' '), language_of(driver_user)))
                           if reason else '')
                    ),
                    notif_type='ride_event',
                    trip=trip,
                )
            except Exception as exc:
                logger.warning('Driver cancel notification failed: %s', exc)

            try:
                send_push_notification(
                    driver_user,
                    push_title,
                    push_msg,
                    {'trip_id': str(trip.id), 'type': 'ride_cancelled'},
                )
            except Exception as exc:
                logger.warning('Driver cancel push failed: %s', exc)

        # 10. Build response
        response_data = {
            'trip_id': trip.id,
            'status': 'cancelled',
            'cancelled_at': trip.cancelled_at.isoformat(),
        }
        if refund_result.get('refunded'):
            response_data['refund'] = {
                'amount': str(refund_result['amount']),
                'status': 'initiated',
            }
        # Additive (MVAG 2025): the cancellation fee now due on the next ride, or None.
        response_data['cancellation_fee'] = (
            {'amount': str(cancel_penalty.amount), 'currency': cancel_penalty.currency,
             'note': 'Added to your next ride.'} if cancel_penalty is not None else None)

        return success_response(response_data, status.HTTP_200_OK)

    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found.',
            field='trip_id',
            issue=f'No trip with id={trip_id}',
            status=status.HTTP_404_NOT_FOUND,
        )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_active_trip(request):
    """
    Get the user's active trip for state recovery.
    Returns the current active trip (not completed/cancelled) if any.

    Used by Flutter app on launch to determine what screen to display.
    Returns 404 if no active trip exists.
    """
    # Active trips are those not completed and not cancelled
    active_statuses = ['requested','accepted', 'reached', 'in_progress']
    if request.user.role=='rider':
        trip = Trip.objects.filter(
            user_id=request.user,
            status_id__status_code__in=active_statuses
        ).select_related(
            'status_id', 'driver_id', 'driver_id__user_id',
            'vehicle_id', 'vehicle_id__vehicle_type_id'
        ).order_by('-requested_at').first()
    else:
        trip= Trip.objects.filter(
            driver_id__user_id=request.user,
            status_id__status_code__in=active_statuses
        ).select_related(
            'status_id', 'user_id', 'vehicle_id', 'vehicle_id__vehicle_type_id', 'zone'
        ).order_by('-requested_at').first()

    # If no active trip, check for recently completed (within 1 hour)
    # This handles the case where app was killed after trip completion
    if not trip:
        from django.utils import timezone
        from datetime import timedelta

        one_hour_ago = timezone.now() - timedelta(hours=1)
        
        if request.user.role == 'rider':
            trip = Trip.objects.filter(
                user_id=request.user,
                status_id__status_code='completed',
                completed_at__gte=one_hour_ago
            ).select_related(
                'status_id', 'driver_id', 'driver_id__user_id', 'vehicle_id', 'vehicle_id__vehicle_type_id', 'zone'
            ).order_by('-completed_at').first()
        else:
            trip = Trip.objects.filter(
                driver_id__user_id=request.user,
                status_id__status_code='completed',
                completed_at__gte=one_hour_ago
            ).select_related(
                'status_id', 'user_id', 'vehicle_id', 'vehicle_id__vehicle_type_id', 'zone'
            ).order_by('-completed_at').first()

    if not trip:
        return error_response(
            code='NO_ACTIVE_TRIP',
            message='No active trip found',
            field='trip',
            issue="No active trip found",
            status=status.HTTP_404_NOT_FOUND
        )

    serializer = TripDetailSerializer(trip, context={'request': request})
    data = dict(serializer.data)
    # A trip completed in the last hour comes back for receipt and cash-collection
    # recovery, not as a live trip (driver saw trip 138 named "active", 2026-11-06).
    data['is_active'] = trip.status_id.status_code in active_statuses
    data['recovery'] = None if data['is_active'] else 'recently_completed'
    return success_response(data, status.HTTP_200_OK)

from servers.redis_client import check_maps_rate_limit, get_cached_map_data, cache_map_data
from servers.ride.maps_utils import (
    google_places_autocomplete, google_directions, google_place_details,
    google_geocode,
    MapsFailure, NOT_CONFIGURED, QUOTA_EXCEEDED, PERMISSION_DENIED,
)


AUTOCOMPLETE_CACHE_TTL_SECONDS = 3600


def _maps_error_response():
    """Turn the adapter's failure reason into an answer that explains itself.

    The CODE stays `API_ERROR` in every case on purpose: the website and both
    apps already treat that code as "maps is unavailable, say so and do not
    invent places", and changing it would silently break that handling. What
    changes is the message -- an unconfigured deployment, an exhausted quota
    and a rejected key used to be indistinguishable, so the most common
    situation in QA (no key at all) read as an outage.
    """
    reason = MapsFailure.reason()
    if reason == NOT_CONFIGURED:
        message = ('Maps is not configured on this deployment. Destination '
                   'search is unavailable until a provider key is set.')
        issue = 'GOOGLE_MAPS_API_KEY is not set'
    elif reason == QUOTA_EXCEEDED:
        message = ('The maps provider has refused further requests for now '
                   '(quota exceeded). Try again later.')
        issue = 'provider quota exceeded'
    elif reason == PERMISSION_DENIED:
        message = ('The maps provider rejected this request. The key may be '
                   'invalid, or this API may not be enabled for the project.')
        issue = 'provider rejected the credentials or the API is not enabled'
    else:
        message = 'Failed to fetch data from Maps API'
        issue = 'Upstream service error'

    return error_response(
        code='API_ERROR',
        message=message,
        field='api',
        issue=issue,
        status=status.HTTP_502_BAD_GATEWAY,
    )

def operating_countries():
    """The countries with an active service zone (14 Nov: IN and US), sorted."""
    from servers.pricing.models import ServiceZone

    return sorted({str(c).upper() for c in ServiceZone.objects.filter(is_active=True)
                   .exclude(country='').values_list('country', flat=True) if c})


def _country_centre(country):
    """`"lat,lng"` of a country's first active city zone (its launch city), or None."""
    from servers.pricing.models import ServiceZone
    from servers.ride.maps_utils import zone_bounds

    zones = ServiceZone.objects.filter(is_active=True, country=country).order_by('id')
    for zone in sorted(zones, key=lambda z: z.zone_type != 'city'):
        box = zone_bounds(zone.polygon_geojson)
        if box:
            south, west, north, east = box
            return f'{(south + north) / 2:.5f},{(west + east) / 2:.5f}'
    return None


def _search_city(location):
    """The active city zone containing `location` ("lat,lng"), else its state zone, else None."""
    from servers.pricing.services import zones_containing_point
    try:
        lat, lng = (float(x) for x in str(location).split(','))
    except ValueError:
        return None
    zones = list(zones_containing_point(lat, lng))
    for kind in ('city', 'state'):
        for zone in zones:
            if zone.zone_type == kind:
                return zone
    return None


def _search_bias(request, countries):
    """Where to rank suggestions from, with no location (14 Nov, owner): the country chosen in
    the header (`market`), else the signed-in account's market (its phone number's country)."""
    chosen = str(request.data.get('market') or '').strip().upper()
    if chosen in countries:
        return _country_centre(chosen), chosen
    user = request.user
    if getattr(user, 'is_authenticated', False):
        from base.countries import country_of_phone

        found = country_of_phone(getattr(user, 'phone_number', None))
        if found is not None and found.code in countries:
            return _country_centre(found.code), found.code
    return None, ''


# Place SEARCH is open to guests so the public homepage can offer a real
# pickup and destination before asking anyone to sign in. It looks a place
# up and nothing else. Ride operations below stay authenticated.
@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([GuestMapsThrottle, GuestMapsGlobalThrottle])
def proxy_geocode(request):
    """
    Proxy for Google Places Autocomplete/Geocode.
    Expected data: {"input": "search string", "location": "lat,lng" (optional)}
    """
    user_id = request.user.id
    if not check_maps_rate_limit(user_id, limit=300, period=3600, kind='search'):
        return error_response(
            code='RATE_LIMIT_EXCEEDED',
            message='You have exceeded your API rate limit',
            field='api',
            issue='Too many requests to maps proxy',
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )

    search_text = request.data.get('input')
    location = request.data.get('location')
    # `zone`: a service-zone code. Suggestions are then RESTRICTED to that zone's
    # area and country, so "for" typed in Hyderabad cannot offer Vijayawada (2026-11-06).
    zone_code = str(request.data.get('zone') or '').strip()
    bounds = country = None
    if zone_code:
        from servers.pricing.models import ServiceZone
        from servers.ride.maps_utils import zone_bounds
        zone = ServiceZone.objects.filter(code=zone_code, is_active=True).first()
        if zone is not None:
            bounds = zone_bounds(zone.polygon_geojson)
            country = zone.country

    # The rider's own city (owner, 24 Dec, round 14): when the caller's location sits inside an
    # active city (else state) zone, suggestions are RESTRICTED to it, so "Inorbit Mall" typed in
    # Hyderabad cannot offer Malad, Mumbai and Boise cannot offer other states. This replaces
    # the 14 Nov "every country from anywhere" rule for searches that carry a location; with no
    # location, or outside every zone, the multi-country search below still applies.
    if not bounds and location:
        zone = _search_city(location)
        if zone is not None:
            from servers.ride.maps_utils import zone_bounds
            bounds = zone_bounds(zone.polygon_geojson)
            if bounds:
                country, zone_code = zone.country, zone.code

    if not search_text:
        return error_response(
            code='MISSING_FIELDS',
            message='input field is required',
            field='input',
            issue='Search text not provided',
            status=status.HTTP_400_BAD_REQUEST
        )

    # The pickup point decides the market (owner, 14 Nov). With no zone, suggestions come from
    # EVERY operating country (IN, US), ranked nearest the visitor: their location, else the
    # country chosen in the header, else their account's market. "Boise State University"
    # typed by an India visitor in Hyderabad still finds Boise.
    if not bounds:
        countries = operating_countries()
        country = countries or None
        if not location:
            location, chosen = _search_bias(request, countries)
            zone_code = f'near-{chosen}' if chosen else ''
        else:
            zone_code = ''
        if countries:
            zone_code = f"{zone_code}:{'-'.join(countries)}"

    # v2: entries cached before predictions carried `structured_formatting`
    # would serve blank rows for 30 days.
    # v3: v2 entries were cached for 30 days; the 1 h cap (M4) applies only to new keys.
    cache_key = (f"maps:geocode:v3:{search_text.lower().strip()}:{location or ''}"
                 f"{':' + zone_code if (bounds or country) and zone_code else ''}")
    cached_data = get_cached_map_data(cache_key)
    if cached_data:
        return success_response(cached_data, status.HTTP_200_OK)

    session_token = request.query_params.get('session_token') or request.data.get('session_token')
    result = google_places_autocomplete(
        search_text, location=location, session_token=session_token,
        bounds=bounds, country=country)
    if result is None:
        return _maps_error_response()

    # Short TTL: predictions go stale, and the key ignores the session token.
    cache_map_data(cache_key, result, ttl_seconds=AUTOCOMPLETE_CACHE_TTL_SECONDS)
    return success_response(result, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def proxy_reverse_geocode(request):
    """Proxy for reverse geocoding (coordinates -> address).

    Expected: {"lat": float, "lng": float}

    The app calls this when the user drags the pickup pin. It used to hit
    Google's geocode endpoint directly with the bundled API key.
    """
    user_id = request.user.id
    if not check_maps_rate_limit(user_id, limit=200, period=3600, kind='reverse'):
        return error_response(
            code='RATE_LIMIT_EXCEEDED',
            message='You have exceeded your API rate limit',
            field='api',
            issue='Too many requests to maps proxy',
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )

    try:
        lat = round(float(request.data.get('lat')), 5)
        lng = round(float(request.data.get('lng')), 5)
    except (TypeError, ValueError):
        return error_response(
            code='MISSING_FIELDS',
            message='lat and lng are required and must be numbers',
            field='lat,lng',
            issue='Invalid or missing coordinates',
            status=status.HTTP_400_BAD_REQUEST
        )

    # ~1.1m precision at 5dp; plenty of cache reuse when a pin is nudged.
    from servers.ride.maps_utils import consensus_first

    cache_key = f"maps:revgeo:{lat},{lng}"
    cached_data = get_cached_map_data(cache_key)
    if cached_data:
        return success_response(consensus_first(cached_data), status.HTTP_200_OK)

    result = google_geocode(latlng=f'{lat},{lng}')
    if result is None:
        return _maps_error_response()

    cache_map_data(cache_key, result, ttl_seconds=7*24*60*60)
    return success_response(consensus_first(result), status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def booking_options(request):
    """GET /ride/booking-options/?lat=&lng= (11 Nov, rider QA fixes).

    For the choose screen: how the rider can pay at this pickup (and the default, the last method
    used), the city's driver search time, and whether the mobile still has to be verified before
    booking. Minutes to a driver per class come with each fare quote (`pickup_eta_min`).
    """
    from servers.ride import rider_booking as rb
    try:
        lat = float(request.query_params.get('lat'))
        lng = float(request.query_params.get('lng'))
    except (TypeError, ValueError):
        return error_response(code='MISSING_FIELDS', message='lat and lng are required numbers',
                              field='lat,lng', issue='Invalid coordinates',
                              status=status.HTTP_400_BAD_REQUEST)
    from servers.pricing.services import find_zone_for_point
    zone = find_zone_for_point(lat, lng)
    return success_response({
        'payment': rb.payment_options(request.user, lat, lng),
        'search_timeout_seconds': rb.search_timeout_seconds(zone),
        'phone_required': rb.phone_required(request.user),
    }, status.HTTP_200_OK)


# Open to guests for the same reason as `proxy_geocode`: resolving the
# suggestion a visitor picked into coordinates is part of searching, and
# without it the homepage could only hand over free text.
@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([GuestMapsThrottle, GuestMapsGlobalThrottle])
def proxy_place_details(request):
    """Proxy for Google Place Details.

    Expected: {"place_id": str, "session_token": str (optional)}

    Pairs with /maps/geocode so the mobile app can go from a search
    suggestion to coordinates without ever holding the Maps API key. The
    key previously shipped inside the app bundle, extractable by anyone
    who downloaded the APK, and was billable to us until rotated.
    """
    user_id = request.user.id
    if not check_maps_rate_limit(user_id, limit=200, period=3600, kind='details'):
        return error_response(
            code='RATE_LIMIT_EXCEEDED',
            message='You have exceeded your API rate limit',
            field='api',
            issue='Too many requests to maps proxy',
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )

    place_id = request.data.get('place_id')
    session_token = request.query_params.get('session_token') or request.data.get('session_token')

    if not place_id:
        return error_response(
            code='MISSING_FIELDS',
            message='place_id is required',
            field='place_id',
            issue='place_id not provided',
            status=status.HTTP_400_BAD_REQUEST
        )

    cache_key = f"maps:place_details:{place_id}"
    cached_data = get_cached_map_data(cache_key)
    if cached_data:
        return success_response(cached_data, status.HTTP_200_OK)

    result = google_place_details(place_id, session_token=session_token)
    if result is None:
        return _maps_error_response()

    # A place's coordinates don't move. Cache for 30 days like geocode.
    cache_map_data(cache_key, result, ttl_seconds=30*24*60*60)
    return success_response(result, status.HTTP_200_OK)


# The ROUTE LINE is part of the same picture as the markers, and a guest
# already has the markers.
#
# This was `IsAuthenticated` while place search and place details had
# already been opened to guests, so a visitor who had not signed in saw the
# map, their pickup and their drop -- and no road drawn between them, plus a
# 401 on the console of every booking page. Two halves of one picture
# disagreeing about who may see it.
#
# Capped on its own budget rather than sharing the place-search one: a route
# is the more expensive call, and a visitor who has spent their search
# budget should still see the trip they have already built. The result is
# cached for five minutes server-side, so panning the map buys nothing.
@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([GuestRouteThrottle, GuestRouteGlobalThrottle])
def proxy_directions(request):
    """
    Proxy for Google Directions.
    Expected data: {
        "origin_lat": float, "origin_lng": float,
        "dest_lat": float, "dest_lng": float
    }
    """
    # Anonymous callers have no id to key the per-user counter on; the two
    # throttle classes above are what bounds them. A signed-in rider keeps
    # the existing per-user cap as well.
    user_id = getattr(request.user, 'id', None)
    if user_id is not None and not check_maps_rate_limit(
        user_id, limit=200, period=3600, kind='directions'
    ):
        return error_response(
            code='RATE_LIMIT_EXCEEDED',
            message='You have exceeded your API rate limit',
            field='api',
            issue='Too many requests to maps proxy',
            status=status.HTTP_429_TOO_MANY_REQUESTS
        )

    origin_lat = request.data.get('origin_lat')
    origin_lng = request.data.get('origin_lng')
    dest_lat = request.data.get('dest_lat')
    dest_lng = request.data.get('dest_lng')

    if not all([origin_lat, origin_lng, dest_lat, dest_lng]):
        return error_response(
            code='MISSING_FIELDS',
            message='origin and destination coordinates are required',
            field='coordinates',
            issue='Missing lat/lng fields',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Round to 4 decimal places for caching (~11m precision)
    try:
        origin_lat = round(float(origin_lat), 4)
        origin_lng = round(float(origin_lng), 4)
        dest_lat = round(float(dest_lat), 4)
        dest_lng = round(float(dest_lng), 4)
    except (ValueError, TypeError):
        return error_response(
            code='INVALID_TYPE',
            message='Coordinates must be numbers',
            field='coordinates',
            issue='Invalid type',
            status=status.HTTP_400_BAD_REQUEST
        )

    from servers.ride.route_cache import get_route

    route, _ = get_route(origin_lat, origin_lng, dest_lat, dest_lng)
    if route is None:
        return _maps_error_response()

    return success_response({'status': 'OK', 'routes': [route['route']]}, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def trip_eta(request, trip_id):
    """GET /ride/trip/<id>/eta/: the current arrival estimate (servers/ride/eta.py).

    For the rider and the assigned driver only. `eta` is null when there is no
    honest estimate (no live driver position, or the trip is not active); the
    screens then hide the line. The live channel pushes the same payload every
    15 seconds as `trip_eta_update`.
    """
    from . import eta as eta_mod

    trip = Trip.objects.select_related('status_id', 'zone', 'driver_id').filter(pk=trip_id).first()
    is_driver = bool(trip and trip.driver_id and trip.driver_id.user_id_id == request.user.id)
    if trip is None or not (trip.user_id_id == request.user.id or is_driver):
        return error_response(code='NOT_FOUND', message='Trip not found', field='trip_id',
                              issue=f'No trip with id {trip_id}', status=status.HTTP_404_NOT_FOUND)
    return success_response({'trip_id': trip.id, 'eta': eta_mod.compute(trip)}, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([GuestMapsThrottle, GuestMapsGlobalThrottle])
def maps_client_meter(request):
    """POST /ride/maps/meter/ {sku: 'dynamic_maps', surface, trip_id?}: a client tells the meter it
    loaded a billed Google map (the web's Maps JS), so the console counts every surface (9 Nov).
    Only client-billed SKUs are accepted; the server counts its own calls itself."""
    from servers.ride import maps_meter

    sku = str(request.data.get('sku') or '')
    surface = str(request.data.get('surface') or request.headers.get('X-SG-Surface') or '')
    if sku not in maps_meter.CLIENT_SKUS or surface not in maps_meter.SURFACES:
        return error_response(code='INVALID_VALUE', message='Unknown SKU or surface.', field='sku',
                              issue=sku, status=status.HTTP_400_BAD_REQUEST)
    try:
        trip_id = int(request.data.get('trip_id') or 0)
    except (TypeError, ValueError):
        trip_id = 0
    maps_meter.record(sku, surface=surface, trip_id=trip_id or None)
    return success_response({'counted': True}, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def rider_cancel_preview(request, trip_id):
    """GET /ride/trip/<id>/cancel-preview/  What cancelling now costs the rider (9 Nov): free (and
    until when), or the fee. The rider's own trip only."""
    from .cancellation_penalty import preview

    trip = Trip.objects.select_related('zone').filter(pk=trip_id, user_id=request.user).first()
    if trip is None:
        return error_response(code='NOT_FOUND', message='Trip not found.', field='trip_id',
                              issue=f'No trip with id={trip_id}', status=status.HTTP_404_NOT_FOUND)
    return success_response(preview(trip), status.HTTP_200_OK)
