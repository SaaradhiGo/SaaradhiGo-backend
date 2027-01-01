"""QA only: put existing QA test drivers with an Auto, Mini or Sedan vehicle online near a point, for a
few minutes, so the rider fare options show drivers nearby (store screenshots).

Writes Redis presence only (the geo index, the live-map position and a heartbeat that expire after --minutes). No database
row is created or changed, no money or driver status is touched, and nothing is invented: only
approved drivers on the QA test domain whose ACTIVE vehicle is an Auto, a Mini or a Sedan are used. Prints
ids, classes and counts only; never a name, phone or email. Fails closed outside QA.

    manage.py qa_drivers_nearby --lat 17.4435 --lng 78.3772 --minutes 10
    manage.py qa_drivers_nearby --clear        # take them offline now
    manage.py qa_drivers_nearby --ensure-vehicles [--lat ... --lng ...]

--ensure-vehicles (QA only) first makes sure `--per-class` (default 2) approved test drivers per
class (auto, mini, sedan) each have an ACTIVE, APPROVED vehicle of that class: a driver that already has
one is only approved if needed; otherwise a test driver with no active vehicle (never qa.driver1,
never a non-test, staff or blocked driver) gets an inactive vehicle of the class re-activated, or a
new one (TS09 plate; Bajaj RE auto, Maruti Suzuki Celerio mini). Safe to rerun: nothing changes
once the counts are met. If still short, it creates dedicated drivers qa.auto1/qa.auto2/qa.mini1/qa.mini2 (approved, KYC
approved, Hyderabad home city, unusable password, a non-routable inv- placeholder in place of a
phone number, so nothing can text or call them).
With no --lat/--lng it only does this and stops.
"""
import json
import math
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from servers.live_ops.config import LIVEPOS_PREFIX

TEST_DOMAIN = '@saaradhigo.test'
CLASSES = ('auto', 'mini', 'sedan')
#: The VehicleType each class is priced and matched under: the rider's Mini is 'hatchback'.
DB_TYPE = {'auto': 'auto', 'mini': 'hatchback', 'sedan': 'sedan'}
#: Round 17: the US classes too, for presence only (--classes standard,xl near Boise); never created here.
PRESENCE_TYPE = {**DB_TYPE, 'standard': 'standard', 'xl': 'xl'}
CLASS_OF = {db: c for c, db in PRESENCE_TYPE.items()}
#: The tester's own emulator login: never given or changed by --ensure-vehicles.
RESERVED_EMAIL = 'qa.driver1@saaradhigo.test'
#: The Play testers' own drivers (qa_tester_accounts): never given fake presence or a vehicle here.
TESTER_PREFIX = 'tester.'
#: What --ensure-vehicles creates: (brand, model, colour, year, seats, plate series).
NEW_VEHICLE = {
    'auto': ('Bajaj', 'RE', 'Yellow', 2022, 3, 'TS09EA'),
    'mini': ('Maruti Suzuki', 'Celerio', 'White', 2022, 4, 'TS09EM'),
    'sedan': ('Hyundai', 'Aura', 'Silver', 2022, 4, 'TS09ES'),
}
#: Dedicated drivers created when the shared ones fall short (names are fictional).
NEW_DRIVER_NAMES = {
    'auto': ('Ravi Teja Goud', 'Suresh Babu Naidu', 'Mahesh Yadav', 'Venkat Reddy', 'Anil Kumar Varma'),
    'mini': ('Srinivas Rao', 'Kiran Kumar Reddy', 'Prasad Chowdary', 'Naveen Goud', 'Rajesh Naik'),
    'sedan': ('Ramesh Babu', 'Sai Krishna Reddy', 'Vijay Kumar', 'Harish Rao', 'Sunil Goud'),
}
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
    help = 'QA: put QA test drivers (Auto, Mini and Sedan) online near a point for N minutes.'

    def add_arguments(self, parser):
        parser.add_argument('--lat', type=float, help='latitude, e.g. 17.4435 (Hyderabad)')
        parser.add_argument('--lng', type=float, help='longitude, e.g. 78.3772 (Hyderabad)')
        parser.add_argument('--minutes', type=int, default=10, help=f'1-{MAX_MINUTES}')
        parser.add_argument('--per-class', type=int, default=2, help='drivers per class, 1-5')
        parser.add_argument('--ensure-vehicles', action='store_true',
                            help='first give --per-class test drivers per class an active approved vehicle')
        parser.add_argument('--clear', action='store_true', help='take the test drivers offline now')
        parser.add_argument('--classes', default=','.join(CLASSES),
                            help=f'classes to put online, comma-separated: {", ".join(PRESENCE_TYPE)}')

    def handle(self, *args, lat=None, lng=None, minutes=10, per_class=2, clear=False,
               ensure_vehicles=False, classes=None, **opts):
        if settings.IS_PRODUCTION or (settings.ENVIRONMENT or '').strip().lower() != 'qa':
            raise CommandError('QA only.')
        if ensure_vehicles and not clear:
            self._ensure_vehicles(max(1, min(int(per_class), 5)))
            if lat is None and lng is None:
                return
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
        wanted = tuple(c.strip().lower() for c in (classes or ','.join(CLASSES)).split(',') if c.strip())
        unknown = [c for c in wanted if c not in PRESENCE_TYPE]
        if unknown or not wanted:
            raise CommandError(f'--classes: unknown {unknown}; use {", ".join(PRESENCE_TYPE)}')
        drivers = self._drivers(max(1, min(int(per_class), 5)), wanted)
        ours = {int(i) for i in rc.redis_client.smembers(PLACED_KEY) or []}
        if lat is None or lng is None:
            raise CommandError('--lat and --lng are required.')
        ok, error = rc._validate_coordinates(lng, lat)
        if not ok:
            raise CommandError(error)
        ttl = max(1, min(int(minutes), MAX_MINUTES)) * 60

        placed = {c: 0 for c in wanted}
        for i, (driver, vtype) in enumerate(drivers):
            if driver.id not in ours and rc.redis_client.exists(f'{rc.HEARTBEAT_PREFIX}{driver.id}'):
                # A tester's emulator, say: never move or expire a live driver.
                self.stdout.write(f'driver {driver.id} class={vtype} skipped (already online)')
                continue
            if self._busy(rc, driver.id):
                self.stdout.write(f'driver {driver.id} class={vtype} skipped (on a trip)')
                continue
            d_lat, d_lng = _offset(lat, lng, BASE_RADIUS_M + RING_STEP_M * (i // 4), (i * 90 + 45) % 360)
            db = PRESENCE_TYPE[vtype]
            rc.redis_client.geoadd(rc.geo_key_for(db), [d_lng, d_lat, f'driver:{driver.id}:{db}'])
            # The geo entry counts only while this heartbeat lives, so it is also the expiry.
            rc.redis_client.setex(f'{rc.HEARTBEAT_PREFIX}{driver.id}', ttl, '1')
            rc.redis_client.setex(f'{rc.VEHICLE_TYPE_PREFIX}{driver.id}', rc.VEHICLE_TYPE_TTL_SECONDS, db)
            # Round 19: the console live map reads its own position key (live_ops), not the geo index.
            rc.redis_client.setex(f'{LIVEPOS_PREFIX}{driver.id}', ttl,
                                  json.dumps([d_lat, d_lng, None, round(time.time(), 1)], separators=(',', ':')))
            rc.redis_client.sadd(PLACED_KEY, driver.id)
            rc.redis_client.expire(PLACED_KEY, ttl)
            placed[vtype] += 1
            self.stdout.write(f'driver {driver.id} class={vtype} online for {ttl // 60} min')
        summary = ', '.join(f'{c}={n}' for c, n in placed.items())
        self.stdout.write(f'qa_drivers_nearby: placed {summary}; offline in {ttl // 60} min')
        for c, n in placed.items():
            if n == 0:
                self.stdout.write(f'qa_drivers_nearby: no QA driver has an active {c} vehicle')

    def _ensure_vehicles(self, per_class):
        """Top each class up to `per_class` test drivers with an active, approved vehicle."""
        from servers.driver.models import Driver, Vehicle, VehicleType

        test = (Driver.objects.filter(user_id__email__iendswith=TEST_DOMAIN, user_id__is_staff=False,
                                      user_id__is_superuser=False, approved=True)
                .exclude(status='blocked').exclude(user_id__email__iexact=RESERVED_EMAIL)
                .exclude(user_id__email__istartswith=TESTER_PREFIX))
        # 18 Dec: an earlier version filed Mini under a stray 'mini' type no rider product uses.
        stray = Vehicle.objects.filter(vehicle_type_id__type__iexact='mini', is_seed=True,
                                       driver_id__user_id__email__iendswith=TEST_DOMAIN)
        if stray.exists():
            vt, _ = VehicleType.objects.get_or_create(type=DB_TYPE['mini'])
            self.stdout.write(f'qa_drivers_nearby: {stray.update(vehicle_type_id=vt)} test vehicle(s) moved to Mini')
        taken = set()
        for vtype in CLASSES:
            have = list(test.filter(active_vehicle__status='active',
                                    active_vehicle__vehicle_type_id__type__iexact=DB_TYPE[vtype])
                        .select_related('active_vehicle').order_by('id'))
            ready = 0
            for d in have:
                taken.add(d.id)
                if d.active_vehicle.approval_status != 'approved':
                    Vehicle.objects.filter(pk=d.active_vehicle_id).update(approval_status='approved')
                    self.stdout.write(f'qa_drivers_nearby: vehicle {d.active_vehicle_id} approved ({vtype})')
                ready += 1
            created = activated = 0
            if ready < per_class:
                vt, _ = VehicleType.objects.get_or_create(type=DB_TYPE[vtype])
                spare = (test.exclude(id__in=taken).exclude(active_vehicle__status='active')
                         .exclude(vehicle__status='active').distinct().order_by('id'))
                for d in spare:
                    if ready >= per_class:
                        break
                    with transaction.atomic():
                        old = (Vehicle.objects.filter(driver_id=d, vehicle_type_id=vt)
                               .exclude(status='archived').order_by('id').first())
                        if old is not None:
                            Vehicle.objects.filter(pk=old.pk).update(status='active', approval_status='approved')
                            vehicle, activated = old, activated + 1
                        else:
                            brand, model, colour, year, seats, series = NEW_VEHICLE[vtype]
                            vehicle = Vehicle.objects.create(
                                driver_id=d, vehicle_type_id=vt, vehicle_number=f'{series}{d.id:04d}'[:20],
                                brand=brand, model=model, color=colour, year=year, capacity=seats,
                                status='active', approval_status='approved', is_seed=True)
                            created += 1
                        Driver.objects.filter(pk=d.pk).update(active_vehicle=vehicle)
                    taken.add(d.id)
                    ready += 1
                    self.stdout.write(f'qa_drivers_nearby: driver {d.id} now has active {vtype} vehicle {vehicle.id}')
            if ready < per_class:
                ready, created = self._create_dedicated(vtype, vt, per_class, ready, created)
            self.stdout.write(f'qa_drivers_nearby: ensure {vtype}: ready={ready} created={created} '
                              f'activated={activated}' + ('' if ready >= per_class else f' (short of {per_class})'))

    def _create_dedicated(self, vtype, vt, per_class, ready, created):
        """Create the missing dedicated test drivers (never touches an existing account)."""
        from base.seeding import get_or_create_account
        from servers.admin_access.models import GeoNode
        from servers.driver.models import Driver, Vehicle

        User = get_user_model()
        city = GeoNode.objects.filter(code='IN-TG-HYD').first()
        brand, model, colour, year, seats, series = NEW_VEHICLE[vtype]
        for n in range(1, per_class + 1):
            if ready >= per_class:
                break
            email = f'qa.{vtype}{n}{TEST_DOMAIN}'
            existing = User.objects.filter(email__iexact=email).first()
            if existing is not None:
                self.stdout.write(f'qa_drivers_nearby: user {existing.id} ({vtype}{n}) exists but not usable '
                                  f'({self._why_unusable(existing)})')
                continue
            phone = f'inv-qa-{vtype}{n}'
            with transaction.atomic():
                user, made = get_or_create_account(
                    User, lookup={'phone_number': phone},
                    defaults={'username': phone, 'email': email, 'role': 'driver',
                              'full_name': NEW_DRIVER_NAMES[vtype][(n - 1) % 5], 'city': 'Hyderabad'})
                if not made:
                    continue
                driver = Driver.objects.create(user_id=user, approved=True, doc_status='approved',
                                               status='off', home_city=city)
                vehicle = Vehicle.objects.create(
                    driver_id=driver, vehicle_type_id=vt, vehicle_number=f'{series}{driver.id:04d}'[:20],
                    brand=brand, model=model, color=colour, year=year, capacity=seats,
                    status='active', approval_status='approved', is_seed=True)
                Driver.objects.filter(pk=driver.pk).update(active_vehicle=vehicle)
            ready += 1
            created += 1
            self.stdout.write(f'qa_drivers_nearby: created driver {driver.id} with active {vtype} vehicle {vehicle.id}')
        return ready, created

    @staticmethod
    def _why_unusable(user):
        from servers.driver.models import Driver

        driver = Driver.objects.filter(user_id=user).first()
        if driver is None:
            return 'no driver profile'
        if user.is_staff or user.is_superuser:
            return 'staff account'
        if driver.status == 'blocked':
            return 'blocked'
        if not driver.approved:
            return 'not approved'
        if driver.active_vehicle_id is None or driver.active_vehicle.status != 'active':
            return 'no active vehicle'
        return 'different vehicle class'

    @staticmethod
    def _busy(rc, driver_id):
        try:
            return bool(rc.get_driver_active_trip(driver_id))
        except rc.DriverTripStateUnavailable:
            return True

    @staticmethod
    def _drivers(per_class, classes=CLASSES):
        """`[(driver, class)]`, at most `per_class` of each wanted class, lowest ids first."""
        from servers.driver.models import Driver

        qs = (Driver.objects
              .filter(user_id__email__iendswith=TEST_DOMAIN, user_id__is_staff=False,
                      user_id__is_superuser=False, approved=True,
                      active_vehicle__vehicle_type_id__type__in=[PRESENCE_TYPE[c] for c in classes])
              .exclude(status='blocked').exclude(user_id__email__istartswith=TESTER_PREFIX)
              .select_related('active_vehicle__vehicle_type_id').order_by('id'))
        picked, count = [], {c: 0 for c in classes}
        for d in qs:
            vtype = CLASS_OF.get(d.active_vehicle.vehicle_type_id.type.strip().lower())
            if vtype in count and count[vtype] < per_class:
                count[vtype] += 1
                picked.append((d, vtype))
        return picked
