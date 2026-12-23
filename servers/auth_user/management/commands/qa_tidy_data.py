"""QA only: swap placeholder names for realistic ones so store screenshots look real. Labels and
display names only; never coordinates, fares or money. Prints counts only. Vehicle make, model and
colour typed all in lower case get proper case (23 Dec: "bajaj Ape" on the rider's screen).

Refuses unless ENVIRONMENT is exactly 'qa' and IS_PRODUCTION is false. Touches only rider and
driver accounts whose email ends in the QA test domain (never staff), and the fleet owner
"SaaradhiGo Fleet (QA)".
"""
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from servers.admin_audit.actor_option import add_actor_argument, attributed, require_actor
from servers.admin_audit.services import record_admin_action

COMMAND = 'qa_tidy_data'
TEST_DOMAIN = '@saaradhigo.test'
OLD_FLEET, NEW_FLEET = 'SaaradhiGo Fleet (QA)', 'SaaradhiGo Fleet'
PLACES = ['Banjara Hills Road No. 12', 'Cyber Towers, HITEC City', 'Inorbit Mall, Madhapur',
          'Jubilee Hills Checkpost', 'Gachibowli Stadium']
NAMES = ['Ananya Reddy', 'Ravi Kumar', 'Sneha Rao', 'Karthik Varma', 'Meera Iyer', 'Arjun Naidu']
FIXED_NAMES = {'QA Fresh Rider': 'Ananya Reddy'}
QA_NAME = re.compile(r'\bQA\b|\(QA\)')


def _is_qa_label(text):
    return (text or '').strip().upper().startswith('QA ')


def _place(i):
    return PLACES[i % len(PLACES)]


def _address(name):
    return f'{name}, Hyderabad, Telangana'


class Command(BaseCommand):
    help = 'QA: realistic place and person names for QA test accounts and the QA fleet owner.'

    def add_arguments(self, parser):
        add_actor_argument(parser)

    def handle(self, *args, **options):
        from servers.driver.qa_eligibility import qa_simulation_allowed

        if not qa_simulation_allowed():
            raise CommandError('refusing: this runs only when ENVIRONMENT is "qa" and IS_PRODUCTION is false.')
        actor = require_actor(options, COMMAND, unattended=True)
        reason = 'QA testing'
        with attributed(actor, COMMAND, reason=reason):
            counts = {'fleet_owner': self._fleet(), 'trips': self._trips(),
                      'saved_places': self._places(), 'people': self._people(),
                      'vehicles': self._vehicles()}
            record_admin_action(None, action='qa_tidy_data', target_type='qa_data', target_id=0,
                                after=counts, reason=reason)
        self.stdout.write('qa_tidy_data: ' + ', '.join(f'{k}={v}' for k, v in counts.items()))

    def _users(self):
        return get_user_model().objects.filter(
            email__iendswith=TEST_DOMAIN, role__in=('rider', 'driver'), is_staff=False, is_superuser=False)

    def _fleet(self):
        from servers.fleet.models import FleetOwner

        n = 0
        for owner in FleetOwner.objects.filter(Q(legal_name=OLD_FLEET) | Q(trading_name=OLD_FLEET)):
            if owner.legal_name == OLD_FLEET:
                owner.legal_name = NEW_FLEET
            if owner.trading_name == OLD_FLEET:
                owner.trading_name = NEW_FLEET
            owner.save(update_fields=['legal_name', 'trading_name'])
            n += 1
        return n

    def _trips(self):
        from servers.ride.models import Trip

        ids = list(self._users().values_list('pk', flat=True))
        trips = Trip.objects.filter(Q(user_id__in=ids) | Q(driver_id__user_id__in=ids))
        n = 0
        for trip in trips.order_by('pk'):
            fields = {}
            for side, shift in (('pickup', 0), ('destination', 2)):
                if _is_qa_label(getattr(trip, f'{side}_address')) or _is_qa_label(getattr(trip, f'{side}_label')):
                    name = _place(trip.pk + shift)
                    fields[f'{side}_address'], fields[f'{side}_label'] = _address(name), name
            if fields:
                # update(): no save() hooks, so nothing but these two label fields can change.
                Trip.objects.filter(pk=trip.pk).update(**fields)
                n += 1
        return n

    def _places(self):
        from servers.rider.models import FavoritePlace

        n = 0
        for place in FavoritePlace.objects.filter(user_id__in=self._users()).order_by('pk'):
            fields = {}
            if _is_qa_label(place.address_text):
                fields['address_text'] = _address(_place(place.pk))
            if _is_qa_label(place.name):
                fields['name'] = _place(place.pk)[:40]
            if fields:
                FavoritePlace.objects.filter(pk=place.pk).update(**fields)
                n += 1
        return n

    def _vehicles(self):
        """Proper case for hand-typed QA vehicle labels ("bajaj" -> "Bajaj"). Only values typed all
        in lower case change; the catalogue's spelling wins where it knows the make or model."""
        from servers.driver.models import Vehicle, VehicleCatalogueEntry
        from servers.fleet.models import FleetOwner

        known = {}
        for make, model in VehicleCatalogueEntry.objects.values_list('make', 'model'):
            known.setdefault(make.lower(), make)
            known.setdefault(model.lower(), model)

        def proper(value):
            if not value or value != value.lower() or not any(c.isalpha() for c in value):
                return value
            return known.get(value.strip().lower()) or ' '.join(w[:1].upper() + w[1:] for w in value.split(' '))

        fleets = FleetOwner.objects.filter(legal_name__in=(OLD_FLEET, NEW_FLEET))
        vehicles = Vehicle.objects.filter(
            Q(driver_id__user_id__in=self._users()) | Q(fleet_owner__in=fleets))
        n = 0
        for vehicle in vehicles.order_by('pk'):
            fields = {f: proper(getattr(vehicle, f)) for f in ('brand', 'model', 'color')}
            fields = {f: v for f, v in fields.items() if v != getattr(vehicle, f)}
            if fields:
                # update(): labels only, no save() hooks (approval, documents and plates stay as they are).
                Vehicle.objects.filter(pk=vehicle.pk).update(**fields)
                n += 1
        return n

    def _people(self):
        n = 0
        for user in self._users().order_by('pk'):
            name = (user.full_name or '').strip()
            if name and QA_NAME.search(name):
                new = FIXED_NAMES.get(name) or NAMES[user.pk % len(NAMES)]
                type(user).objects.filter(pk=user.pk).update(full_name=new)
                n += 1
        return n
