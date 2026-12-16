"""16 Dec: a receipt is issued and emailed once, when payment is final (card captured, cash
confirmed), and reads "Paid by card" / "Paid in cash". Also: QA's sample licence and the vehicle colour."""
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core import mail

from servers.pricing.models import ServiceZone
from servers.ride.models import Receipt
from servers.ride.tasks import issue_receipt_for_trip
from tests.test_usa_payments_1114 import _trip, world  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db
LOCMEM = 'django.core.mail.backends.locmem.EmailBackend'


@pytest.fixture
def outbox(settings):
    settings.EMAIL_BACKEND = LOCMEM
    settings.AUTH_EMAIL_ALLOWLIST = ['rider@example.test']
    mail.outbox = []
    return mail.outbox


def _run_now():
    return mock.patch.object(issue_receipt_for_trip, 'delay', side_effect=lambda tid: issue_receipt_for_trip.run(tid))


def _walk(world, outbox, django_capture_on_commit_callbacks, method, zone_code, words, not_yet):
    trip = _trip(world)
    trip.zone = ServiceZone.objects.get(code=zone_code)
    trip.payment_method, trip.payment_status = method, 'pending'
    trip.save()
    with _run_now():
        # Trip completion queues the job; payment is not final, so nothing is issued or sent.
        assert 'waiting' in issue_receipt_for_trip.run(trip.id)
        assert not Receipt.objects.filter(trip_id=trip).exists() and not outbox
        with django_capture_on_commit_callbacks(execute=True):
            trip.payment_status = 'completed'
            trip.save(update_fields=['payment_status'])
        assert Receipt.objects.filter(trip_id=trip).count() == 1 and len(outbox) == 1
        body = outbox[0].body + ''.join(c for c, _ in (outbox[0].alternatives or []))
        assert words in body and not_yet not in body
        # Saving again, or the completion job running late, sends nothing more.
        with django_capture_on_commit_callbacks(execute=True):
            trip.save(update_fields=['payment_status'])
        issue_receipt_for_trip.run(trip.id)
        assert len(outbox) == 1 and Receipt.objects.filter(trip_id=trip).count() == 1


def test_us_card_receipt_waits_for_the_capture(world, outbox, django_capture_on_commit_callbacks):  # noqa: F811
    _walk(world, outbox, django_capture_on_commit_callbacks, 'card', 'US-ID-TV', 'Paid by card', 'Payment in progress')


def test_india_cash_receipt_waits_for_the_driver_to_confirm(world, outbox, django_capture_on_commit_callbacks):  # noqa: F811
    _walk(world, outbox, django_capture_on_commit_callbacks, 'cash', 'IN-TG-HYD', 'Paid in cash', 'To pay in cash')


def test_vehicle_colour_is_capitalised():
    from servers.ride.receipts import vehicle_line
    v = SimpleNamespace(color='silver', brand='Hyundai', model='Aura', vehicle_number='TS09QT0059')
    assert vehicle_line(v).startswith('Silver Hyundai Aura')
    assert vehicle_line(SimpleNamespace(color='', brand='Hyundai', model='Aura', vehicle_number='')) == 'Hyundai Aura'


def test_qa_prints_the_licensed_wording_with_a_sample_number_and_production_does_not(settings):
    from servers.ride.receipts import aggregator_line
    settings.LEGAL_ENTITIES_JSON = ''
    settings.QA_SAMPLE_AGGREGATOR_LICENCE = 'SAMPLE-QA-MVAG-0001'
    assert 'licensed aggregator' in aggregator_line(None) and 'SAMPLE-QA-MVAG-0001' in aggregator_line(None)
    settings.QA_SAMPLE_AGGREGATOR_LICENCE = ''
    assert 'licensed aggregator' not in aggregator_line(None)
    from base.legal_entity import receipt_blocked
    settings.IS_PRODUCTION = True
    assert receipt_blocked('IN')  # still refused while no real licence is set
