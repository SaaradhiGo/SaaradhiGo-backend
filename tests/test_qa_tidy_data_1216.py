"""qa_tidy_data: QA only; renames labels and display names of QA test accounts, never money or
coordinates, never staff or real users."""
from decimal import Decimal
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from servers.fleet.models import FleetOwner
from servers.rider.models import FavoritePlace
from conftest import SEED_ACTOR_EMAIL, seed_admin_access
from tests.test_usa_payments_1114 import _trip, world  # noqa: F401  (fixture)

User = get_user_model()
pytestmark = pytest.mark.django_db


def _run():
    out = StringIO()
    call_command('qa_tidy_data', '--actor-email', SEED_ACTOR_EMAIL, stdout=out)
    return out.getvalue()


@pytest.fixture
def qa(settings):
    settings.ENVIRONMENT, settings.IS_PRODUCTION = 'qa', False
    seed_admin_access()


@pytest.mark.parametrize('env,prod', [('production', True), ('production', False), ('development', False),
                                      ('staging', False), ('', False), ('qa', True)])
def test_every_other_environment_is_refused(settings, env, prod):
    settings.ENVIRONMENT, settings.IS_PRODUCTION = env, prod
    owner = FleetOwner.objects.create(kind='partner', legal_name='SaaradhiGo Fleet (QA)', country='IN')
    with pytest.raises(CommandError, match='refusing'):
        call_command('qa_tidy_data', stdout=StringIO())
    owner.refresh_from_db()
    assert owner.legal_name == 'SaaradhiGo Fleet (QA)'


def test_renames_labels_and_names_only_for_test_accounts(qa, world):  # noqa: F811
    FleetOwner.objects.create(kind='partner', legal_name='SaaradhiGo Fleet (QA)',
                              trading_name='SaaradhiGo Fleet (QA)', country='IN')
    rider = world['rider']
    rider.email, rider.full_name = 'qa.rider@saaradhigo.test', 'QA Fresh Rider'
    rider.save()
    real = User.objects.create_user(phone_number='+919000000088', role='rider', email='real@example.com',
                                    full_name='QA Someone')
    staff = User.objects.create_user(phone_number='+919000000089', role='rider', email='ops@saaradhigo.test',
                                     full_name='QA Staff', is_staff=True)
    trip = _trip(world)
    trip.pickup_address, trip.destination_address = 'QA Pickup', 'QA Drop'
    trip.save()
    before = (trip.pickup_lat, trip.pickup_long, trip.destination_lat, trip.estimated_distance_km)
    fare_fields = {f.name: getattr(trip, f.name) for f in trip._meta.fields
                   if isinstance(getattr(trip, f.name), Decimal)}
    place = FavoritePlace.objects.create(user_id=rider, address_text='QA Home', latitude=1, longitude=2)

    out = _run()

    assert out.startswith('qa_tidy_data:') and 'fleet_owner=1' in out and 'people=1' in out
    owner = FleetOwner.objects.get()
    assert owner.legal_name == owner.trading_name == 'SaaradhiGo Fleet'
    rider.refresh_from_db()
    assert rider.full_name == 'Ananya Reddy'
    trip.refresh_from_db()
    assert 'QA' not in trip.pickup_address and 'QA' not in trip.destination_label
    assert trip.pickup_address != trip.destination_address
    assert before == (trip.pickup_lat, trip.pickup_long, trip.destination_lat, trip.estimated_distance_km)
    assert fare_fields == {k: getattr(trip, k) for k in fare_fields}
    place.refresh_from_db()
    assert 'QA' not in place.address_text
    real.refresh_from_db(), staff.refresh_from_db()
    assert real.full_name == 'QA Someone' and staff.full_name == 'QA Staff'
