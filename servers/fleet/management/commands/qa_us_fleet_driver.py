"""QA only (round 22): a dedicated US fleet test driver, for the US fleet shift start and end (and a
US email sign-in with a password) on the test phone.

Makes, once, and leaves alone afterwards:
  * fleet driving on for the US on QA (`MarketRegulation` US country row, `fleet_enabled`), audited;
  * the SaaradhiGo US fleet (QA) and one approved Standard fleet car, its dated papers copied from
    the US Play driver tester's car (or a year ahead when there is none);
  * the driver `qa.usfleet1@saaradhigo.test` (Boise home city, approved, KYC approved, a
    non-routable `inv-` placeholder for a phone, so nothing can text or call it), with the password
    from the environment variable QA_US_FLEET_PASSWORD (never printed, never an argument);
  * an employee engagement, and a shift planned from now for 8 hours unless one is already open.

    QA_US_FLEET_PASSWORD=... manage.py qa_us_fleet_driver

Prints ids and counts only. Fails closed outside QA.
"""
import os
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

EMAIL = 'qa.usfleet1@saaradhigo.test'
PHONE = 'inv-qa-usfleet1'
PAPERS = ('rc_doc', 'permit_doc', 'insurance_doc', 'fitness_doc', 'puc_doc', 'insurance_expiry', 'permit_expiry',
          'fitness_expiry', 'puc_expiry', 'registration_expiry')


class Command(BaseCommand):
    help = 'QA only: a dedicated US fleet test driver with a planned shift.'

    def handle(self, *args, **opts):
        if settings.IS_PRODUCTION or (settings.ENVIRONMENT or '').strip().lower() != 'qa':
            raise CommandError('QA only.')
        password = os.environ.get('QA_US_FLEET_PASSWORD', '')
        if len(password) < 10:
            raise CommandError('QA_US_FLEET_PASSWORD is not set (10 characters at least).')
        from servers.admin_access.models import GeoNode
        from servers.admin_audit.services import record_admin_action
        from servers.driver.management.commands.qa_drivers_nearby import TESTER_PREFIX
        from servers.driver.models import Driver, Vehicle, VehicleType
        from servers.fleet import shifts
        from servers.fleet.models import ACTIVE, PLANNED, FleetOwner, Shift
        from servers.fleet.rules import active_engagement
        from servers.pricing.regulation_models import MarketRegulation

        city = (GeoNode.objects.filter(kind='city', code__istartswith='US-ID').order_by('id').first()
                or GeoNode.objects.filter(kind='city', code__istartswith='US-').order_by('id').first())
        if city is None:
            raise CommandError('No US city node on QA.')
        User = get_user_model()
        with transaction.atomic():
            reg, _ = MarketRegulation.objects.get_or_create(country='US', state_code='')
            if not reg.fleet_enabled:
                reg.fleet_enabled = True
                reg.save(update_fields=['fleet_enabled'])
                record_admin_action(None, action='qa_fleet_enabled', target_type='market_regulation', target_id=reg.pk,
                                    after={'country': 'US', 'fleet_enabled': True}, reason='QA round 22: US fleet shift test')
                self.stdout.write('qa_us_fleet_driver: fleet driving switched on for US (QA)')
            owner, made = FleetOwner.objects.get_or_create(
                kind='saaradhigo', country='US',
                defaults={'legal_name': 'SaaradhiGo Fleet (QA US)', 'status': 'active', 'home_node': city})
            if owner.status != 'active':
                FleetOwner.objects.filter(pk=owner.pk).update(status='active')
            self.stdout.write(f'qa_us_fleet_driver: fleet owner {owner.id} ({"new" if made else "existing"})')

            user = User.objects.filter(email__iexact=EMAIL).first()
            if user is None:
                user = User.objects.create_user(phone_number=PHONE, username=PHONE, email=EMAIL, role='driver',
                                                full_name='Jordan Fleet', city=city.name)
            user.set_password(password)
            # A .test address has no mailbox: the test account counts as confirmed, or email sign-in refuses it.
            user.email_verified_at = user.email_verified_at or timezone.now()
            user.save(update_fields=['password', 'email_verified_at'])
            driver = Driver.objects.filter(user_id=user).first()
            if driver is None:
                driver = Driver.objects.create(user_id=user, approved=True, doc_status='approved', status='off',
                                               home_city=city,
                                               license_expiry=timezone.localdate() + timedelta(days=730))
            self.stdout.write(f'qa_us_fleet_driver: driver {driver.id} (user {user.id})')

            car = Vehicle.objects.filter(owner_kind='fleet', fleet_owner=owner).exclude(status='archived').first()
            if car is None:
                vt, _ = VehicleType.objects.get_or_create(type='standard')
                car = Vehicle(owner_kind='fleet', fleet_owner=owner, vehicle_type_id=vt,
                              vehicle_number='R22F0001', brand='Toyota', model='Camry', color='Silver',
                              year=2022, capacity=4, fuel_type='petrol', status='active',
                              approval_status='approved', is_seed=True)
                template = (Vehicle.objects.filter(driver_id__user_id__email__istartswith=TESTER_PREFIX,
                                                   driver_id__user_id__phone_number__startswith='+1')
                            .exclude(status='archived').order_by('id').first())
                year_on = timezone.localdate() + timedelta(days=365)
                for field in PAPERS:
                    value = getattr(template, field, None) if template is not None else None
                    if value in (None, '') and field.endswith('_expiry'):
                        value = year_on
                    if value not in (None, ''):
                        setattr(car, field, value)
                car.save()
            self.stdout.write(f'qa_us_fleet_driver: fleet car {car.id}')

        engagement = active_engagement(driver)
        if engagement is None:
            engagement = shifts.engage(None, driver=driver, owner=owner, kind='employee',
                                       terms={'pay': 'QA test'}, starts_on=timezone.localdate())
        open_shift = Shift.objects.filter(driver=driver, status__in=(PLANNED, ACTIVE)).first()
        if open_shift is None:
            now = timezone.now()
            open_shift = shifts.plan_shift(None, engagement=engagement, vehicle=car,
                                           planned_start=now - timedelta(minutes=5),
                                           planned_end=now + timedelta(hours=8))
        self.stdout.write(f'qa_us_fleet_driver: engagement {engagement.id}, shift {open_shift.id} ({open_shift.status})')
        _complete_setup(self, driver, car)


DRIVER_FILES = ('license_doc', 'license_doc_back')
CAR_FILES = ('vehicle_pic', 'photo_back', 'photo_left', 'photo_right', 'photo_interior',
             'rc_doc', 'insurance_doc', 'inspection_doc')
#: A 1x1 grey PNG: every file this test driver needs is a placeholder, never another person's
#: licence or face (review of #478).
PLACEHOLDER_PNG = bytes.fromhex(
    '89504e470d0a1a0a0000000d4948445200000001000000010806000000'
    '1f15c4890000000d49444154789c63f8cfc0f01f0005000201e0e3b3ea0000000049454e44ae426082')


def _placeholder(obj, field, name):
    from django.core.files.base import ContentFile

    if not getattr(obj, field):
        getattr(obj, field).save(f'qa-{name}-{field}.png', ContentFile(PLACEHOLDER_PNG), save=False)


def _complete_setup(cmd, driver, car):
    """Round 22 re-run: the driver had 2 of 11 setup items, so the location socket refused it and no
    offer could reach it. Every item is filled with QA placeholders (a placeholder image, a public
    Boise place, a 555 number). Only what is empty is filled; prints the labels still open, never
    values."""
    from datetime import date

    from servers.driver.models import DriverAddress, DriverEmergencyContact
    from servers.driver.requirements import blocking_unmet

    user, now = driver.user_id, timezone.now()
    _placeholder(user, 'avatar', 'usfleet1')
    user.dob = user.dob or date(1990, 1, 1)
    user.save(update_fields=['avatar', 'dob'])
    for field in DRIVER_FILES:
        _placeholder(driver, field, 'usfleet1')
    driver.license_number = driver.license_number or 'QA-FLEET-0001'
    driver.license_expiry = driver.license_expiry or timezone.localdate() + timedelta(days=730)
    driver.background_check_status = 'clear'
    driver.background_disclosure_at = driver.background_disclosure_at or now
    driver.background_consent_at = driver.background_consent_at or now
    driver.accessibility_ack_at = driver.accessibility_ack_at or now
    driver.save()
    for kind in ('current', 'permanent'):
        DriverAddress.objects.get_or_create(driver=driver, kind=kind, defaults={
            'line1': '3201 W Airport Way (QA placeholder)', 'city': 'Boise', 'state_code': 'ID',
            'postal_code': '83705', 'country': 'US'})
    DriverEmergencyContact.objects.get_or_create(driver=driver, position=1, defaults={
        'name': 'QA Contact', 'relationship': 'friend', 'phone_number': '+12085550100'})
    for field in CAR_FILES:
        _placeholder(car, field, 'r22f0001')
    car.doors = car.doors or 4
    car.save()
    left = blocking_unmet(driver, online=True)
    cmd.stdout.write(f'qa_us_fleet_driver: setup items still open: {", ".join(left) if left else "none"}')
