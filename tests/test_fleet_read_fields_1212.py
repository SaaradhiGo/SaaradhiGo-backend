"""Read fields for the L3 shift screens and the L5 console: car, fleet, cash collected, trip's fleet."""
import pytest

from finance_world import client_for, make_rider, operator
from servers.fleet import shifts as svc
from servers.ride.models import Trip
from test_driver_active_trip_invariant import _make_trip, _status, accept
from test_fleet_model_1211 import GOOD, engaged, fleet, fleet_car, planned  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401

pytestmark = [pytest.mark.django_db]


def test_driver_shift_has_car_fleet_and_cash_collected(world, fleet):  # noqa: F811
    d, e = engaged(world, fleet)
    car = fleet_car(world, fleet, vt=world.auto)
    shift = svc.check_out(d, GOOD, shift_id=planned(e, car).id)
    trip = _make_trip(make_rider('RF', '91'), world.auto)
    accept(trip, d.user_id)
    Trip.objects.filter(pk=trip.pk).update(payment_method='cash', final_fare_minor=80600,
                                           status_id=_status('completed'))
    card = _make_trip(make_rider('RG', '91'), world.auto)
    Trip.objects.filter(pk=card.pk).update(shift=shift, payment_method='card', final_fare_minor=5000,
                                           status_id=_status('completed'))

    body = client_for(d.user_id).get('/api/v1/fleet/shift/').json()['data']
    row = body['shifts'][0]
    assert row['vehicle']['plate'] == car.vehicle_number and row['vehicle']['fuel_type'] == 'petrol'
    assert row['fleet_owner'] == {'id': fleet.id, 'name': 'Ace Cabs'}
    assert row['cash_collected_minor'] == 80600          # card trip not counted
    assert 'driver' not in row


def test_staff_shift_list_names_the_driver(world, fleet):  # noqa: F811
    d, e = engaged(world, fleet)
    planned(e, fleet_car(world, fleet))
    client, _ = operator('super_admin', world.geo)
    row = client.get('/api/v1/fleet/admin/shifts/').json()['data'][0]
    assert row['driver']['id'] == d.id and row['driver']['name'] == d.user_id.full_name
    assert row['cash_collected_minor'] == 0


def test_admin_trip_detail_shows_shift_and_fleet_owner(world, fleet):  # noqa: F811
    d, e = engaged(world, fleet)
    car = fleet_car(world, fleet, vt=world.auto)
    shift = svc.check_out(d, GOOD, shift_id=planned(e, car).id)
    trip = _make_trip(make_rider('RT', '91'), world.auto)
    accept(trip, d.user_id)
    client, _ = operator('super_admin', world.geo)
    out = client.get(f'/api/v1/ride/admin/trips/{trip.id}/').json()['data']['fleet']
    assert out['shift_id'] == shift.id and out['fleet_owner_name'] == 'Ace Cabs'
    assert out['plate'] == car.vehicle_number and out['shift_status'] == 'active'


def test_admin_trip_detail_fleet_is_null_for_own_car(world):  # noqa: F811
    trip = _make_trip(make_rider('RO', '91'), world.auto)
    client, _ = operator('super_admin', world.geo)
    assert client.get(f'/api/v1/ride/admin/trips/{trip.id}/').json()['data']['fleet'] is None


def test_multipart_check_out_accepts_checklist_and_damage_as_json_text(world, fleet, tmp_path, monkeypatch):  # noqa: F811
    import json

    from django.core.files.storage import FileSystemStorage
    from django.core.files.uploadedfile import SimpleUploadedFile

    from servers.fleet.models import HandoverPhoto, HandoverRecord
    from test_fleet_model_1211 import PNG

    monkeypatch.setattr(HandoverPhoto._meta.get_field('file'), 'storage', FileSystemStorage(location=str(tmp_path)))
    d, e = engaged(world, fleet, 'MP')
    planned(e, fleet_car(world, fleet))
    r = client_for(d.user_id).post('/api/v1/fleet/shift/check-out/', {
        'odometer_km': 7, 'fuel_percent': 60, 'checklist': json.dumps({'Tyres': 'ok'}),
        'damage': json.dumps([{'ref': 'd1', 'notes': 'scratch rear door'}]),
        'photo_front': SimpleUploadedFile('f.png', PNG, 'image/png'),
        'damage_d1': SimpleUploadedFile('d.png', PNG, 'image/png')}, format='multipart')
    assert r.status_code == 200, r.content[:300]
    rec = HandoverRecord.objects.get()
    assert rec.checklist == {'Tyres': 'ok'} and rec.damage == [{'ref': 'd1', 'notes': 'scratch rear door'}]
    assert HandoverPhoto.objects.filter(kind='damage', damage_ref='d1').count() == 1


def test_bad_json_text_is_still_refused(world, fleet):  # noqa: F811
    d, e = engaged(world, fleet, 'BJ')
    planned(e, fleet_car(world, fleet))
    r = client_for(d.user_id).post('/api/v1/fleet/shift/check-out/', {
        'odometer_km': 7, 'fuel_percent': 60, 'checklist': 'not json'}, format='multipart')
    assert r.status_code == 400 and 'INVALID_CHECKLIST' in r.content.decode()


def test_engagement_names_the_fleet_and_shift_carries_currency(world, fleet):  # noqa: F811
    d, e = engaged(world, fleet, 'EN')
    planned(e, fleet_car(world, fleet))
    body = client_for(d.user_id).get('/api/v1/fleet/shift/').json()['data']
    assert body['engagement']['fleet_owner_name'] == 'Ace Cabs'
    assert body['shifts'][0]['currency'] == 'INR'
