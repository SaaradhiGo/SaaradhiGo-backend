"""QA only: the persistent tester accounts the Play internal-testing apps sign in with (phone + fixed code).

Reads QA_TESTER_LOGINS (`role:country:phone`, comma-separated, from SSM). A missing account is created
complete (a driver approved, every requirement on file and approved, an active approved vehicle); an
existing account is never changed. Prints ids, roles, countries and states only, never a phone or email.
"""
import re
import struct
import zlib
from datetime import date, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from base.seeding import get_or_create_account, require_seedable_environment

TEST_DOMAIN = '@saaradhigo.test'
#: Every tester account's email starts with this; qa_drivers_nearby never uses such a driver.
EMAIL_PREFIX = 'tester.'
PHONE = re.compile(r'^\+[1-9][0-9]{7,14}$')
CALLING = {'IN': '+91', 'US': '+1'}
CITY = {'IN': ('IN-TG-HYD', 'Hyderabad'), 'US': ('US-ID-TV', 'Twin Falls')}
#: Fictional names, by (role, country); the n-th tester of a role and country takes the n-th.
NAMES = {
    ('rider', 'IN'): ('Ananya Reddy', 'Priya Sharma', 'Lakshmi Iyer'),
    ('rider', 'US'): ('Emily Carter', 'Jessica Morgan', 'Sarah Mitchell'),
    ('driver', 'IN'): ('Ravi Kumar Yadav', 'Srikanth Goud', 'Naresh Reddy'),
    ('driver', 'US'): ('Michael Brooks', 'Daniel Hayes', 'Kevin Turner'),
}
#: (vehicle type, brand, model, colour, seats, plate prefix): India Mini is priced as 'hatchback'.
VEHICLE = {'IN': ('hatchback', 'Maruti Suzuki', 'Celerio', 'White', 4, 'TS09ET'),
           'US': ('standard', 'Toyota', 'Camry', 'Silver', 4, '2T')}  # Treasure Valley fares: standard, xl
ADDRESS = {'IN': ('Flat 302, Sai Residency, Road No. 12, Banjara Hills', 'Hyderabad', 'TG', '500034'),
           'US': ('418 Blue Lakes Blvd N', 'Twin Falls', 'ID', '83301')}
EMERGENCY = {'IN': ('Sunitha Yadav', 'spouse'), 'US': ('Laura Brooks', 'spouse')}


def _png():
    """A small grey PNG, the placeholder for every file a tester driver has on record."""
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    raw = b''.join(b'\x00' + b'\xb0' * 16 for _ in range(16))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 16, 16, 8, 0, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def parse(raw):
    """`[(role, country, phone)]`; an error names the entry's position, never its phone."""
    rows = []
    for i, entry in enumerate([e for e in re.split(r'[,\n]', raw or '') if e.strip()], 1):
        parts = [p.strip() for p in entry.split(':')]
        if len(parts) != 3:
            raise CommandError(f'QA_TESTER_LOGINS entry {i}: expected role:country:phone.')
        role, country, phone = parts[0].lower(), parts[1].upper(), ''.join(parts[2].split())
        if role not in ('rider', 'driver') or country not in CALLING:
            raise CommandError(f'QA_TESTER_LOGINS entry {i}: role must be rider|driver and country IN|US.')
        if not PHONE.match(phone) or not phone.startswith(CALLING[country]):
            raise CommandError(f'QA_TESTER_LOGINS entry {i}: the phone is not an E.164 number of {country}.')
        rows.append((role, country, phone))
    if len({r[2] for r in rows}) != len(rows):
        raise CommandError('QA_TESTER_LOGINS lists a phone twice.')
    return rows


class Command(BaseCommand):
    help = 'QA: create the persistent tester accounts listed in QA_TESTER_LOGINS (create-only).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--check', action='store_true',
            help='Write nothing; fail if a listed phone belongs to an account that is not ours. The '
                 'qa-ops script runs this BEFORE it puts any fixed code in TEST_PHONE_NUMBERS, so a '
                 "fixed code is never switched on for somebody else's account.")

    def handle(self, *args, check=False, **options):
        if settings.IS_PRODUCTION or (settings.ENVIRONMENT or '').strip().lower() != 'qa':
            raise CommandError('QA only.')
        require_seedable_environment('the QA tester accounts')
        rows = parse(getattr(settings, 'QA_TESTER_LOGINS', ''))
        if not rows:
            raise CommandError('QA_TESTER_LOGINS is empty.')
        if check:
            self._check(rows)
            return
        outside = [i for i, (_, _, phone) in enumerate(rows, 1) if phone not in settings.TEST_PHONE_NUMBERS]
        if outside:
            raise CommandError(f'QA_TESTER_LOGINS entries {outside} are not in TEST_PHONE_NUMBERS; nothing written.')
        seen, counts = {}, {'created': 0, 'exists': 0, 'refused': 0}
        for role, country, phone in rows:
            seen[role] = seen.get(role, 0) + 1
            counts[self._one(role, country, phone, seen[role])] += 1
        self.stdout.write('qa_tester_accounts: ' + ' '.join(f'{k}={v}' for k, v in counts.items()))
        if counts['refused']:
            raise CommandError(f'{counts["refused"]} tester account(s) refused; see the lines above.')

    def _check(self, rows):
        User = get_user_model()
        taken = 0
        for role, country, phone in rows:
            user = User.objects.filter(phone_number=phone).first()
            if user is not None and not self._is_ours(user, role):
                taken += 1
                self.stdout.write(f'account {user.id} role={role} country={country} refused (the phone belongs to another account)')
        self.stdout.write(f'qa_tester_accounts: check entries={len(rows)} taken={taken}')
        if taken:
            raise CommandError(f'{taken} tester phone(s) belong to other accounts; nothing written.')

    @staticmethod
    def _is_ours(user, role):
        mail = (user.email or '').lower()
        return user.role == role and mail.startswith(EMAIL_PREFIX) and mail.endswith(TEST_DOMAIN)

    def _one(self, role, country, phone, n):
        User = get_user_model()
        email = f'{EMAIL_PREFIX}{role}{n}{TEST_DOMAIN}'
        tag = f'role={role} country={country}'
        user = User.objects.filter(phone_number=phone).first()
        if user is not None:
            if not self._is_ours(user, role):
                self.stdout.write(f'account {user.id} {tag} refused (the phone belongs to another account)')
                return 'refused'
            state = 'exists'
        else:
            if User.objects.filter(email__iexact=email).exists():
                self.stdout.write(f'account - {tag} refused (its tester email is taken by another account)')
                return 'refused'
            from servers.admin_access.models import GeoNode

            city = GeoNode.objects.filter(code=CITY[country][0]).first()
            if city is None:
                self.stdout.write(f'account - {tag} refused (home city {CITY[country][0]} is missing)')
                return 'refused'
            names = NAMES[(role, country)]
            name = names[(n - 1) % len(names)]
            with transaction.atomic():
                make = self._create_rider if role == 'rider' else self._create_driver
                user, made = make(User, country, phone, email, name, city)
            state = 'created' if made else 'exists'
        line = f'account {user.id} {tag} {state}'
        if role == 'driver':
            line += ' ' + self._readiness(user)
        self.stdout.write(line)
        return state

    @staticmethod
    def _defaults(role, country, phone, email, name):
        return {'username': phone, 'email': email, 'role': role, 'full_name': name, 'city': CITY[country][1]}

    def _create_rider(self, User, country, phone, email, name, city):
        from servers.auth_user.models import TestAccount
        from servers.rider.models import Rider

        user, made = get_or_create_account(User, lookup={'phone_number': phone},
                                           defaults=self._defaults('rider', country, phone, email, name))
        if made:
            Rider.objects.create(user_id=user, home_city=city)
            TestAccount.objects.get_or_create(user=user)
        return user, made

    def _create_driver(self, User, country, phone, email, name, city):
        from servers.auth_user.models import TestAccount
        from servers.driver import gig_board_notice
        from servers.driver.gig_export import in_scope
        from servers.driver.models import Driver, DriverAddress, DriverEmergencyContact

        png = _png()
        avatar = User._meta.get_field('avatar')
        defaults = {**self._defaults('driver', country, phone, email, name), 'dob': date(1988, 6, 14),
                    'gender': 'male',
                    'avatar': avatar.storage.save(avatar.generate_filename(None, 'photo.png'), ContentFile(png))}
        user, made = get_or_create_account(User, lookup={'phone_number': phone}, defaults=defaults)
        if not made:
            return user, made
        now, today = timezone.now(), timezone.localdate()
        india = country == 'IN'
        driver = Driver(user_id=user, approved=True, doc_status='approved', doc_status_updated_at=now,
                        status='off', home_city=city, license_number=f'{"TS0920150" if india else "ID"}{user.id:06d}',
                        license_state=ADDRESS[country][2], license_expiry=today + timedelta(days=3 * 365),
                        accessibility_ack_at=now)
        files = ['license_doc', 'license_doc_back', 'address_proof_doc']
        if india:
            driver.aadhaar_last4, driver.pan_number = '4821', 'ABCPY1234K'
            driver.police_verification_status = 'verified'
            for record, total in (('health_insurance', 1_000_000), ('term_insurance', 2_000_000)):
                setattr(driver, f'{record}_policy_number', f'QA-{record[:4].upper()}-{user.id:06d}')
                setattr(driver, f'{record}_insurer', 'Star Health' if record == 'health_insurance' else 'LIC')
                setattr(driver, f'{record}_sum_insured', total)
                setattr(driver, f'{record}_expiry', today + timedelta(days=365))
            driver.induction_training_hours, driver.induction_training_date = 40, today
            files += ['aadhaar_doc', 'pan_doc', 'police_verification_doc']
        else:
            driver.background_check_status, driver.background_checked_at = 'clear', now
            driver.background_disclosure_at = driver.background_consent_at = now
        for column in files:
            getattr(driver, column).save(f'{column}.png', ContentFile(png), save=False)
        driver.save()
        vehicle = self._vehicle(driver, country, png, today)
        Driver.objects.filter(pk=driver.pk).update(active_vehicle=vehicle)
        self._approve_files(driver, vehicle)
        line1, city_name, state, postal = ADDRESS[country]
        for kind in (DriverAddress.CURRENT, DriverAddress.PERMANENT):
            DriverAddress.objects.create(driver=driver, kind=kind, line1=line1, city=city_name, state_code=state,
                                         postal_code=postal, country=country)
        contact, relationship = EMERGENCY[country]
        # A non-routable placeholder (as qa_drivers_nearby does): nothing can call a stranger.
        DriverEmergencyContact.objects.create(driver=driver, position=1, name=contact, relationship=relationship,
                                              phone_number=f'inv-qa-ec-{driver.id}')
        if in_scope(city):
            gig_board_notice.accept(driver, language='en')
        TestAccount.objects.get_or_create(user=user)
        return user, made

    @staticmethod
    def _vehicle(driver, country, png, today):
        from servers.driver.compliance import VEHICLE_DOCUMENT_COLUMNS
        from servers.driver.models import Vehicle, VehicleType
        from servers.driver.requirements import PHOTO_COLUMNS

        vtype, brand, model, colour, seats, plate = VEHICLE[country]
        vt, _ = VehicleType.objects.get_or_create(type=vtype)
        expiry = today + timedelta(days=365)
        vehicle = Vehicle(driver_id=driver, vehicle_type_id=vt, brand=brand, model=model, color=colour,
                          year=2022, capacity=seats, doors=4, fuel_type='petrol',
                          vehicle_number=f'{plate}{driver.id:04d}'[:20], status='active',
                          approval_status='approved', insurance_expiry=expiry, registration_expiry=expiry,
                          permit_expiry=expiry, fitness_expiry=expiry, puc_expiry=expiry)
        for column in sorted(set(VEHICLE_DOCUMENT_COLUMNS.values()) | {c for _, c in PHOTO_COLUMNS}):
            getattr(vehicle, column).save(f'{column}.png', ContentFile(png), save=False)
        vehicle.save()
        return vehicle

    @staticmethod
    def _approve_files(driver, vehicle):
        """An approved review for every file on record, as the console's reviewer would leave it."""
        from servers.driver.compliance import VEHICLE_DOCUMENT_COLUMNS
        from servers.driver.models import DriverDocumentReview
        from servers.driver.requirements import DRIVER_FILES, PHOTO_COLUMNS, VEHICLE_DOCS

        on_driver = {k: c for k, c in DRIVER_FILES.items() if k != 'profile_photo'}
        on_driver.update({'license_front': 'license_doc', 'license_back': 'license_doc_back'})
        files = [(k, driver, c, None) for k, c in on_driver.items()]
        files += [(k, vehicle, VEHICLE_DOCUMENT_COLUMNS[k], vehicle) for k in VEHICLE_DOCS]
        files += [(f'vehicle_photo_{side}', vehicle, c, vehicle) for side, c in PHOTO_COLUMNS]
        for key, owner, column, veh in files:
            name = getattr(getattr(owner, column), 'name', '')
            if name:
                DriverDocumentReview.objects.create(driver=driver, vehicle=veh, document_key=key, file_name=name,
                                                    state='approved', reason='QA tester account')

    @staticmethod
    def _readiness(user):
        """`blocking=0` or the blocking keys (what GET /driver/requirements/ shows), plus any market gate."""
        from servers.driver import requirements
        from servers.driver.models import Driver

        driver = Driver.objects.filter(user_id=user).select_related('home_city').first()
        if driver is None:
            return 'blocking=no-driver-profile'
        blocking = requirements.checklist(driver)['blocking']
        out = f'approved={str(driver.approved).lower()} blocking=' + (','.join(blocking) if blocking else '0')
        gates = requirements.market_gates_unmet(driver)
        return out + (f' market_gates_unmet={len(gates)} ({"; ".join(gates)})' if gates else '')
