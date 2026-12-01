"""One distance and one duration per trip, shown the same everywhere (review 1 Dec).

Before this, the same airport trip read 33.5 km / 39 min on the drop screen, "0.0 km · 2m" in
the driver's trips list, "0 min" on the rider's arrival screen and 4.39 km on the receipt PDF:
each screen picked its own field. Every screen, the receipt and the console now read
`figures(trip)`.

The rule:

* The recorded figures (GPS-summed distance, `started_at` → `completed_at` time) are used when
  they are plausible: both within ±25% of the planned route's values, and the trail has no gap
  longer than 2 minutes (including from the start and to the drop).
* Otherwise the planned route's values are shown and the trip is marked
  `distance_estimated`, which the console shows ops.
* 0 is never shown: a missing or zero figure falls back to the plan, and with no plan at all
  the figure is None and the screen leaves it out.

The decision is taken once, when the recorded figures are computed (3 minutes after the drop,
once the trail has been drained; `actual_metrics.record_actuals`), and stored on the trip, so
every later read agrees. Until then the plan is shown. Fares are unaffected: nothing here is a
billing input.
"""

from decimal import ROUND_HALF_UP, Decimal

PLAUSIBLE_RATIO = Decimal('0.25')
MAX_GAP_SECONDS = 120.0


def _two(value):
    return Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def planned(trip):
    """(km, minutes) of the planned route, else the booking estimate; None where unknown."""
    km = minutes = None
    if getattr(trip, 'planned_route_distance_m', None):
        km = _two(trip.planned_route_distance_m / 1000.0)
    elif trip.estimated_distance_km:
        km = _two(trip.estimated_distance_km)
    if getattr(trip, 'planned_route_duration_s', None):
        minutes = _two(trip.planned_route_duration_s / 60.0)
    elif trip.estimated_duration_min:
        minutes = _two(trip.estimated_duration_min)
    return km, minutes


def _near(value, plan):
    if value is None or plan is None or plan <= 0:
        return plan is None and value is not None and value > 0
    return abs(Decimal(value) - plan) <= plan * PLAUSIBLE_RATIO


def trail_gap_seconds(trip, points):
    """The longest silence in the journey, counting the start and the drop as edges."""
    start, end = trip.started_at, trip.completed_at
    if not points or start is None or end is None:
        return None
    stamps = [start] + [p.recorded_at for p in points] + [end]
    return max((b - a).total_seconds() for a, b in zip(stamps, stamps[1:], strict=False))


def decide(trip, recorded_km, recorded_min, gap_seconds):
    """(km, minutes, estimated) by the rule above. Pure, for tests."""
    plan_km, plan_min = planned(trip)
    plausible = (
        recorded_km is not None and recorded_km > 0
        and recorded_min is not None and recorded_min > 0
        and gap_seconds is not None and gap_seconds <= MAX_GAP_SECONDS
        and _near(recorded_km, plan_km) and _near(recorded_min, plan_min)
    )
    if plausible:
        return _two(recorded_km), _two(recorded_min), False
    return plan_km, plan_min, True


def figures(trip):
    """{'distance_km', 'duration_min', 'distance_estimated'} for any screen.

    Decimals or None. `distance_estimated` is None until the trip's figures are decided.
    """
    if getattr(trip, 'distance_estimated', None) is not None:
        return {'distance_km': trip.trip_distance_km, 'duration_min': trip.trip_duration_min,
                'distance_estimated': trip.distance_estimated}
    plan_km, plan_min = planned(trip)
    # With no plan at all, a recorded figure above 0 is all there is (never 0).
    if plan_km is None and trip.actual_distance_km:
        plan_km = _two(trip.actual_distance_km)
    if plan_min is None and trip.actual_duration_min:
        plan_min = _two(trip.actual_duration_min)
    return {'distance_km': plan_km, 'duration_min': plan_min, 'distance_estimated': None}


def as_strings(trip):
    """`figures` as the API sends them: strings, None stays None."""
    f = figures(trip)
    s = lambda v: None if v is None else str(v)  # noqa: E731
    return {'distance_km': s(f['distance_km']), 'duration_min': s(f['duration_min']),
            'distance_estimated': f['distance_estimated']}


def record(trip, metrics, points):
    """Decide and store the trip's figures. Called by `record_actuals` after the drop."""
    gap = trail_gap_seconds(trip, points)
    km, minutes, estimated = decide(trip, metrics.get('distance_km'), metrics.get('duration_min'), gap)
    trip.trip_distance_km, trip.trip_duration_min, trip.distance_estimated = km, minutes, estimated
    trip.save(update_fields=['trip_distance_km', 'trip_duration_min', 'distance_estimated'])
    _forget_receipt_pdfs(trip)
    return {'distance_km': km, 'duration_min': minutes, 'estimated': estimated, 'gap_seconds': gap}


def _forget_receipt_pdfs(trip):
    """A receipt PDF made at the drop printed the plan; drop it so the next download rebuilds it
    with the decided figures (servers/ride/receipts.py refresh_receipt_pdf)."""
    for receipt in trip.receipts.exclude(pdf_file='').exclude(pdf_file__isnull=True):
        receipt.pdf_file.delete(save=True)
