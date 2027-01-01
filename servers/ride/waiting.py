"""Waiting at pickup (trip charges step 2, 27 Nov): the one rider-caused change to the locked total.

The waiting terms are locked with the fare (`FarePricing.waiting_terms`, only when `trip_extras` was on
at booking). At completion, whole minutes from the driver's arrival to the start past the free minutes
are charged at the locked rate per minute. It is the driver's earnings for that time: it goes into
`final_fare_minor`, so the driver fee or commission applies. India (inclusive GST): it is inside the
fare like the rest. US (additive tax): no tax is added to it, so the receipt and the settlement both
leave it out of the taxed amount (round 21). Tolls, airport
fees and permits never change after booking.
"""
import logging

logger = logging.getLogger(__name__)


def apply_waiting(trip):
    """Charge the waiting on `trip` (not saved: the caller saves the trip). Never raises."""
    try:
        from servers.pricing.trip_charges import waiting_charge
        from servers.ride.models import FarePricing

        if trip.waiting_minor is not None:
            return 0                                     # charged once
        terms = (FarePricing.objects.filter(trip_id=trip).order_by('-id')
                 .values_list('waiting_terms', flat=True).first())
        if not terms:
            return 0
        minutes, minor = waiting_charge(terms, trip.reached_at, trip.started_at, trip.currency or 'INR')
        trip.waiting_minutes, trip.waiting_minor = minutes, minor
        if minor:
            base = trip.final_fare_minor if trip.final_fare_minor is not None else (trip.estimated_fare_minor or 0)
            trip.final_fare_minor = int(base) + int(minor)
        return minor
    except Exception:  # noqa: BLE001 - completing a trip never fails on waiting
        logger.exception('waiting charge failed for trip %s', getattr(trip, 'pk', None))
        return 0


def waiting_view(trip, terms=None):
    """Round 20 (owner): what the rider app shows about waiting, or None when no waiting is charged.

    `charging_from` is the driver's arrival plus the free minutes (null until the driver arrives);
    `minutes` and `amount` are what was charged, once the trip completed. Money as strings."""
    from datetime import timedelta

    from base.money import from_minor
    from servers.pricing.fee_plans import _money
    from servers.ride.models import FarePricing

    if terms is None:
        terms = (FarePricing.objects.filter(trip_id=trip).order_by('-id')
                 .values_list('waiting_terms', flat=True).first())
    per = int((terms or {}).get('per_minute_minor') or 0)
    if not terms or per <= 0:
        return None
    currency = trip.currency or 'INR'
    free = int(terms.get('free_minutes') or 0)
    charged = trip.waiting_minor
    return {
        'free_minutes': free,
        'per_minute': str(from_minor(per, currency)),
        'per_minute_words': _money(per, currency),
        'currency': currency,
        'words': terms.get('words') or '',
        'charging_from': (trip.reached_at + timedelta(minutes=free)).isoformat() if trip.reached_at else None,
        'minutes': trip.waiting_minutes if charged is not None else None,
        'amount': str(from_minor(int(charged), currency)) if charged else None,
        'amount_words': _money(int(charged), currency) if charged else None,
    }


def schedule_started_notice(trip):
    """At the driver's arrival: queue the "waiting charge has started" push for when the free
    minutes end. Call after commit. Never raises (arrival never fails on a notice)."""
    try:
        view = waiting_view(trip)
        if view is None:
            return
        from servers.ride.tasks import notify_waiting_charge_started
        notify_waiting_charge_started.apply_async((trip.pk, trip.reached_at.isoformat()),
                                                  countdown=view['free_minutes'] * 60 + 5)
    except Exception:  # noqa: BLE001
        logger.exception('waiting notice not queued for trip %s', getattr(trip, 'pk', None))


def send_started_notice(trip_id, reached_iso):
    """The push, only if the rider is still keeping the driver waiting at that arrival."""
    from servers.notifications.direct.push import send_push_notification
    from servers.notifications.ride_copy import ride_copy
    from servers.ride.models import Trip

    trip = Trip.objects.select_related('status_id', 'user_id').filter(pk=trip_id).first()
    if (trip is None or trip.started_at is not None or trip.reached_at is None
            or trip.reached_at.isoformat() != reached_iso
            or getattr(trip.status_id, 'status_code', None) != 'reached'):
        return False
    view = waiting_view(trip)
    if view is None:
        return False
    title, body = ride_copy('waiting_charge_started', trip.user_id, free=view['free_minutes'],
                            rate=view['per_minute_words'])
    send_push_notification(trip.user_id, title, body,
                           {'trip_id': str(trip.id), 'type': 'waiting_charge_started',
                            'charging_from': view['charging_from']})
    return True
