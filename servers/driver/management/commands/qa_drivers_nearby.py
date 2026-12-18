"""QA only: put existing QA test drivers with an Auto or Mini vehicle online near a point, for a
few minutes, so the rider fare options show drivers nearby (store screenshots).

Writes Redis presence only (the geo index and a heartbeat that expires after --minutes). No database
row is created or changed, no money or driver status is touched, and nothing is invented: only
approved drivers on the QA test domain whose ACTIVE vehicle is an Auto or a Mini are used. Prints
ids, classes and counts only; never a name, phone or email. Fails closed outside QA.

    manage.py qa_drivers_nearby --lat 17.4435 --lng 78.3772 --minutes 10
    manage.py qa_drivers_nearby --clear        # take them offline now
"""
import math

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

TEST_DOMAIN = '@saaradhigo.test'
CLASSES = ('auto', 'mini')
MAX_MINUTES = 30
#: Every driver this tool put online, so --clear takes exactly those offline.
PLACED_KEY = 'qa:drivers_nearby:placed'
#: Ring around the point, metres: close enough to sit inside any pickup radius.
BASE_RADIUS_M = 200
RING_STEP_M = 120


def _offset(lat, lng, metres, bearing_deg):
    d_lat = metres * math.cos(math.radians(bearing_deg)) / 111_320
    d_lng = metres * math.sin(math.radians(bearing_deg)) / (111_320 * math.cos(math.radians(lat)))
    return lat + d_lat, lng + d_lng


class Command(BaseCommand):
    help = 'QA: put QA test drivers (Auto and Mini) online near a point for N minutes.'

    def add_arguments(self, parser):
        parser.add_argument('--lat', type=float, help='latitude, e.g. 17.4435 (Hyderabad)')
        parser.add_argument('--lng', type=float, help='longitude, e.g. 78.3772 (Hyderabad)')
        parser.add_argument('--minutes', type=int, default=10, help=f'1-{MAX_MINUTES}')
        parser.add_argument('--per-class', type=int, default=2, help='drivers per class, 1-5')
        parser.add_argument('--clear', action='store_true', help='take the test drivers offline now')

    def handle(self, *args, lat=None, lng=None, minutes=10, per_class=2, clear=False, **opts):
        if settings.IS_PRODUCTION or (settings.ENVIRONMENT or '').strip().lower() != 'qa':
            raise CommandError('QA only.')
        from servers import redis_client as rc

        if rc.redis_client is None:
            raise CommandError('Redis is not available.')
        if clear:
            ids = sorted(int(i) for i in rc.redis_client.smembers(PLACED_KEY) or [])
            for driver_id in ids:
                rc.remove_driver(driver_id)
            rc.redis_client.delete(PLACED_KEY)
            self.stdout.write(f'qa_drivers_nearby: cleared {len(ids)} driver(s)')
            return
        drivers = self._drivers(max(1, min(int(per_class), 5)))
        ours = {int(i) for i in rc.redis_client.smembers(PLACED_KEY) or []}
        if lat is None or lng is None:
            raise CommandError('--lat and --lng are required.')
        ok, error = rc._validate_coordinates(lng, lat)
        if not ok:
            raise CommandError(error)
        ttl = max(1, min(int(minutes), MAX_MINUTES)) * 60

        placed = {c: 0 for c in CLASSES}
        for i, (driver, vtype) in enumerate(drivers):
            if driver.id not in ours and rc.redis_client.exists(f'{rc.HEARTBEAT_PREFIX}{driver.id}'):
                # A tester's emulator, say: never move or expire a live driver.
                self.stdout.write(f'driver {driver.id} class={vtype} skipped (already online)')
                continue
            if self._busy(rc, driver.id):
                self.stdout.write(f'driver {driver.id} class={vtype} skipped (on a trip)')
                continue
            d_lat, d_lng = _offset(lat, lng, BASE_RADIUS_M + RING_STEP_M * (i // 4), (i * 90 + 45) % 360)
            rc.redis_client.geoadd(rc.geo_key_for(vtype), [d_lng, d_lat, f'driver:{driver.id}:{vtype}'])
            # The geo entry counts only while this heartbeat lives, so it is also the expiry.
            rc.redis_client.setex(f'{rc.HEARTBEAT_PREFIX}{driver.id}', ttl, '1')
            rc.redis_client.setex(f'{rc.VEHICLE_TYPE_PREFIX}{driver.id}', rc.VEHICLE_TYPE_TTL_SECONDS, vtype)
            rc.redis_client.sadd(PLACED_KEY, driver.id)
            rc.redis_client.expire(PLACED_KEY, ttl)
            placed[vtype] += 1
            self.stdout.write(f'driver {driver.id} class={vtype} online for {ttl // 60} min')
        summary = ', '.join(f'{c}={n}' for c, n in placed.items())
        self.stdout.write(f'qa_drivers_nearby: placed {summary}; offline in {ttl // 60} min')
        for c, n in placed.items():
            if n == 0:
                self.stdout.write(f'qa_drivers_nearby: no QA driver has an active {c} vehicle')

    @staticmethod
    def _busy(rc, driver_id):
        try:
            return bool(rc.get_driver_active_trip(driver_id))
        except rc.DriverTripStateUnavailable:
            return True

    @staticmethod
    def _drivers(per_class):
        """`[(driver, class)]`, at most `per_class` of each class, lowest ids first."""
        from servers.driver.models import Driver

        qs = (Driver.objects
              .filter(user_id__email__iendswith=TEST_DOMAIN, user_id__is_staff=False,
                      user_id__is_superuser=False, approved=True,
                      active_vehicle__vehicle_type_id__type__in=CLASSES)
              .exclude(status='blocked')
              .select_related('active_vehicle__vehicle_type_id').order_by('id'))
        picked, count = [], {c: 0 for c in CLASSES}
        for d in qs:
            vtype = d.active_vehicle.vehicle_type_id.type.strip().lower()
            if count[vtype] < per_class:
                count[vtype] += 1
                picked.append((d, vtype))
        return picked
