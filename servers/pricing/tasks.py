"""Pricing background work. Thin adapters only; the logic lives alongside.

Nothing in this module charges anybody. The fare shadow observes completed trips
and writes to `TripFareShadow`, which no payment, wallet, commission or
settlement path reads.
"""

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(
    name='pricing.fare_shadow_sweep',
    bind=True,
    max_retries=1,
    default_retry_delay=300,
    acks_late=True,
)
def fare_shadow_sweep(self):
    """Observe recently completed trips that have measured actuals.

    A sweep rather than a completion hook: the actuals land on a delay, and a
    sweep also catches trips whose trail arrived late. Bounded per run, and a
    no-op while FARE_SHADOW_ENABLED is False.

    Idempotent -- one observation per trip is enforced by the one-to-one column,
    so redelivery cannot double-count a trip in the analysis.
    """
    from servers.pricing.fare_shadow import sweep_shadow

    result = sweep_shadow()
    return {k: v for k, v in result.items() if k != 'by_status'} | {
        'by_status': result.get('by_status', {}),
    }


@shared_task(name='pricing.charge_driver_fees', max_retries=0)
def charge_driver_fees():
    """Hourly: each driver's platform fee for the local day just ended (idempotent per driver and
    day). Only trips booked under a non-commission fee plan are counted."""
    from servers.pricing.fee_plans import charge_yesterday

    return charge_yesterday()


@shared_task(name='pricing.check_route_tolls', max_retries=0, rate_limit='30/m')
def check_route_tolls(zone_id, pickup, drop):
    """One Google toll cross-check for a quoted route (queued at most once per route per 24 h)."""
    from servers.pricing.models import ServiceZone
    from servers.pricing.toll_check import check_route

    zone = ServiceZone.objects.filter(id=zone_id).first()
    return check_route(zone, tuple(pickup), tuple(drop)) if zone is not None else None


@shared_task(name='pricing.trip_extras_alerts', max_retries=0)
def trip_extras_alerts():
    """Hourly (30 Nov): toll claims waiting over 24 h, and tolls drivers claim that the fares miss."""
    from servers.pricing.trip_extras_alerts import evaluate_trip_extras_alerts

    return evaluate_trip_extras_alerts()


@shared_task(name='pricing.toll_sample_nightly', max_retries=0)
def toll_sample_nightly():
    """The most common routes checked against Google: finds tolls missing from the catalogue."""
    from servers.pricing.toll_check import nightly_sample

    found = nightly_sample()
    logger.info('toll_sample_nightly', extra={'event': 'toll_sample_nightly',
                                              'checked': {c: len(v) for c, v in found.items()}})
    return {c: [f['status'] for f in v] for c, v in found.items()}
