"""Vehicle photos through the signed-in API (round 15): servers/driver/vehicle_photos.py.

Who may open a vehicle's photos: the driver who owns or drives it; staff with driver.read and the
driver in scope; whoever may read a fleet, its cars and the cars of drivers it engages now. Everyone
else 404 (riders included), no sign-in 401. No response names the storage. The move to private
storage is idempotent and never deletes when both stores are one bucket.
"""

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from rest_framework.test import APIClient

from base.media import UPLOAD_KINDS
from base.storage_backends import PrivateDocumentStorage
from finance_world import client_for, make_driver, make_rider, operator
from servers.auth_user import photo_storage
from servers.driver import vehicle_photos
from servers.driver.models import Vehicle
from test_fleet_model_1211 import engaged, fleet, fleet_car, owner  # noqa: F401
from test_fleet_partner_cash_1212 import _partner
from test_pricing_module import geo, world  # noqa: F401

pytestmark = pytest.mark.django_db

PHOTO = b'\x89PNG\r\n\x1a\n' + b'vehicle-bytes'
COLUMNS = ('vehicle_pic', 'photo_back', 'photo_left', 'photo_right', 'photo_interior')


@pytest.fixture
def store(tmp_path, monkeypatch):
    fs = FileSystemStorage(location=str(tmp_path), base_url='https://media.storage.test/')
    for column in COLUMNS:
        monkeypatch.setattr(Vehicle._meta.get_field(column), 'storage', fs, raising=False)
    return fs


def _photos(vehicle, store):
    for i, column in enumerate(COLUMNS):
        setattr(vehicle, column, store.save(f'vehicle_pics/{i}' + 'a' * 31 + '.png', ContentFile(PHOTO)))
    vehicle.save(update_fields=list(COLUMNS))
    return vehicle


def _url(vehicle, side='front'):
    return f'/api/v1/driver/vehicles/{vehicle.pk}/photos/{side}/'


def _no_storage_link(response):
    text = response.content.decode('latin-1')
    assert not response.has_header('Location')
    for leak in ('storage.test', 'X-Amz', 'amazonaws', 'r2.cloudflarestorage', 'vehicle_pics/'):
        assert leak not in text and leak not in str(dict(response.items()))


def _streamed(response):
    assert response.status_code == 200, response.content[:200]
    assert response.content == PHOTO
    assert response['Content-Type'] == 'image/png'
    assert response['Cache-Control'] == 'private, no-store'
    assert response['X-Content-Type-Options'] == 'nosniff'
    assert not response.has_header('Location')


def _driver(world, tag):  # noqa: F811
    return make_driver(world.geo, 'IN-TG-HYD', tag, currency='INR', calling='91')


class TestStorage:
    def test_columns_and_upload_kinds_are_private(self):
        for column in COLUMNS:
            assert isinstance(Vehicle._meta.get_field(column).storage, PrivateDocumentStorage)
            assert UPLOAD_KINDS[column]['visibility'] == 'private'

    def test_move_is_idempotent_and_reports_counts(self, tmp_path):
        public = FileSystemStorage(location=str(tmp_path / 'public'))
        private = FileSystemStorage(location=str(tmp_path / 'private'))
        name = public.save('vehicle_pics/' + 'b' * 32 + '.png', ContentFile(PHOTO))
        assert photo_storage.move_to_private([name, 'vehicle_pics/gone.png'], public, private) == {
            'moved': 1, 'already_private': 0, 'missing': 1, 'failed': 0}
        assert not public.exists(name) and private.open(name, 'rb').read() == PHOTO
        assert photo_storage.move_to_private([name], public, private)['already_private'] == 1

    def test_one_shared_store_never_loses_the_file(self, tmp_path):
        """Review of round 14: with no private bucket configured both stores are one bucket."""
        shared = FileSystemStorage(location=str(tmp_path / 'one'))
        same_folder = FileSystemStorage(location=str(tmp_path / 'one'))
        name = shared.save('vehicle_pics/' + 'c' * 32 + '.png', ContentFile(PHOTO))
        for public, private in ((shared, shared), (shared, same_folder)):
            counts = photo_storage.move_to_private([name], public, private)
            assert counts['skipped_same_bucket'] == 1 and counts['moved'] == 0
            assert shared.exists(name) and shared.open(name, 'rb').read() == PHOTO

    def test_run_picks_the_vehicle_columns(self, world, store):  # noqa: F811
        v = _photos(_driver(world, 'RUN').active_vehicle, store)
        names = photo_storage.stored_names(lambda a, m: Vehicle, photo_storage.VEHICLE_COLUMNS)
        assert sorted(names) == sorted(getattr(v, c).name for c in COLUMNS)


class TestAccess:
    def test_owner_driver_opens_every_side(self, world, store):  # noqa: F811
        d = _driver(world, 'OWN')
        v = _photos(d.active_vehicle, store)
        for side in vehicle_photos.SIDES:
            _streamed(client_for(d.user_id).get(_url(v, side)))

    def test_no_sign_in_is_401(self, world, store):  # noqa: F811
        v = _photos(_driver(world, 'ANON').active_vehicle, store)
        r = APIClient().get(_url(v))
        assert r.status_code == 401
        _no_storage_link(r)

    def test_others_get_404(self, world, store):  # noqa: F811
        d = _driver(world, 'OTH')
        v = _photos(d.active_vehicle, store)
        for client in (client_for(_driver(world, 'OTH2').user_id), client_for(make_rider('OTH', '91'))):
            r = client.get(_url(v))
            assert r.status_code == 404
            _no_storage_link(r)

    def test_unknown_side_missing_photo_and_vehicle_are_404(self, world, store):  # noqa: F811
        d = _driver(world, 'MISS')
        v = d.active_vehicle
        c = client_for(d.user_id)
        assert c.get(_url(v)).status_code == 404
        _photos(v, store)
        assert c.get(_url(v, 'roof')).status_code == 404
        assert c.get(f'/api/v1/driver/vehicles/{v.pk + 9999}/photos/front/').status_code == 404

    def test_staff_with_driver_read_in_scope_only(self, world, store):  # noqa: F811
        v = _photos(_driver(world, 'STF').active_vehicle, store)
        _streamed(operator('city_ops_manager', world.geo)[0].get(_url(v)))
        out_of_scope = operator('city_ops_manager', world.geo, scope_code='US-TX-AUS')[0]
        assert out_of_scope.get(_url(v)).status_code == 404

    def test_fleet_reader_sees_its_car_and_engaged_drivers_car(self, world, fleet, store):  # noqa: F811
        car = _photos(fleet_car(world, fleet), store)
        d, e = engaged(world, fleet, 'FLT')
        own = _photos(Vehicle.objects.filter(driver_id=d).first(), store)
        partner = _partner(world, fleet, 41)[0]
        rival = _partner(world, owner(name='Rival'), 42)[0]
        _streamed(partner.get(_url(car)))
        _streamed(partner.get(_url(own)))
        assert rival.get(_url(car)).status_code == 404
        assert rival.get(_url(own)).status_code == 404
        e.status = 'ended'
        e.save(update_fields=['status'])
        assert partner.get(_url(own)).status_code == 404

    def test_a_driver_driving_a_fleet_car_sees_it(self, world, fleet, store):  # noqa: F811
        car = _photos(fleet_car(world, fleet), store)
        d, _e = engaged(world, fleet, 'DRV')
        assert client_for(d.user_id).get(_url(car)).status_code == 404
        d.active_vehicle = car
        d.save(update_fields=['active_vehicle'])
        _streamed(client_for(d.user_id).get(_url(car)))


class TestResponses:
    def test_driver_vehicle_list_and_profile_carry_api_paths(self, world, store):  # noqa: F811
        d = _driver(world, 'LST')
        v = _photos(d.active_vehicle, store)
        c = client_for(d.user_id)
        r = c.get('/api/v1/driver/vehicles/')
        assert r.status_code == 200, r.content[:300]
        row = next(x for x in r.json()['data'] if x['id'] == v.id)
        for column, side in vehicle_photos.COLUMN_SIDES.items():
            assert f'/api/v1/driver/vehicles/{v.pk}/photos/{side}/?v=' in row[column]
        _no_storage_link(r)
        _streamed(c.get(row['photo_back'].split('testserver', 1)[-1]))
        profile = c.get('/api/v1/driver/profile/')
        if profile.status_code == 200:
            _no_storage_link(profile)

    def test_console_vehicle_list_carries_api_paths(self, world, store):  # noqa: F811
        d = _driver(world, 'ADM')
        v = _photos(d.active_vehicle, store)
        r = operator('city_ops_manager', world.geo)[0].get(f'/api/v1/driver/admin/{d.pk}/vehicles/')
        assert r.status_code == 200, r.content[:300]
        row = next(x for x in r.json()['data'] if x['id'] == v.id)
        assert row['vehicle_pic'].startswith(f'/api/v1/driver/vehicles/{v.pk}/photos/front/?v=')
        _no_storage_link(r)

    def test_no_photo_is_null_and_the_tag_changes_with_the_photo(self, world, store):  # noqa: F811
        v = _driver(world, 'TAG').active_vehicle
        assert vehicle_photos.photo_path(v, 'vehicle_pic') is None
        _photos(v, store)
        before = vehicle_photos.photo_path(v, 'vehicle_pic')
        v.vehicle_pic = store.save('vehicle_pics/' + 'd' * 32 + '.png', ContentFile(PHOTO))
        assert vehicle_photos.photo_path(v, 'vehicle_pic') != before
