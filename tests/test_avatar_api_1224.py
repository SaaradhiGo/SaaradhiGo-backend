"""Profile photos through the signed-in API (24 Dec 2026, owner): servers/auth_user/avatars.py.

Who may open whose photo: yourself; a rider, the driver of their active or recent trip; whoever
may read a fleet, the drivers it engages. Everyone else 404, no sign-in 401. No response names
the storage: no host, no X-Amz, no Location.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.utils import timezone
from rest_framework.test import APIClient

from finance_world import User, client_for, make_rider, operator
from servers.auth_user import avatars
from servers.ride.models import Trip, TripStatus
from test_fleet_model_1211 import engaged, fleet, owner  # noqa: F401
from test_fleet_partner_cash_1212 import _partner
from test_pricing_module import geo, world  # noqa: F401

pytestmark = pytest.mark.django_db

PHOTO = b'\x89PNG\r\n\x1a\n' + b'avatar-bytes'
PENDING = b'\x89PNG\r\n\x1a\n' + b'pending-bytes'


@pytest.fixture
def store(tmp_path, monkeypatch):
    from servers.driver.models import Driver

    fs = FileSystemStorage(location=str(tmp_path), base_url='https://media.storage.test/')
    monkeypatch.setattr(User._meta.get_field('avatar'), 'storage', fs, raising=False)
    monkeypatch.setattr(Driver._meta.get_field('photo_pending'), 'storage', fs, raising=False)
    return fs


def _give_photo(user, store, body=PHOTO):
    user.avatar = store.save('avatars/' + 'a' * 32 + '.png', ContentFile(body))
    user.save(update_fields=['avatar'])
    return user


def _trip(rider, driver, code='accepted', days_ago=0):
    status, _ = TripStatus.objects.get_or_create(status_code=code)
    trip = Trip.objects.create(
        user_id=rider, driver_id=driver, status_id=status, pickup_lat=Decimal('17.445'),
        pickup_long=Decimal('78.38'), destination_lat=Decimal('17.455'), destination_long=Decimal('78.39'),
        estimated_fare=Decimal('169'), payment_method='cash')
    if days_ago:
        Trip.objects.filter(pk=trip.pk).update(requested_at=timezone.now() - timedelta(days=days_ago))
    return trip


def _url(user, pending=False):
    return f'/api/v1/auth/users/{user.pk}/avatar/' + ('?pending=1' if pending else '')


def _no_storage_link(response):
    text = response.content.decode('latin-1')
    assert not response.has_header('Location')
    for leak in ('storage.test', 'X-Amz', 'avatars/'):
        assert leak not in text and leak not in str(dict(response.items()))


def _streamed(response, body=PHOTO):
    assert response.status_code == 200, response.content[:200]
    assert response.content == body
    assert response['Content-Type'] == 'image/png'
    assert response['Cache-Control'] == 'private, no-store'
    assert response['X-Content-Type-Options'] == 'nosniff'
    assert response['Referrer-Policy'] == 'no-referrer'
    assert not response.has_header('Location')


class TestOwnPhoto:
    def test_you_open_your_own_photo(self, store):
        rider = _give_photo(make_rider('OWN', '91'), store)
        _streamed(client_for(rider).get(_url(rider)))

    def test_no_sign_in_is_401(self, store):
        rider = _give_photo(make_rider('ANON', '91'), store)
        r = APIClient().get(_url(rider))
        assert r.status_code == 401
        _no_storage_link(r)

    def test_no_photo_is_404(self, store):
        rider = make_rider('NONE', '91')
        assert client_for(rider).get(_url(rider)).status_code == 404

    def test_the_profile_gives_the_api_path_not_a_storage_link(self, store):
        rider = _give_photo(make_rider('PROF', '91'), store)
        r = client_for(rider).get('/api/v1/auth/profile/')
        assert r.status_code == 200
        photo = r.json()['data']['avatar']
        assert f'/api/v1/auth/users/{rider.pk}/avatar/?v=' in photo
        _no_storage_link(r)
        _streamed(client_for(rider).get(photo.split('testserver', 1)[-1]))

    def test_the_tag_changes_with_the_photo(self, store):
        rider = _give_photo(make_rider('TAG', '91'), store)
        before = avatars.avatar_path(rider)
        rider.avatar = store.save('avatars/' + 'b' * 32 + '.png', ContentFile(PHOTO))
        assert avatars.avatar_path(rider) != before
        assert avatars.avatar_path(make_rider('NOTAG', '91')) is None


class TestRiderSeesTheirDriver:
    def test_the_rider_of_an_active_trip_sees_the_driver(self, world, fleet, store):  # noqa: F811
        d, _ = engaged(world, fleet, 'RA')
        _give_photo(d.user_id, store)
        rider = make_rider('RA', '91')
        _trip(rider, d)
        r = client_for(rider).get(_url(d.user_id))
        _streamed(r)
        _no_storage_link(r)

    def test_a_trip_from_last_week_still_counts_but_not_from_last_quarter(self, world, fleet, store):  # noqa: F811
        d, _ = engaged(world, fleet, 'RB')
        _give_photo(d.user_id, store)
        recent, old = make_rider('RB1', '91'), make_rider('RB2', '91')
        _trip(recent, d, code='completed', days_ago=7)
        _trip(old, d, code='completed', days_ago=90)
        assert client_for(recent).get(_url(d.user_id)).status_code == 200
        assert client_for(old).get(_url(d.user_id)).status_code == 404

    def test_another_rider_gets_404(self, world, fleet, store):  # noqa: F811
        d, _ = engaged(world, fleet, 'RC')
        _give_photo(d.user_id, store)
        _trip(make_rider('RC1', '91'), d)
        r = client_for(make_rider('RC2', '91')).get(_url(d.user_id))
        assert r.status_code == 404
        _no_storage_link(r)

    def test_the_driver_cannot_open_the_riders_photo(self, world, fleet, store):  # noqa: F811
        d, _ = engaged(world, fleet, 'RD')
        rider = _give_photo(make_rider('RD', '91'), store)
        _trip(rider, d)
        assert client_for(d.user_id).get(_url(rider)).status_code == 404

    def test_the_trip_payload_carries_the_api_path(self, world, fleet, store):  # noqa: F811
        d, _ = engaged(world, fleet, 'RE')
        _give_photo(d.user_id, store)
        rider = make_rider('RE', '91')
        trip = _trip(rider, d)
        r = client_for(rider).get(f'/api/v1/ride/trip/{trip.id}/')
        assert r.status_code == 200, r.content[:300]
        assert f'/api/v1/auth/users/{d.user_id_id}/avatar/?v=' in r.json()['data']['driver_photo_url']
        _no_storage_link(r)

    def test_the_accept_frame_carries_the_api_path(self, world, fleet, store):  # noqa: F811
        from servers.consumers import _driver_photo_url

        d, _ = engaged(world, fleet, 'RF')
        _give_photo(d.user_id, store)
        assert _driver_photo_url(d).startswith(f'/api/v1/auth/users/{d.user_id_id}/avatar/?v=')


class TestPendingPhoto:
    def test_only_the_driver_opens_their_pending_photo(self, world, fleet, store):  # noqa: F811
        d, _ = engaged(world, fleet, 'PA')
        d.photo_pending = store.save('photo_pending/' + 'c' * 32 + '.png', ContentFile(PENDING))
        d.save(update_fields=['photo_pending'])
        rider = make_rider('PA', '91')
        _trip(rider, d)
        _streamed(client_for(d.user_id).get(_url(d.user_id, pending=True)), PENDING)
        assert client_for(rider).get(_url(d.user_id, pending=True)).status_code == 404
        sa, _ = operator('super_admin', world.geo)
        assert sa.get(_url(d.user_id, pending=True)).status_code == 404


class TestFleetReaders:
    def test_fleet_staff_and_its_partner_see_engaged_drivers_others_do_not(self, world, fleet, store):  # noqa: F811
        d, _ = engaged(world, fleet, 'FA')
        _give_photo(d.user_id, store)
        sa, _ = operator('super_admin', world.geo)
        _streamed(sa.get(_url(d.user_id)))
        assert _partner(world, fleet, 1)[0].get(_url(d.user_id)).status_code == 200
        assert _partner(world, owner(name='Rival'), 2)[0].get(_url(d.user_id)).status_code == 404
        assert operator('city_ops_manager', world.geo)[0].get(_url(d.user_id)).status_code == 404

    def test_the_fleet_driver_list_gives_the_api_path(self, world, fleet, store):  # noqa: F811
        d, _ = engaged(world, fleet, 'FB')
        _give_photo(d.user_id, store)
        sa, _ = operator('super_admin', world.geo)
        r = sa.get('/api/v1/fleet/admin/drivers/')
        assert r.status_code == 200, r.content[:300]
        row = next(x for x in r.json()['data'] if x['id'] == d.id)
        assert row['photo_url'].startswith(f'/api/v1/auth/users/{d.user_id_id}/avatar/?v=')
        _no_storage_link(r)


class TestEndedEngagement:
    """Review of #448: an ended engagement keeps no photo access (endpoint and fleet driver list)."""

    def test_the_partner_loses_the_photo_when_the_engagement_ends(self, world, fleet, store):  # noqa: F811
        d, e = engaged(world, fleet, 'FE')
        _give_photo(d.user_id, store)
        partner = _partner(world, fleet, 3)[0]
        assert partner.get(_url(d.user_id)).status_code == 200
        e.status = 'ended'
        e.save(update_fields=['status'])
        assert partner.get(_url(d.user_id)).status_code == 404

    def test_the_driver_list_keeps_the_row_without_the_photo(self, world, fleet, store):  # noqa: F811
        d, e = engaged(world, fleet, 'FF')
        _give_photo(d.user_id, store)
        e.status = 'ended'
        e.save(update_fields=['status'])
        sa, _ = operator('super_admin', world.geo)
        row = next(x for x in sa.get('/api/v1/fleet/admin/drivers/').json()['data'] if x['id'] == d.id)
        assert row['engagement_status'] == 'ended' and row['photo_url'] is None
