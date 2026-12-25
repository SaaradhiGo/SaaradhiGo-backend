"""12 Dec: receipt lines add up (no "Booking fee (included above)"), the aggregator licence / US
permit on the legal line (production sends no receipt without a required one), US sales tax only
where the market charges it, and the email header logo."""
from decimal import Decimal
from unittest import mock

import pytest
from django.utils import timezone

from servers.ride import invoice_lines
from tests.test_money_minor_units_parity import _people, market  # noqa: F401

pytestmark = pytest.mark.django_db
D = Decimal


def _trip(market, key='IN', fee_minor=None, total=D('170')):  # noqa: F811
    from servers.ride.models import FarePricing, Trip, TripStatus

    rider, driver = _people()
    done, _ = TripStatus.objects.get_or_create(status_code='completed')
    trip = Trip.objects.create(
        user_id=rider, driver_id=driver, zone=market[key], pickup_lat=17.4, pickup_long=78.4,
        destination_lat=17.4, destination_long=78.4, estimated_fare=total, final_fare=total,
        estimated_distance_km=D('10'), estimated_duration_min=D('20'), surge_multiplier=D('1'),
        requested_vehicle_type=market['vt'], payment_method='cash', status_id=done,
        completed_at=timezone.now())
    FarePricing.objects.create(trip_id=trip, base_fare=D('50'), distance_fare=D('100'), time_fare=D('10'),
                               surge_multiplier=D('1'), total_fare=total, rider_platform_fee_minor=fee_minor)
    return trip


def _html(trip):
    from servers.ride.receipts import _render_receipt_html

    return _render_receipt_html(trip, trip.user_id, 'SG-T-1', D('0'), D('0'), None,
                                currency='USD' if trip.zone.country == 'US' else 'INR')


def _invoice(trip):
    from servers.ride.receipts import receipt_invoice

    return receipt_invoice(trip, total=trip.final_fare, gst_amount=D('0'), currency='INR')


# --- 2. India lines add up ---------------------------------------------------------------------

def test_a_booking_fee_is_its_own_line_and_the_lines_sum_to_the_total(market):  # noqa: F811
    from servers.ride.receipts import _due_rows, _due_rows_pdf

    trip = _trip(market, fee_minor=1000)  # ₹10 inside the ₹170 fare
    inv = _invoice(trip)
    assert [(x['label'], x['amount']) for x in inv['extras']] == [('Booking fee', '10.00')]
    lines = sum(D(x['amount']) for x in inv['lines'] + inv['extras'])
    assert lines == D('170') and invoice_lines.adds_up(inv)
    assert _due_rows(trip, 'INR') == [] and _due_rows_pdf(trip, 'INR') == []
    html = _html(trip)
    assert 'included above' not in html and html.count('Booking fee') == 1


def test_a_daily_plan_trip_with_no_booking_fee_has_no_fee_line(market):  # noqa: F811
    trip = _trip(market, fee_minor=None, total=D('160'))  # daily plan: no booking fee
    inv = _invoice(trip)
    assert inv['extras'] == [] and sum(D(x['amount']) for x in inv['lines']) == D('160')
    assert 'Booking fee' not in _html(trip)


# --- 3. Licence and permit numbers ----------------------------------------------------------

def test_india_legal_line_without_a_licence_off_production(market, settings):  # noqa: F811
    from servers.ride.receipts import _send_receipt_email, aggregator_line

    settings.IS_PRODUCTION = False
    trip = _trip(market)
    line = aggregator_line(trip)
    assert 'is an aggregator under' in line and 'licence' not in line
    receipt = mock.Mock(id=1, sent_to_email='rider@example.com', trip_id=trip, html_body='', pdf_file=None)
    with mock.patch('servers.ride.receipts.send_email', return_value=(True, '')) as send:
        assert _send_receipt_email(receipt)[0] is True
    send.assert_called_once()


def test_india_legal_line_carries_the_configured_licence(market, settings):  # noqa: F811
    from servers.ride.receipts import aggregator_line

    settings.LEGAL_ENTITIES_JSON = '{"IN": {"aggregator_licence_number": "TG-AGG-7"}}'
    assert aggregator_line(_trip(market)) == (
        'DeepTrics Software Solutions Pvt Ltd is a licensed aggregator under the Motor Vehicles '
        'Aggregator Guidelines 2025, licence TG-AGG-7.')


def test_production_holds_an_india_receipt_without_the_licence_then_resends_it(market, settings):  # noqa: F811
    from servers.ride.models import Receipt
    from servers.ride.receipts import issue_receipt

    settings.IS_PRODUCTION = True
    settings.GRIEVANCE_OFFICER_NAME, settings.GRIEVANCE_OFFICER_EMAIL = 'A. Officer', 'g@example.com'
    trip = _trip(market)
    trip.user_id.email = 'rider@example.com'
    trip.user_id.save(update_fields=['email'])
    with mock.patch('servers.ride.receipts.send_email', return_value=(True, '')) as send:
        receipt = issue_receipt(trip)
    send.assert_not_called()
    receipt.refresh_from_db()
    assert receipt.last_sent_at is None
    assert receipt.send_failure_reason == 'aggregator_licence_number_missing:IN'
    assert Receipt.objects.filter(trip_id=trip).count() == 1  # kept for the re-send

    settings.LEGAL_ENTITIES_JSON = '{"IN": {"aggregator_licence_number": "TG-AGG-7"}}'
    with mock.patch('servers.ride.receipts.send_email', return_value=(True, '')) as send:
        issue_receipt(trip, force_resend=True)
    send.assert_called_once()
    receipt.refresh_from_db()
    assert receipt.last_sent_at is not None and 'licence TG-AGG-7' in receipt.html_body


def test_us_permit_is_off_unless_required(market, settings):  # noqa: F811
    from base.legal_entity import receipt_blocked
    from servers.ride.receipts import aggregator_line

    settings.IS_PRODUCTION = True
    trip = _trip(market, 'US', total=D('20.00'))
    assert aggregator_line(trip) == 'This trip was arranged by DeepTrics LLC.'
    assert receipt_blocked('US') == ''
    settings.US_PERMIT_NUMBER_REQUIRED = True
    assert receipt_blocked('US') == 'permit_number_missing:US'
    settings.LEGAL_ENTITIES_JSON = '{"US": {"permit_number": "BOI-TNC-3"}}'
    assert receipt_blocked('US') == ''
    assert aggregator_line(trip) == 'This trip was arranged by DeepTrics LLC, permit BOI-TNC-3.'


# --- 4. US sales tax from the market's rule -----------------------------------------------

def _us_tax(market, enabled):  # noqa: F811
    from servers.pricing.regulation_models import MarketRegulation
    from servers.ride.receipts import _receipt_tax, receipt_invoice

    MarketRegulation.objects.update_or_create(
        country='US', state_code='NY', defaults={'currency': 'USD', 'version': 1, 'sales_tax_enabled': enabled})
    trip = _trip(market, 'US', total=D('24.53'))
    tax = _receipt_tax(trip, trip.final_fare, D('8.875'))['amount']
    inv = receipt_invoice(trip, total=trip.final_fare, gst_amount=tax, currency='USD', tax_percent=D('8.875'))
    return tax, inv


def test_no_us_sales_tax_line_when_the_market_charges_none(market):  # noqa: F811
    tax, inv = _us_tax(market, False)
    assert tax == 0 and inv['tax_shown'] is False and invoice_lines.adds_up(inv)


def test_a_us_sales_tax_line_when_the_market_charges_it(market):  # noqa: F811
    tax, inv = _us_tax(market, True)
    assert tax > 0 and inv['tax_shown'] is True and D(inv['tax']['amount']) == tax
    assert invoice_lines.adds_up(inv)


# --- 1. Email logo ---------------------------------------------------------------------------

@pytest.mark.parametrize('env,market_code,url', [
    ('qa', 'IN', 'https://www.qa.saaradhigo.com/brand/email-logo.png'),
    ('production', 'IN', 'https://www.saaradhigo.com/brand/email-logo.png'),
    ('production', 'US', 'https://www.us.saaradhigo.com/brand/email-logo.png'),
])
def test_the_email_header_shows_the_market_logo(settings, env, market_code, url):
    from base.emails.render import render

    settings.ENVIRONMENT, settings.IS_PRODUCTION = env, env == 'production'
    settings.EMAIL_LOGO_URL = settings.MARKETS_DIRECTORY = ''
    html = render('security.password_changed', country=market_code).html
    assert f'<img src="{url}" alt="SaaradhiGo" width="160" height="32"' in html


def test_the_email_header_falls_back_to_the_wordmark_text(settings):
    from base.emails.render import render

    settings.ENVIRONMENT, settings.IS_PRODUCTION = 'development', False
    settings.EMAIL_LOGO_URL = settings.MARKETS_DIRECTORY = ''
    html = render('security.password_changed', country='IN').html
    assert '<img' not in html and '>SaaradhiGo</p>' in html


def test_production_holds_the_receipt_pdf_while_the_licence_is_blank(market, settings):  # noqa: F811
    """13 Dec (owner): same rule as the email; the app keeps showing the fare."""
    from rest_framework.test import APIClient

    settings.IS_PRODUCTION = True
    settings.GRIEVANCE_OFFICER_NAME, settings.GRIEVANCE_OFFICER_EMAIL = 'A. Officer', 'g@example.com'
    trip = _trip(market)
    client = APIClient()
    client.force_authenticate(trip.user_id)
    url = f'/api/v1/ride/trip/{trip.id}/receipt/pdf/'
    r = client.get(url)
    assert r.status_code == 409 and r.json()['error']['code'] == 'RECEIPT_HELD'

    settings.LEGAL_ENTITIES_JSON = '{"IN": {"aggregator_licence_number": "TG-AGG-7"}}'
    assert client.get(url).status_code != 409          # licence set: the PDF path is open again
    settings.IS_PRODUCTION, settings.LEGAL_ENTITIES_JSON = False, ''
    assert client.get(url).status_code != 409          # off production: never held
