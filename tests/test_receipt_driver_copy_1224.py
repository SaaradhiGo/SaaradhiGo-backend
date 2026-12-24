"""24 Dec (owner, round 12): the driver's receipt copy greets the driver, never "Hi <rider name>".

The stored PDF and the email are the rider's and still greet the rider; the driver's copy is made on
demand by GET /ride/trip/<id>/receipt/file/ and is not stored.
"""
import pytest
from django.core import mail
from django.core.files.storage import FileSystemStorage
from unittest.mock import patch

from tests.test_phase0_extras import _make_completed_trip


@pytest.fixture
def greetings(monkeypatch):
    """Every paragraph the PDF builder writes, in order."""
    from reportlab import platypus

    seen = []

    class Spy(platypus.Paragraph):
        def __init__(self, text, *args, **kwargs):
            seen.append(str(text))
            super().__init__(text, *args, **kwargs)

    monkeypatch.setattr(platypus, 'Paragraph', Spy)
    return seen


@pytest.fixture
def trip(auth_client_rider, auth_client_driver, settings, tmp_path):
    from servers.ride.models import Receipt
    from servers.ride.receipts import issue_receipt

    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    rider_client, rider_user = auth_client_rider
    driver_client, driver_user = auth_client_driver
    rider_user.full_name, rider_user.email = 'Ananya Reddy', 'rider@example.test'
    rider_user.save(update_fields=['full_name', 'email'])
    driver_user.full_name = 'Ravi Kumar Yadav'
    driver_user.save(update_fields=['full_name'])
    with patch.object(Receipt._meta.get_field('pdf_file'), 'storage', FileSystemStorage(location=str(tmp_path))):
        t = _make_completed_trip(rider_user, driver_user)
        issue_receipt(t)
        yield t, rider_client, driver_client


@pytest.mark.django_db
def test_the_driver_copy_greets_the_driver_and_is_not_stored(trip, greetings):
    from servers.ride.models import Receipt

    t, _, driver_client = trip
    stored = Receipt.objects.get(trip_id=t).pdf_file.name
    greetings.clear()
    r = driver_client.get(f'/api/v1/ride/trip/{t.id}/receipt/file/')
    assert r.status_code == 200 and r.content.startswith(b'%PDF')
    assert 'Hi Ravi,' in greetings
    assert not any('Ananya' in g and g.startswith('Hi ') for g in greetings), greetings
    assert not any('Thanks for riding' in g for g in greetings)
    assert Receipt.objects.get(trip_id=t).pdf_file.name == stored


@pytest.mark.django_db
def test_the_rider_copy_and_the_email_still_greet_the_rider(trip, greetings):
    t, rider_client, _ = trip
    assert len(mail.outbox) == 1 and mail.outbox[0].to == ['rider@example.test']
    assert 'Hi Ananya' in mail.outbox[0].body
    r = rider_client.get(f'/api/v1/ride/trip/{t.id}/receipt/file/')
    assert r.status_code == 200 and r.content.startswith(b'%PDF')
    # The stored rider PDF is served as made; render it again to read its greeting.
    from servers.ride.models import Receipt
    from servers.ride.receipts import _build_receipt_pdf
    greetings.clear()
    _build_receipt_pdf(Receipt.objects.get(trip_id=t))
    assert 'Hi Ananya,' in greetings and not any(g.startswith('Hi Ravi') for g in greetings)


@pytest.mark.django_db
def test_a_driver_without_a_name_gets_a_neutral_trip_receipt(trip, greetings):
    from servers.ride.models import Receipt
    from servers.ride.receipts import _build_receipt_pdf

    t, _, _ = trip
    user = t.driver_id.user_id
    user.full_name = ''
    user.save(update_fields=['full_name'])
    greetings.clear()
    assert _build_receipt_pdf(Receipt.objects.get(trip_id=t), reader='driver')
    assert 'Trip receipt' in greetings and not any(g.startswith('Hi ') for g in greetings)
