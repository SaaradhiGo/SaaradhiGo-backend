"""QA only (round 22): give a Play driver tester an approved vehicle of another class and make it
the active one, so a Bike, Mini, SUV (India) or XL (US) trip can be driven end to end on the phone
the tester is signed in on. The new vehicle is a copy of the tester's current active vehicle (its
papers and expiry dates) with the class, plate and model changed; the previous one is kept and
made inactive. Run again with the original class to switch back (the existing vehicle is reused).

    manage.py qa_tester_vehicle --country IN --vehicle-class bike
    manage.py qa_tester_vehicle --country IN --vehicle-class auto      # back to the Auto

Prints ids and classes only; never a name, phone or email. Fails closed outside QA.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from servers.driver.management.commands.qa_drivers_nearby import TESTER_PREFIX

#: The rider's class -> the VehicleType it is matched under (the rider's Mini is 'hatchback').
DB_TYPE = {'auto': 'auto', 'bike': 'bike', 'mini': 'hatchback', 'sedan': 'sedan', 'suv': 'suv',
           'standard': 'standard', 'xl': 'xl'}
#: brand, model, seats, plate series for a new vehicle of the class.
NEW = {
    'bike': ('Honda', 'Shine', 1, 'TS09R2B'), 'hatchback': ('Maruti Suzuki', 'Celerio', 4, 'TS09R2M'),
    'suv': ('Mahindra', 'XUV700', 6, 'TS09R2S'), 'auto': ('Bajaj', 'RE', 3, 'TS09R2A'),
    'sedan': ('Maruti Suzuki', 'Dzire', 4, 'TS09R2D'), 'standard': ('Toyota', 'Camry', 4, 'R22S'),
    'xl': ('Chevrolet', 'Suburban', 6, 'R22X'),
}
CALLING = {'IN': '+91', 'US': '+1'}


def _is_qa():
    return not settings.IS_PRODUCTION and (settings.ENVIRONMENT or '').strip().lower() == 'qa'


class Command(BaseCommand):
    help = 'QA only: switch a Play driver tester to an approved vehicle of another class.'

    def add_arguments(self, parser):
        parser.add_argument('--country', required=True, choices=sorted(CALLING))
        parser.add_argument('--vehicle-class', required=True, choices=sorted(DB_TYPE))
        parser.add_argument('--driver-id', type=int, default=None,
                            help='the tester driver id, when the country has more than one')

    def handle(self, *args, country, vehicle_class, driver_id=None, **opts):
        if not _is_qa():
            raise CommandError('qa_tester_vehicle runs on QA only')
        from servers.driver.models import Driver, Vehicle, VehicleType

        testers = (Driver.objects.filter(user_id__email__istartswith=TESTER_PREFIX,
                                         user_id__phone_number__startswith=CALLING[country],
                                         active_vehicle__isnull=False)
                   .exclude(status='blocked').order_by('id'))
        if driver_id is not None:
            testers = testers.filter(pk=driver_id)
        found = list(testers[:3])
        if len(found) != 1:
            raise CommandError(f'expected one {country} driver tester with a vehicle, found {len(found)} '
                               f'(ids {[d.id for d in found]}); pass --driver-id')
        driver = found[0]
        db_type = DB_TYPE[vehicle_class]
        vt, _ = VehicleType.objects.get_or_create(type=db_type)
        with transaction.atomic():
            current = Vehicle.objects.select_for_update().get(pk=driver.active_vehicle_id)
            if current.vehicle_type_id_id == vt.id:
                self.stdout.write(f'qa_tester_vehicle: driver {driver.id} already drives {vehicle_class} '
                                  f'(vehicle {current.id})')
                return
            target = (Vehicle.objects.filter(driver_id=driver, vehicle_type_id=vt).exclude(status='archived')
                      .order_by('id').first())
            made = target is None
            if made:
                brand, model, seats, series = NEW[db_type]
                target = Vehicle.objects.get(pk=current.pk)
                target.pk = None
                target.id = None
                target.vehicle_type_id = vt
                target.vehicle_number = f'{series}{driver.id:04d}'[:20]
                target.brand, target.model, target.capacity = brand, model, seats
                target.is_seed = True
            # One active vehicle per driver (constraint): retire the current one first.
            Vehicle.objects.filter(pk=current.pk).update(status='inactive')
            target.status = 'active'
            target.approval_status = 'approved'
            target.save()
            Driver.objects.filter(pk=driver.pk).update(active_vehicle=target)
        self.stdout.write(f'qa_tester_vehicle: driver {driver.id} now drives {vehicle_class} '
                          f'(vehicle {target.id}, {"new" if made else "reused"}); previous vehicle {current.id} inactive')
