"""Round 16: on QA a test driver can take a requested trip through the real accept, so the phones
that were offered it see it taken by another driver (one Play tester driver per country)."""
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from finance_world import make_rider
from servers.driver.models import VehicleType
from servers.ride import dispatch
from servers.ride.models import Trip, TripStatus
from test_qa_drivers_nearby_1218 import _driver

pytestmark = pytest.mark.django_db


@pytest.fixture
def qa(settings):
    settings.IS_PRODUCTION = False
    settings.ENVIRONMENT = 'qa'


def _requested(vehicle_type='auto'):
    status, _ = TripStatus.objects.get_or_create(status_code='requested')
    vt, _ = VehicleType.objects.get_or_create(type=vehicle_type)
    return Trip.objects.create(
        user_id=make_rider('TO', '91'), status_id=status, requested_vehicle_type=vt,
        pickup_lat=Decimal('17.445'), pickup_long=Decimal('78.38'), destination_lat=Decimal('17.455'),
        destination_long=Decimal('78.39'), estimated_fare=Decimal('69'), payment_method='cash')


def test_a_test_driver_takes_it_and_the_other_offers_close(qa, monkeypatch, capsys):
    closed = []
    monkeypatch.setattr(dispatch, 'dismiss_outstanding_offers',
                        lambda trip_id, **kw: closed.append((trip_id, kw)) or ['901', '902'])
    _driver(71, 'hatchback')  # wrong class: never picked
    taker = _driver(72, 'auto')
    trip = _requested('auto')
    call_command('qa_take_offer', trip=trip.id)
    trip.refresh_from_db()
    assert trip.driver_id_id == taker.id and trip.status_id.status_code == 'accepted'
    assert closed == [(trip.id, {'reason': 'accepted', 'exclude_driver_id': taker.id})]
    out = capsys.readouterr().out
    assert f'trip {trip.id} driver {taker.id} accepted True other offers closed 2' in out
    assert '@' not in out and '+91' not in out


def test_never_a_play_tester_or_qa_driver1_and_refused_outside_qa(qa, settings, monkeypatch):
    monkeypatch.setattr(dispatch, 'dismiss_outstanding_offers', lambda trip_id, **kw: [])
    _driver(74, 'auto', email='tester.driver1@saaradhigo.test')
    _driver(1, 'auto')  # qa.driver1, the tester's own login
    trip = _requested('auto')
    with pytest.raises(CommandError, match='No free approved QA test driver'):
        call_command('qa_take_offer', trip=trip.id)
    settings.ENVIRONMENT = 'production'
    with pytest.raises(CommandError, match='QA only'):
        call_command('qa_take_offer', trip=trip.id)


def test_a_taken_trip_is_refused(qa, monkeypatch):
    monkeypatch.setattr(dispatch, 'dismiss_outstanding_offers', lambda trip_id, **kw: [])
    _driver(75, 'auto')
    trip = _requested('auto')
    call_command('qa_take_offer', trip=trip.id)
    with pytest.raises(CommandError, match='not waiting for a driver'):
        call_command('qa_take_offer', trip=trip.id)


def test_next_for_rider_waits_for_a_new_trip_and_takes_it(qa, monkeypatch, capsys):
    """For phones: the offer lives 20 s, so the command waits for the rider's next trip."""
    from servers.driver.management.commands import qa_take_offer as cmd

    monkeypatch.setattr(dispatch, 'dismiss_outstanding_offers', lambda trip_id, **kw: [])
    taker = _driver(76, 'auto')
    old = _requested('auto')  # requested before the command started: never taken
    made = []

    def fake_sleep(seconds):
        if not made:
            new = _requested('auto')
            Trip.objects.filter(pk=new.pk).update(user_id=old.user_id)
            made.append(new.pk)

    monkeypatch.setattr(cmd.time, 'sleep', fake_sleep)
    call_command('qa_take_offer', rider_user=old.user_id_id, wait=30, after=0)
    new = Trip.objects.get(pk=made[0])
    old.refresh_from_db()
    assert new.driver_id_id == taker.id and old.driver_id_id is None
    assert f'trip {new.pk} requested' in capsys.readouterr().out


def test_next_for_rider_gives_up_after_the_wait(qa, monkeypatch):
    from servers.driver.management.commands import qa_take_offer as cmd

    clock = iter(range(0, 10_000, 5))
    monkeypatch.setattr(cmd.time, 'monotonic', lambda: next(clock))
    monkeypatch.setattr(cmd.time, 'sleep', lambda s: None)
    with pytest.raises(CommandError, match='No new trip from rider 999'):
        call_command('qa_take_offer', rider_user=999, wait=20)
