"""24 Dec (owner): receipts open in the app; no storage (S3) link ever reaches an app or a person.

GET /ride/trip/<id>/receipt/file/ streams the PDF to the trip's rider or driver, or console staff;
everyone else gets the same 404 as for a trip that does not exist. The JSON endpoint, the console
trip detail and the receipt email carry no storage URL.
"""
import json
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.storage import FileSystemStorage
from rest_framework.test import APIClient

from servers.driver.models import Driver
from servers.rider.models import Rider
from tests.test_phase0_extras import _make_completed_trip

# A storage that hands out S3-looking links, so a leak would show up in the assertions.
S3_BASE = 'https://qa-bucket.s3.amazonaws.com/receipts/'


@pytest.fixture
def s3_like(tmp_path):
    from servers.ride.models import Receipt
    local = FileSystemStorage(location=str(tmp_path), base_url=S3_BASE)
    with patch.object(Receipt._meta.get_field('pdf_file'), 'storage', local):
        yield


@pytest.fixture
def issued(auth_client_rider, auth_client_driver, settings, s3_like):
    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    rider_client, rider_user = auth_client_rider
    rider_user.email = 'rider@example.test'
    rider_user.save(update_fields=['email'])
    driver_client, driver_user = auth_client_driver
    trip = _make_completed_trip(rider_user, driver_user)
    from servers.ride.receipts import issue_receipt
    issue_receipt(trip)
    return trip, rider_client, driver_client


def _stranger(role, phone):
    user = get_user_model().objects.create_user(phone_number=phone, role=role)
    (Rider if role == 'rider' else Driver).objects.create(user_id=user)
    client = APIClient()
    client.force_authenticate(user)
    return client


def _no_storage_link(text):
    assert 'amazonaws' not in text and S3_BASE not in text and 's3.' not in text, text


@pytest.mark.django_db
@pytest.mark.parametrize('who', ['rider', 'driver'])
def test_the_trips_rider_and_driver_get_the_pdf_bytes(issued, who):
    trip, rider_client, driver_client = issued
    client = rider_client if who == 'rider' else driver_client
    r = client.get(f'/api/v1/ride/trip/{trip.id}/receipt/file/')
    assert r.status_code == 200, r.content
    assert r['Content-Type'] == 'application/pdf'
    assert r.content.startswith(b'%PDF')
    assert r['Content-Disposition'].startswith('inline; filename="') and '/' not in r['Content-Disposition']
    assert 'no-store' in r['Cache-Control']
    _no_storage_link(json.dumps(dict(r.headers)))


@pytest.mark.django_db
@pytest.mark.parametrize('role,phone', [('rider', '+919000000001'), ('driver', '+919000000002')])
def test_anyone_else_gets_the_same_answer_as_a_missing_trip(issued, role, phone):
    trip, _, _ = issued
    client = _stranger(role, phone)
    theirs = client.get(f'/api/v1/ride/trip/{trip.id}/receipt/file/')
    missing = client.get('/api/v1/ride/trip/987654/receipt/file/')
    assert theirs.status_code == missing.status_code == 404
    assert theirs.json()['error']['code'] == missing.json()['error']['code']
    assert b'%PDF' not in theirs.content


@pytest.mark.django_db
def test_signed_out_gets_nothing(issued):
    trip, _, _ = issued
    r = APIClient().get(f'/api/v1/ride/trip/{trip.id}/receipt/file/')
    assert r.status_code == 401 and b'%PDF' not in r.content


@pytest.mark.django_db
def test_the_json_endpoint_sends_no_storage_link(issued):
    trip, rider_client, driver_client = issued
    r = rider_client.get(f'/api/v1/ride/trip/{trip.id}/receipt/pdf/')
    assert r.status_code == 200, r.content
    body = r.json()['data']
    assert 'pdf_url' not in body
    assert body['file_path'] == f'/ride/trip/{trip.id}/receipt/file/'
    _no_storage_link(r.content.decode())
    # The facts endpoint stays rider-only, as before.
    assert driver_client.get(f'/api/v1/ride/trip/{trip.id}/receipt/pdf/').status_code == 404


@pytest.mark.django_db
def test_console_trip_detail_sends_no_storage_link(issued, auth_client_admin):
    trip, _, _ = issued
    admin_client, _ = auth_client_admin
    r = admin_client.get(f'/api/v1/ride/admin/trips/{trip.id}/')
    assert r.status_code == 200, r.content
    receipts = r.json()['data']['receipts']
    assert receipts and receipts[0]['pdf_available'] is True
    assert receipts[0]['pdf_path'] == f'/ride/trip/{trip.id}/receipt/file/'
    assert 'pdf_url' not in receipts[0]
    _no_storage_link(r.content.decode())
    # The PDF carries the rider's name and addresses unmasked: staff must ask to reveal it, and
    # each opening leaves one audit row (the console export rule).
    from servers.admin_audit.models import AdminAuditLog
    plain = admin_client.get(f'/api/v1/ride/trip/{trip.id}/receipt/file/')
    assert plain.status_code == 403 and plain.json()['error']['code'] == 'REVEAL_REQUIRED'
    before = AdminAuditLog.objects.filter(action='pii_export_revealed').count()
    file = admin_client.get(f'/api/v1/ride/trip/{trip.id}/receipt/file/?reveal=1')
    assert file.status_code == 200 and file.content.startswith(b'%PDF')
    assert AdminAuditLog.objects.filter(action='pii_export_revealed').count() == before + 1


@pytest.mark.django_db
def test_the_receipt_email_attaches_the_pdf_and_links_nowhere_near_storage(issued):
    assert len(mail.outbox) == 1
    msg = mail.outbox[0]
    _no_storage_link(msg.body)
    for content, _mime in getattr(msg, 'alternatives', []):
        _no_storage_link(content)
    assert any(a[2] == 'application/pdf' for a in msg.attachments)


@pytest.mark.django_db
def test_the_receipt_is_never_issued_to_the_riders_phone_number(auth_client_rider):
    """24 Dec review: a rider with no name was "issued to" their phone number, and the trip's
    driver can now open the PDF. The name the PDF and the invoice use falls back to "Rider"."""
    from servers.ride.receipts import _rider_name
    _, rider_user = auth_client_rider
    rider_user.full_name = ''
    rider_user.save(update_fields=['full_name'])
    assert _rider_name(rider_user) == 'Rider'
    rider_user.full_name = 'Ananya Reddy'
    assert _rider_name(rider_user) == 'Ananya Reddy'


@pytest.mark.django_db
def test_a_driver_moved_off_the_trip_or_a_trip_without_driver_gets_404(issued):
    trip, _, driver_client = issued
    from servers.ride.models import Trip
    other = get_user_model().objects.create_user(phone_number='+919000000003', role='driver')
    Driver.objects.create(user_id=other)
    Trip.objects.filter(pk=trip.pk).update(driver_id=other.driver)
    assert driver_client.get(f'/api/v1/ride/trip/{trip.id}/receipt/file/').status_code == 404
    Trip.objects.filter(pk=trip.pk).update(driver_id=None)
    assert driver_client.get(f'/api/v1/ride/trip/{trip.id}/receipt/file/').status_code == 404
