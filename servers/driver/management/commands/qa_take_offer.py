"""QA only: a QA test driver accepts one requested trip, through the same accept code a driver's
phone uses, so the phones that were offered the ride see it taken by another driver.

The Play testers have one driver per country, so "another driver took it" cannot be shown on two
real phones in one market. This stands in for the second driver: it picks an approved test driver
(never a Play tester, qa.driver1, staff or a blocked driver) whose active vehicle matches the trip,
and calls the trip socket's own `_accept_trip`, which locks the trip, assigns the driver and
dismisses every other offer (`dismiss_outstanding_offers`: the `trip_taken` frame and the
`offer_closed` push). Cancel the trip afterwards from the console (an operator cancel, no fee).
Prints ids and counts only; fails closed outside QA.

    manage.py qa_take_offer --trip 1234
    manage.py qa_take_offer --next-for-rider 334 --wait 240 --after 6

The second form is for phones: an offer lives 20 s, far less than a workflow takes to start. It
waits (up to --wait seconds) for the rider's next requested trip, lets the offer ring for --after
seconds, then takes it.
"""
import time
from types import SimpleNamespace

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from servers.driver.management.commands.qa_drivers_nearby import RESERVED_EMAIL, TEST_DOMAIN, TESTER_PREFIX


def stand_in_driver(trip):
    """An approved QA test driver, free now, whose active vehicle is the trip's vehicle type."""
    from servers.driver.models import Driver
    from servers.driver.qa_eligibility import may_operate
    from servers.ride.models import driver_active_trip_ids

    candidates = (Driver.objects.filter(user_id__email__iendswith=TEST_DOMAIN, user_id__is_staff=False,
                                        active_vehicle__isnull=False)
                  .exclude(status='blocked').exclude(user_id__email__iexact=RESERVED_EMAIL)
                  .exclude(user_id__email__istartswith=TESTER_PREFIX)
                  .select_related('user_id', 'active_vehicle').order_by('id'))
    if trip.requested_vehicle_type_id:
        candidates = candidates.filter(active_vehicle__vehicle_type_id=trip.requested_vehicle_type_id)
    for driver in candidates:
        if may_operate(driver) and not driver_active_trip_ids(driver, exclude_trip_id=trip.id):
            return driver
    return None


class Command(BaseCommand):
    help = 'QA only: a QA test driver accepts a requested trip (the phones see it taken).'

    def add_arguments(self, parser):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument('--trip', type=int)
        target.add_argument('--next-for-rider', type=int, dest='rider_user')
        parser.add_argument('--wait', type=int, default=240)
        parser.add_argument('--after', type=int, default=6)

    def handle(self, *args, trip=None, rider_user=None, wait=240, after=6, **opts):
        if settings.IS_PRODUCTION or (settings.ENVIRONMENT or '').strip().lower() != 'qa':
            raise CommandError('QA only.')
        from servers.consumers import TripStatusConsumer
        from servers.ride.models import Trip

        if rider_user is not None:
            trip = self._next_trip(rider_user, min(max(wait, 1), 600), min(max(after, 0), 15))
        try:
            row = Trip.objects.get(pk=trip)
        except Trip.DoesNotExist:
            raise CommandError(f'No trip {trip}.')
        status = row.status_id.status_code if row.status_id else None
        if row.driver_id_id or status not in (None, 'requested'):
            raise CommandError(f'Trip {trip} is not waiting for a driver ({status}).')
        driver = stand_in_driver(row)
        if driver is None:
            raise CommandError('No free approved QA test driver with this vehicle type.')

        # The socket's own accept, unwrapped from database_sync_to_async: same locks and checks.
        # (Through the class, the attribute is a partial of the async wrapper; the dict holds the wrapper.)
        accept = TripStatusConsumer.__dict__['_accept_trip'].func
        result = accept(SimpleNamespace(trip_id=row.id, user=driver.user_id))
        losers = result.get('notify_losers') or []
        self.stdout.write(f'qa_take_offer: trip {row.id} driver {driver.id} '
                          f'accepted {bool(result.get("success"))} other offers closed {len(losers)}')
        if not result.get('success'):
            raise CommandError('The accept was refused.')

    def _next_trip(self, rider_user, wait, after):
        """The id of the rider's next trip requested from now on, once it has rung for `after` s."""
        from django.utils import timezone

        from servers.ride.models import Trip

        since = timezone.now()
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            row = (Trip.objects.filter(user_id_id=rider_user, requested_at__gte=since, driver_id__isnull=True)
                   .order_by('-id').values_list('id', flat=True).first())
            if row:
                self.stdout.write(f'qa_take_offer: trip {row} requested; taking it in {after} s')
                time.sleep(after)
                return row
            time.sleep(1)
        raise CommandError(f'No new trip from rider {rider_user} in {wait} s.')
