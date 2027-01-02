"""Trip receipt generation + email dispatch.

A receipt is generated when a trip transitions to `completed`. Rule:

  * receipt_number is a gap-free series per legal entity (24 Nov): DTS/<FY>/NNNNNN, DTL/<year>/NNNNNN;
    receipts issued before keep their old SG-<YYYYMM>-<trip>-v<n> numbers
  * html_body snapshots the rendered email at issue-time so a re-send
    months later sends the exact same content (auditable).
  * GST is captured from the trip's effective RateCard at issue time
    (snapshot); future RateCard changes do not retroactively alter
    historical receipts.
  * Email is best-effort; if SES is down, the receipt row still gets
    saved with a `send_failure_reason` so support can resend.

Section 31 of the CGST Act 2017 requires us to issue an invoice for
every taxable supply. This implementation produces one. The PDF
flavour is a Phase-1 follow-up; HTML email is sufficient for Phase-0
and saves us a wkhtmltopdf / weasyprint dependency.
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Optional

from django.conf import settings
from base.emails.render import market_of, reply_to_for
from servers.notifications.direct.email import send_email
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape
from base.countries import get_country
from base.money import (
    DEFAULT_CURRENCY, currency_for_trip, quantize, whole_units,
)
from base.money import format_money as _format_money

logger = logging.getLogger(__name__)


def format_money(amount, currency=DEFAULT_CURRENCY, with_symbol=True):
    """An amount on a receipt (PDF, email, web): the shared rule, always with the currency sign
    (owner, 10 and 12 Dec: never a bare number), so `with_symbol` is ignored."""
    return _format_money(Decimal(str(amount if amount is not None else 0)), currency)


def amount_heading(currency):
    """The amount column's heading: "Amount" everywhere, as every amount carries its currency sign."""
    return 'Amount'


# ---------------------------------------------------------------------------
# HTML template
# ---------------------------------------------------------------------------
# A simple, table-based receipt that renders identically in most email
# clients (Gmail, Outlook, Apple Mail). Intentionally minimal CSS so
# we do not depend on a styling pipeline.


def _demand_line(multiplier):
    """The dynamic multiplier's line (MVAG 2025 disclosure): never the word "surge"."""
    from servers.pricing.regulation import demand_label

    return demand_label(Decimal(str(multiplier))) or 'Demand multiplier'


def _due_lines_and_charged(trip):
    """`(lines, charged)`: the cancellation fees this trip carried (MVAG 2025) and, when there are
    any and no promo line will state it, the amount charged; else `([], None)`."""
    try:
        from servers.promotions import rider_promos
        from servers.ride.cancellation_penalty import due_lines

        lines = due_lines(trip)
        if not lines:
            return [], None
        return lines, (None if promo_lines(trip) else rider_promos.payable(trip))
    except Exception:  # noqa: BLE001 - a receipt must still render
        logger.exception('cancellation fee receipt lines failed for trip=%s',
                         getattr(trip, 'pk', None))
        return [], None


def _due_rows(trip, currency):
    # 12 Dec: no "Booking fee (included above)" row; the fee is its own line in the fare (invoice_lines).
    lines, charged = _due_lines_and_charged(trip)
    rows = [{'label': label, 'amount': f'+{format_money(amount, currency)}'} for label, amount in lines]
    if charged is not None:
        rows.append({'label': 'Amount charged', 'amount': format_money(charged, currency), 'bold': True})
    return rows


def _due_rows_pdf(trip, currency):
    lines, charged = _due_lines_and_charged(trip)
    rows = [
        [label, '+' + format_money(amount, currency, with_symbol=False)] for label, amount in lines]
    if charged is not None:
        rows.append(['Amount charged', format_money(charged, currency, with_symbol=False)])
    return rows


def _brand():
    """The customer-facing product name.

    Read from settings rather than hardcoded. This file used to name two different
    brands in the same document: the HTML heading said "SaaradhiGo / VahanGo" and the
    body thanked the rider for riding with VahanGo.

    A helper rather than an inline getattr so the value can be interpolated without
    nesting quotes inside an f-string.
    """
    return getattr(settings, 'PLATFORM_BRAND_NAME', 'SaaradhiGo')


def _entity(trip=None):
    from base import legal_entity
    return legal_entity.entity_for_trip(trip) if trip is not None else legal_entity.entity()


def _legal_entity(trip=None):
    """The entity operating the trip's market (base/legal_entity.py, 13 Nov), not the brand."""
    return _entity(trip).get('legal_name', '')


def aggregator_line(trip=None):
    """The issuer statement. India: the MVAG 2025 aggregator statement. Elsewhere: who arranged it."""
    from base import legal_entity
    from base.legal_entity import licence_text
    e = _entity(trip)
    who = e.get('legal_name', '')
    licence = licence_text(e)
    if e['country'] != 'IN':
        return (f'This trip was arranged by {who}' + (f', {licence}.' if licence else '.')) if who else ''
    grievance = legal_entity.grievance_line('IN')
    tail = f' {grievance}.' if grievance else ''
    if who and licence:  # 12 Dec: the licence number, once configured
        return f'{who} is a licensed aggregator under the Motor Vehicles Aggregator Guidelines 2025, {licence}.' + tail
    return (f'{who} is an aggregator' if who else 'This trip was arranged by an aggregator') + (
        ' under the Motor Vehicles Aggregator Guidelines 2025 issued by the Ministry of Road '
        'Transport & Highways, Government of India.') + tail


def tax_shown_for(trip, gst_amount=None):
    """Does this rider document carry tax lines? Yes when the market's entity is GST-registered
    (or the tax is additive), and for a receipt already issued with tax (it stays what it was)."""
    from base import legal_entity
    if gst_amount not in (None, '') and Decimal(str(gst_amount)) != 0:
        return True
    return legal_entity.tax_shown(getattr(trip, 'zone', None))


def document_title(invoice):
    """'Tax invoice' with GST; 'Receipt' without (13 Nov)."""
    return 'Tax invoice' if invoice.get('tax_shown', True) else 'Receipt'


def receipt_invoice(trip, *, total, gst_amount, currency, fare_pricing=None, tax_percent=None):
    """The invoice lines (servers/ride/invoice_lines.py) for this trip's receipt amounts."""
    from types import SimpleNamespace
    from servers.ride import invoice_lines
    if fare_pricing is None:
        from servers.ride.models import FarePricing
        fare_pricing = FarePricing.objects.filter(trip_id=trip).order_by('-id').first()
    shown = tax_shown_for(trip, gst_amount)
    if not shown:
        tax_percent, gst_amount = Decimal('0'), Decimal('0')
    elif tax_percent is None:
        tax_percent = _resolve_tax_rate(trip)
    label = get_country(getattr(getattr(trip, 'zone', None), 'country', None)).tax_label
    invoice = invoice_lines.from_receipt(
        trip, SimpleNamespace(total_fare=total, gst_amount=gst_amount, currency=currency),
        fare_pricing, tax_percent, label)
    invoice['tax_shown'] = shown
    invoice['title'] = document_title(invoice)
    if (getattr(getattr(trip, 'zone', None), 'country', '') or '').upper() == 'US':
        invoice = us_receipt(trip, invoice)
    return with_refunds(trip, invoice)


def with_refunds(trip, invoice):
    """15 Nov: each refund sent on the trip, then what the rider was charged net of them."""
    from base.market_dates import full_date
    from base.market_time import trip_timezone
    from base.money import from_minor
    from servers.ride.models import TripMoneyAction

    try:
        rows = list(TripMoneyAction.objects.filter(trip=trip, kind=TripMoneyAction.REFUND,
                                                   status=TripMoneyAction.COMPLETED).order_by('created_at', 'id'))
    except Exception:  # noqa: BLE001 - a receipt never fails for want of its refunds
        logger.exception('refunds for receipt failed trip=%s', getattr(trip, 'pk', None))
        rows = []
    if not rows:
        return invoice
    country = (getattr(getattr(trip, 'zone', None), 'country', '') or 'IN').upper()
    tz = trip_timezone(trip)
    refunds = [{'label': 'Refunded to your wallet' if r.method == TripMoneyAction.WALLET_CREDIT
                else 'Refunded to your card',
                'amount': str(from_minor(r.amount_minor, r.currency)),
                'date': full_date(r.created_at.astimezone(tz), country)} for r in rows]
    charged = Decimal(invoice.get('total_charged') or invoice['total'])
    net = charged - sum((Decimal(x['amount']) for x in refunds), Decimal('0'))
    return {**invoice, 'refunds': refunds, 'net_charged': str(max(net, Decimal('0')))}


def _refund_rows(invoice, currency):
    if not invoice.get('refunds'):
        return []
    rows = [{'label': f'{x["label"]} · {x["date"]}', 'amount': f'-{format_money(Decimal(x["amount"]), currency)}'}
            for x in invoice['refunds']]
    return rows + [{'label': 'Net charged', 'amount': format_money(Decimal(invoice['net_charged']), currency),
                    'bold': True}]


def us_receipt(trip, invoice):
    """A US rider's receipt (Srini's ruling, 14 Nov; text only, no amount changes): titled
    "Receipt", no taxable value, and the lines Fare, Booking fee, Tip, Total charged. A sales tax
    line appears only if a tax was charged. India keeps its receipt or tax invoice rules."""
    total = Decimal(invoice['total'])
    fee = sum((Decimal(x['amount']) for x in invoice['extras'] if x['code'] == 'per_trip_fee'), Decimal('0'))
    others = [dict(x) for x in invoice['extras'] if x['code'] != 'per_trip_fee']
    tax = Decimal(invoice['tax']['amount'] or '0')
    fare = total - fee - tax - sum((Decimal(x['amount']) for x in others), Decimal('0'))
    tip = Decimal('0')
    try:
        t = trip.tips.filter(status='succeeded').first()
        if t is not None:
            from base.money import from_minor
            tip = from_minor(t.amount_minor, t.currency)
    except Exception:  # noqa: BLE001 - a receipt never fails for want of a tip
        logger.exception('tip lookup for receipt failed trip=%s', getattr(trip, 'pk', None))
    extras = others + ([{'code': 'per_trip_fee', 'label': 'Booking fee', 'amount': str(fee)}] if fee else [])
    # Round 21: the waiting charge keeps its own line (it went into "Fare"); it is the driver's.
    waiting = [dict(x) for x in invoice.get('lines', []) if x.get('code') == 'waiting']
    fare -= sum((Decimal(x['amount']) for x in waiting), Decimal('0'))
    # Round 22 (review): a cancellation fee carried from an earlier trip is charged with this one, so it
    # is a line above "Total charged" and counts in it (it was listed below the total and left out).
    dues = _us_due_extras(trip)
    extras += dues
    return {**invoice,
            'title': 'Receipt',
            'lines': [{'code': 'fare', 'label': 'Fare', 'amount': str(fare)}] + waiting,
            'taxable': None,
            'tax_shown': tax != 0,
            'extras': extras,
            'tip': str(tip) if tip else None,
            'total_charged': str(total + tip + sum((Decimal(x['amount']) for x in dues), Decimal('0'))),
            'charges': card_charges(trip),
            'market': 'US'}


def _us_due_extras(trip):
    try:
        from servers.ride.cancellation_penalty import due_lines

        return [{'code': 'cancellation_fee', 'label': label, 'amount': str(amount)} for label, amount in due_lines(trip)]
    except Exception:  # noqa: BLE001 - a receipt must still render
        logger.exception('cancellation fee lines for US receipt failed trip=%s', getattr(trip, 'pk', None))
        return []


def card_charges(trip):
    """Round 22 (owner): when the card hold did not cover the fare (waiting above the quote, or a
    cancellation fee carried from an earlier trip), the rest is a second charge; the receipt lists each charge under the total. Empty for one charge."""
    from base.money import from_minor
    from servers.payments.models import Payment

    try:
        rows = list(Payment.objects.filter(trip_id=trip, status='completed', method='online')
                    .order_by('created_at', 'id'))
    except Exception:  # noqa: BLE001 - a receipt never fails for want of its charges
        logger.exception('charges for receipt failed trip=%s', getattr(trip, 'pk', None))
        return []
    if len(rows) < 2:
        return []
    try:
        from servers.ride.cancellation_penalty import dues_minor
        dues = dues_minor(trip)
    except Exception:  # noqa: BLE001
        dues = 0
    out = []
    for p in rows:
        if p.purpose == Payment.REMAINDER:
            # What the second charge covers: the carried fee is charged last, so a second charge no larger
            # than the fee is the fee alone (review nit: do not name waiting the hold already covered).
            if dues and p.amount_minor <= dues:
                why = 'cancellation fee'
            else:
                why = ' and '.join(w for w, v in (('waiting', trip.waiting_minor), ('cancellation fee', dues)) if v)
            label = f'Second charge: {why}' if why else 'Second charge'
        else:
            label = 'Charged at trip end'
        out.append({'label': label, 'amount': str(from_minor(p.amount_minor, p.currency or trip.currency))})
    return out


def invoice_tax_label(invoice):
    """'GST 5% (included)' or 'Sales tax 8.875%'."""
    tax = invoice['tax']
    return f"{tax['label']} {tax['percent']}%" + (' (included)' if tax['included'] else '')


def vehicle_line(v):
    """'White Maruti Suzuki Dzire · TS 09 QT 0059' (11 Nov), the same on the screen and the PDF."""
    if v is None:
        return ''
    colour = str(getattr(v, 'color', '') or '').strip()
    colour = colour[:1].upper() + colour[1:]  # 16 Dec: "Silver Hyundai Aura", not "silver"
    car = ' '.join(str(x) for x in (colour, getattr(v, 'brand', ''),
                                    getattr(v, 'model', '')) if x)
    from servers.driver.plates import display_plate
    return ' · '.join(x for x in (car, display_plate(getattr(v, 'vehicle_number', ''))) if x)


def _issuer_html_line(trip):
    c = company_lines(trip)
    return ' · '.join(x for x in (c['name'], c['address'], f"CIN {c['cin']}" if c['cin'] else '',
                                  f"GSTIN {c['gstin']}" if c['gstin'] else '') if x)


def company_lines(trip=None):
    """The issuer: the trip market's entity. Address, CIN and GSTIN only when configured; no GSTIN
    while the entity is not GST-registered."""
    e = _entity(trip)
    return {'name': e.get('legal_name', ''), 'address': e.get('registered_address', ''),
            'gstin': e.get('gstin', '') if e.get('gst_registered') else '',
            'cin': e.get('cin', ''), 'support_email': e.get('support_email', ''),
            'support_phone': e.get('support_phone', '')}


def _email_name(rider):
    """The greeting's name (16 Dec): the first name only, never the phone number; the renderer
    falls back to "Hi there," when there is none."""
    from base.emails.render import first_name

    return first_name(getattr(rider, 'full_name', ''))


def _receipt_day(trip, when):
    """The subject's date and time in the trip's zone: "16 Dec, 3:49 PM" (India) or "Dec 16, 3:23 PM" (USA)."""
    from base.market_dates import day_time
    from base.market_time import trip_timezone

    return day_time(when.astimezone(trip_timezone(trip)), getattr(getattr(trip, 'zone', None), 'country', None))


def _rider_name(rider):
    """The name the receipt is issued to. Never the phone number (24 Dec review): the trip's driver
    can open the PDF too, and no driver screen or file ever shows a rider's number."""
    return getattr(rider, 'full_name', '') or 'Rider'


def _total_fare(trip):
    """What the receipt charges. A platform-funded operator end charged 0, which the usual
    `final_fare or estimated_fare` would read as "no final fare" and show the quote."""
    if getattr(trip, 'end_rule', '') == 'platform_funded':
        return Decimal('0.00')
    return trip.final_fare or trip.estimated_fare or Decimal('0.00')


def promo_lines(trip):
    """`[(label, discount, charged)]` for a trip that held a promo, else []. The receipt's total
    stays the FULL fare (that is what the driver's earnings are computed on); the discount is
    platform-funded and the rider is charged the fare less it (module 12)."""
    try:
        from servers.promotions import rider_promos
        from servers.ride.models import PromoRedemption

        discount = rider_promos.discount_minor(trip)
        if not discount:
            return []
        redemption = (PromoRedemption.objects.filter(trip=trip).select_related('promo')
                      .order_by('-id').first())
        label = f'Promo discount ({redemption.promo.code})' if redemption else 'Promo discount'
        return [(label, rider_promos.dec(discount, trip.currency),
                 rider_promos.payable(trip))]
    except Exception:  # noqa: BLE001 - a receipt must still render
        logger.exception('promo receipt lines failed for trip=%s', getattr(trip, 'pk', None))
        return []


def operator_end_note(trip):
    """The extra receipt line for a trip an operator ended, or ''."""
    from servers.ride.operator_end import PLATFORM_FUNDED, RECEIPT_NOT_CHARGED_LINE

    rule = getattr(trip, 'end_rule', '')
    if rule == PLATFORM_FUNDED:
        return RECEIPT_NOT_CHARGED_LINE
    if rule:
        return 'Ended by SaaradhiGo support: the fare is for the distance driven.'
    return ''


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

def _get_active_rate_card_for_trip(trip):
    """Best-effort rate card lookup; returns None when no zone or card
    matches (legacy trips before the multi-city work). Caller should
    fall back to defaults in that case."""
    try:
        from servers.pricing.services import find_zone_for_point, get_active_rate_card

        # Prefer the zone STAMPED ON THE TRIP over re-deriving it from the
        # pickup coordinates.
        #
        # The trip records the zone its pickup fell in, for exactly this reason:
        # re-running a point-in-polygon lookup against today's zone table means a
        # re-parented zone, a changed boundary or a deactivated zone silently
        # changes the tax rate on a receipt for a ride that happened months ago.
        # A receipt is a legal document; the rate it shows must be the rate that
        # was charged, which is a fact about the trip and not a lookup.
        #
        # Same reasoning as the already-stored `zone_code` and
        # `rate_card_version`. The coordinate lookup stays as a fallback for
        # legacy trips written before the zone column existed.
        zone = getattr(trip, 'zone', None)
        if zone is None:
            zone = find_zone_for_point(trip.pickup_lat, trip.pickup_long)
        if not zone:
            return None
        vt = None
        if trip.vehicle_id and trip.vehicle_id.vehicle_type_id:
            vt = trip.vehicle_id.vehicle_type_id
        elif trip.requested_vehicle_type:
            vt = trip.requested_vehicle_type
        if vt:
            card = get_active_rate_card(zone, vt)
            if card is not None:
                return card

        # No vehicle type, or no card for it. Fall back to ANY active card in
        # this zone, because the only thing the caller wants from the card is
        # the TAX RATE, and tax is a property of the jurisdiction rather than of
        # the vehicle. Returning None here instead sent the caller to a
        # hardcoded 5.00 -- India's GST rate -- which a multi-country drill
        # caught being applied to a US trip, taxing a $27 fare at 5% instead of
        # the zone's 8.625%.
        from servers.pricing.models import RateCard
        return (RateCard.objects
                .filter(zone=zone, is_active=True)
                .order_by('-version')
                .first())
    except Exception:  # noqa: BLE001
        logger.exception('rate-card lookup failed for trip=%s', trip.pk)
        return None


# Kilometres are what we store; what the rider reads depends on their market.
KM_PER_MILE = Decimal('1.609344')


def format_distance(km, unit='km'):
    """Render a stored metric distance in the zone's unit.

    Storage stays metric everywhere -- converting at write time would make two
    trips in different markets incomparable and break every distance aggregate.
    Conversion happens here, at the edge, for display only.
    """
    if km in (None, ''):
        return '—'
    value = Decimal(str(km))
    # 1 Dec review: one decimal, as every app screen shows it ("33.5 km", not "33.50 km").
    if unit == 'mi':
        return f'{(value / KM_PER_MILE).quantize(Decimal("0.1"))} mi'
    return f'{value.quantize(Decimal("0.1"))} km'


def _receipt_when(trip, when):
    """The trip's time where it happened, with its zone named (1 Dec, owner): "1 Dec 2026, 12:45 PM IST",
    "Nov 14, 2026, 7:30 PM MST". It printed UTC before 15 Nov, and no zone or AM/PM until 1 Dec."""
    from base.market_dates import stamp
    from base.market_time import trip_timezone

    return stamp(when.astimezone(trip_timezone(trip)), getattr(getattr(trip, 'zone', None), 'country', None))


#: How a settled payment reads on the receipt, by method (1 Dec, owner): never "pending".
PAID_WORDS = {'cash': 'Paid in cash', 'card': 'Paid by card', 'upi': 'Paid by UPI',
              'netbanking': 'Paid by netbanking', 'wallet': 'Paid from wallet', 'online': 'Paid online'}
#: Gateway-reported instruments a receipt can name; anything else reads "Paid online".
INSTRUMENTS = ('card', 'upi', 'netbanking', 'wallet')
#: Stored on a new receipt for an online payment whose method the gateway did not give.
UNKNOWN_ONLINE = 'online_other'


def payment_status_words(method, status, instrument=None):
    """The receipt's payment status in words, from the trip's payment method and status.
    `instrument` is what an online payment was made with (card, upi...), when the gateway said."""
    m, s = (method or '').strip().lower(), (status or '').strip().lower()
    if s == 'completed':
        if m == 'online':
            # Only receipts issued with the new wording store an instrument or UNKNOWN_ONLINE; older
            # ones stored 'online' and keep reading "Paid".
            m = instrument if instrument in INSTRUMENTS or instrument == UNKNOWN_ONLINE else ''
            m = 'online' if m == UNKNOWN_ONLINE else m
        return PAID_WORDS.get(m, 'Paid')
    if s == 'refunded':
        return 'Refunded'
    if s == 'waived':
        return 'Nothing to pay'
    if s == 'failed':
        return 'Not paid'
    return 'To pay in cash' if m == 'cash' else 'Payment in progress'


def trip_instrument(trip):
    """What the trip's online payment was made with, or ''. When the gateway's method is not recorded
    yet (the receipt job can beat the verify call), look it up once; never raises or blocks settlement."""
    if (trip.payment_method or '').strip().lower() != 'online':
        return ''
    try:
        from servers.payments.instrument import fetch_and_record, paid_with
        from servers.payments.payment_gateways.factory import get_payment_gateway

        found = paid_with(trip)
        if not found:
            pay = (trip.payments.filter(status='completed', method='online', payment_gateway='razorpay')
                   .exclude(gateway_payment_id='').order_by('-updated_at', '-id').first())
            if pay is not None:
                found = fetch_and_record(pay, get_payment_gateway('razorpay'))
        return found or ''
    except Exception:  # noqa: BLE001 - a label: "Paid online" is the fallback
        logger.warning('receipt: payment instrument lookup failed trip=%s', getattr(trip, 'pk', None), exc_info=True)
        return ''


def new_receipt_instrument(trip):
    """What a NEW receipt stores for an online payment: the instrument, or UNKNOWN_ONLINE; '' for cash/card.
    Call once, outside any transaction: it may make a gateway call."""
    if (trip.payment_method or '').strip().lower() != 'online':
        return ''
    return trip_instrument(trip) or UNKNOWN_ONLINE


def _method_label(stored):
    return 'online' if stored == UNKNOWN_ONLINE else stored


def refresh_receipt_pdf(receipt):
    """Rebuild the stored PDF when the trip's payment has moved on since it was made (the receipt is
    issued at the drop, before the driver confirms the cash). Returns the receipt."""
    trip = receipt.trip_id
    now_status = trip.payment_status or ''
    if receipt.payment_status == now_status and receipt.pdf_file:
        return receipt
    receipt.payment_status = now_status
    receipt.save(update_fields=['payment_status'])
    if receipt.pdf_file:
        try:
            receipt.pdf_file.delete(save=True)
        except Exception:  # noqa: BLE001 - a stale blob left in storage is harmless
            logger.warning('could not delete the old PDF for receipt=%s', receipt.id, exc_info=True)
            receipt.pdf_file = None
            receipt.save(update_fields=['pdf_file'])
    _attach_pdf_to_receipt(receipt)
    return receipt


def _format_distance(trip):
    """The distance line on a receipt, in the trip's zone's unit."""
    from servers.ride.trip_figures import figures

    km = figures(trip)['distance_km']  # 1 Dec review: the one figure every screen shows
    if not km:
        return '—'
    zone = getattr(trip, 'zone', None)
    unit = (getattr(zone, 'distance_unit', '') or
            get_country(getattr(zone, 'country', None)).distance_unit)
    return format_distance(km, unit)


def _render_receipt_html(trip, rider, receipt_number, gst_rate, gst_amount,
                         fare_pricing, currency=None, tax_label=None,
                         tax_mode='inclusive', instrument=''):
    """Build the HTML body (`instrument` is what a new receipt stores for an online payment).

    `currency` and `tax_label` are parameters rather than constants because this
    document used to say "Rs." and "GST" whatever market the trip was in. A US
    rider would have received a dollar fare labelled in rupees with an Indian tax
    name on it.
    """
    from base.money import DEFAULT_CURRENCY
    currency = currency or DEFAULT_CURRENCY
    tax_label = tax_label or 'Tax'
    rider_name = _email_name(rider)
    driver_name = ''
    vehicle = ''
    if trip.driver_id and trip.driver_id.user_id:
        driver_name = (
            trip.driver_id.user_id.full_name or ''
        )
    if trip.vehicle_id:
        vehicle = vehicle_line(trip.vehicle_id)

    total = _total_fare(trip)
    date_str = _receipt_when(trip, trip.completed_at or timezone.now())
    invoice = receipt_invoice(trip, total=total, gst_amount=gst_amount, currency=currency,
                              fare_pricing=fare_pricing, tax_percent=gst_rate)
    def row(label, amount, bold=False):
        return {'label': label, 'amount': format_money(Decimal(amount), currency), 'bold': bold}

    fare_rows = [row(x['label'], x['amount']) for x in invoice['lines']]
    if invoice['tax_shown']:
        if invoice.get('taxable') is not None:
            fare_rows.append(row('Taxable value', invoice['taxable'], bold=True))
        fare_rows.append(row(invoice_tax_label(invoice), invoice['tax']['amount']))
    fare_rows += [row(x['label'], x['amount']) for x in invoice['extras']]
    us = invoice.get('market') == 'US'
    if us and invoice.get('tip'):
        fare_rows.append(row('Tip (100% to your driver)', invoice['tip']))
    after_rows = [{'label': x['label'], 'amount': format_money(Decimal(x['amount']), currency)}
                  for x in invoice.get('charges') or []] + ([] if us else _due_rows(trip, currency))
    for label, discount, charged in promo_lines(trip):
        after_rows += [{'label': label, 'amount': f'-{format_money(discount, currency)}'},
                       {'label': 'Amount charged', 'amount': format_money(charged, currency), 'bold': True}]
    after_rows += _refund_rows(invoice, currency)

    from base.emails.render import render

    return render('ride.receipt', country='US' if us else 'IN', facts={
        'title': invoice['title'], 'issuer': _issuer_html_line(trip),
        'aggregator_line': aggregator_line(trip), 'first_name': rider_name,
        'receipt_number': receipt_number,
        'trip_ref': trip.public_ref or f'#{trip.id}',  # 24 Nov (owner): the trip's reference, never its id
        'when': date_str, 'pickup': str(trip.pickup_address or '—'),
        'drop': str(trip.destination_address or '—'), 'distance': _format_distance(trip),
        'driver_name': str(driver_name), 'vehicle': str(vehicle or '—'),
        'fare_rows': fare_rows, 'note': operator_end_note(trip),
        'total_label': 'Total charged' if us else 'Total fare',
        'total': format_money(Decimal(invoice['total_charged']) if us else total, currency),
        'after_rows': after_rows, 'payment_method': str(_method_label(instrument) or trip.payment_method or '—'),
        'payment_status': payment_status_words(trip.payment_method, trip.payment_status, instrument),
    }).html


def _build_receipt_pdf(receipt, reader='rider') -> Optional[bytes]:
    """Render a PDF blob for a Receipt using ReportLab.

    `reader='driver'` (24 Dec) is the driver's copy: it greets the driver, never the rider. It is made
    on demand and not stored; the stored PDF is the rider's.

    Pure-Python (no Cairo / Pango / wkhtmltopdf on the deploy host).
    Returns the PDF as bytes, or None if ReportLab is unavailable
    (the receipt still gets emailed as HTML in that case).
    """
    try:
        from io import BytesIO
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table
    except ImportError:  # noqa: BLE001
        logger.warning('reportlab not installed; PDF skipped for receipt=%s', receipt.id)
        return None

    from base import pdf_style as sg

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=sg.TOP, bottomMargin=18 * mm,
        title=f'{_brand()} receipt {receipt.receipt_number}',
        author=_legal_entity(receipt.trip_id) or _brand(),
    )
    # 18 Nov (owner): the product standard; the same layout as the web receipt. 10 Dec: Noto Sans
    # where amounts carry the rupee sign (Helvetica has no ₹).
    rupee = whole_units(getattr(receipt, 'currency', None) or DEFAULT_CURRENCY)
    st = sg.styles(rupee=rupee)
    # 1 Dec review: the standard type scale, as the web receipt reads: running text and rows at
    # 12 pt (the web's 16 px), section titles at 15 pt, the total at 15 pt, notes at 10.5 pt.
    h1, body, small, text = st['heading'], st['value'], st['note'], st['text']

    trip = receipt.trip_id
    rider = receipt.user_id
    rider_name = _rider_name(rider)
    driver_name = ''
    vehicle = ''
    if trip.driver_id and trip.driver_id.user_id:
        driver_name = trip.driver_id.user_id.full_name or ''
    if trip.vehicle_id:
        vehicle = vehicle_line(trip.vehicle_id)
    company = company_lines(trip)

    story = []
    _shown = tax_shown_for(trip, receipt.gst_amount)
    _us = (getattr(getattr(trip, 'zone', None), 'country', '') or '').upper() == 'US'
    # 14 Nov (Srini): a US rider's document is a Receipt, never a tax invoice.
    doc_title = 'Receipt' if _us else ('Tax invoice / Trip receipt' if _shown else 'Receipt')
    story.append(Paragraph(doc_title, h1))
    story.append(Paragraph(escape(' / '.join(x for x in (_brand(), company['name']) if x)), small))
    for line in (company['address'], f"CIN {company['cin']}" if company['cin'] else '',
                 f"GSTIN {company['gstin']}" if company['gstin'] else ''):
        if line:
            story.append(Paragraph(escape(line), small))
    story.append(Spacer(1, 10))
    # The web receipt's opening lines.
    if reader == 'driver':
        driver_user = trip.driver_id.user_id if trip.driver_id_id else None
        greet = _email_name(driver_user)
        story.append(Paragraph(f'Hi {escape(greet)},' if greet else 'Trip receipt', text))
        story.append(Paragraph('Here is the receipt for this trip, as your rider received it.', text))
    else:
        greet = _email_name(rider)
        story.append(Paragraph(f'Hi {escape(greet)},' if greet else 'Hi there,', text))
        story.append(Paragraph(f"Thanks for riding with {escape(_brand())}. Here's your receipt.", text))
    story.append(Spacer(1, 10))

    meta_rows = [
        # 18 Nov: a US document is a receipt, so its number is a receipt number too.
        ['Invoice number' if _shown and not _us else 'Receipt number', receipt.receipt_number],
        ['Issued to', rider_name],
        ['Trip', trip.public_ref or f'#{trip.id}'],
        ['Date', _receipt_when(trip, trip.completed_at or receipt.issued_at)],
        ['Pickup', Paragraph(escape(trip.pickup_address or '—'), body)],
        ['Drop', Paragraph(escape(trip.destination_address or '—'), body)],
        ['Distance', _format_distance(trip)],
        ['Driver', driver_name or '—'],
        ['Vehicle', vehicle or '—'],
    ]
    meta_table = Table(meta_rows, colWidths=[45 * mm, 129 * mm])
    meta_table.setStyle(sg.facts(size=sg.BODY, rupee=rupee))
    story.append(meta_table)
    story.append(Paragraph('Fare breakdown', st['title']))

    # Fare breakdown table -- pulled from the FarePricing snapshot if
    # present, falling back to the trip's totals.
    from servers.ride.models import FarePricing
    fp = FarePricing.objects.filter(trip_id=trip).order_by('-id').first()

    # Currency and tax label come from the receipt row and its trip's zone, not
    # from a constant. This table said "Amount (Rs.)" and "GST" for every market.
    _currency = getattr(receipt, 'currency', None) or DEFAULT_CURRENCY

    invoice = receipt_invoice(trip, total=receipt.total_fare, gst_amount=receipt.gst_amount,
                              currency=_currency, fare_pricing=fp)
    _m = lambda v: format_money(Decimal(v), _currency, with_symbol=False)  # noqa: E731
    fare_rows = [
        ['Description', amount_heading(_currency)],
        *[[x['label'], _m(x['amount'])] for x in invoice['lines']],
        *([['Taxable value', _m(invoice['taxable'])]] if invoice['tax_shown'] and invoice.get('taxable') is not None else []),
        *([[invoice_tax_label(invoice), _m(invoice['tax']['amount'])]] if invoice['tax_shown'] else []),
        *[[x['label'], _m(x['amount'])] for x in invoice['extras']],
        *([['Tip (100% to your driver)', _m(invoice['tip'])]] if invoice.get('market') == 'US' and invoice.get('tip') else []),
        *([[operator_end_note(trip), '']] if operator_end_note(trip) else []),
        (['Total charged', _m(invoice['total_charged'])] if invoice.get('market') == 'US'
         else ['Total fare', format_money(receipt.total_fare, _currency, with_symbol=False)]),
        *[[f"  {x['label']}", _m(x['amount'])] for x in invoice.get('charges') or []],
        *([] if invoice.get('market') == 'US' else _due_rows_pdf(trip, _currency)),  # US: a line above the total
        *[row for label, discount, charged in promo_lines(trip) for row in (
            [label, '-' + format_money(discount, _currency, with_symbol=False)],
            ['Amount charged', format_money(charged, _currency, with_symbol=False)])],
        *[[f"{x['label']} · {x['date']}", '-' + _m(x['amount'])] for x in invoice.get('refunds') or []],
        *([['Net charged', _m(invoice['net_charged'])]] if invoice.get('refunds') else []),
    ]
    fare_table = Table(fare_rows, colWidths=[119 * mm, 55 * mm])
    totals = [i for i, r in enumerate(fare_rows) if r[0] in ('Total fare', 'Total charged', 'Amount charged', 'Net charged')]
    fare_table.setStyle(sg.table(totals=totals or [len(fare_rows) - 1], right_from=1,
                                 size=sg.BODY, total_size=sg.TITLE, rupee=rupee))
    story.append(fare_table)
    story.append(Spacer(1, 10))
    story.append(Paragraph(
        f'<b>Payment method:</b> {escape(_method_label(receipt.payment_method) or "—")} '
        f'&nbsp;&nbsp;&nbsp;<b>Status:</b> '
        f'{escape(payment_status_words(trip.payment_method or receipt.payment_method, trip.payment_status or receipt.payment_status, receipt.payment_method))}',
        text,
    ))
    story.append(Spacer(1, 16))
    story.append(Paragraph(
        escape(aggregator_line(trip)) + ' Something not right with this fare? '
        'Contact us within 30 days and quote the receipt number above.',
        small,
    ))

    try:
        doc.build(story, onFirstPage=sg.band(doc_title, rupee=rupee), onLaterPages=sg.band(doc_title, rupee=rupee))
    except Exception as exc:  # noqa: BLE001
        logger.exception('reportlab PDF build failed for receipt=%s: %s', receipt.id, exc)
        return None
    return buf.getvalue()


def _attach_pdf_to_receipt(receipt) -> bool:
    """Generate + save the PDF blob onto receipt.pdf_file. Returns True
    if a PDF was successfully attached, False otherwise (also False
    when reportlab is missing, so the caller knows to skip the
    attachment in the email)."""
    if receipt.pdf_file:
        return True
    pdf_bytes = _build_receipt_pdf(receipt)
    if not pdf_bytes:
        return False
    try:
        from django.core.files.base import ContentFile
        receipt.pdf_file.save(
            f'{receipt.receipt_number}.pdf',
            ContentFile(pdf_bytes),
            save=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning('failed to persist PDF blob for receipt=%s: %s', receipt.id, exc)
        return False


def _receipt_text(receipt, country):
    """The plain-text part: the receipt's headline facts; the full receipt is the HTML and the PDF."""
    from dataclasses import replace

    from base.emails.render import render, user_language
    from base.market_dates import day_month

    trip = getattr(receipt, 'trip_id', None)
    facts = {'receipt_number': receipt.receipt_number, 'first_name': _email_name(getattr(receipt, 'user_id', None)),
             'day': day_month(timezone.now(), country)}
    try:
        facts.update(day=_receipt_day(trip, trip.completed_at or timezone.now()),
                     trip_ref=trip.public_ref or f'#{trip.id}',
                     when=_receipt_when(trip, trip.completed_at or timezone.now()),
                     payment_status=payment_status_words(trip.payment_method, trip.payment_status,
                                                         receipt.payment_method))
    except Exception:  # noqa: BLE001 - the text part never stops a receipt going out
        logger.warning('receipt text facts incomplete for receipt=%s', getattr(receipt, 'id', None))
    out = render('ride.receipt', country=country, facts=facts, html=False)
    lang = user_language(getattr(receipt, 'user_id', None))
    if lang != 'en':  # only the subject is translated; the body and PDF stay English
        out = replace(out, subject=render('ride.receipt', country=country, facts=facts, language=lang,
                                          html=False).subject)
    return out


def _send_receipt_email(receipt):
    """Send via the one outbound gate. Returns (sent_ok, error_str).

    WHY THIS NO LONGER BUILDS ITS OWN MESSAGE
    -----------------------------------------
    This used to construct an EmailMultiAlternatives and call send() directly.
    It therefore answered to neither of the two safeguards the auth emails go
    through:

      * `delivery_is_configured()` -- so on a deployment with no mail
        configuration it attempted a send to localhost:25, caught the
        exception, and wrote the error into Receipt.send_failure_reason where
        nobody was watching. That is the silent failure this column is full
        of.
      * `AUTH_EMAIL_ALLOWLIST` -- so "an empty QA allowlist blocks all
        outbound email" was false for the one message type that goes to
        customers. QA pointed at real SES, with a real address in a restored
        dump, would have emailed that person a GST receipt for a test trip.

    The subject, body, HTML and PDF attachment are unchanged. Only the way
    out is.
    """
    to_addr = receipt.sent_to_email
    if not to_addr:
        return False, 'no_email'
    trip = getattr(receipt, 'trip_id', None)
    blocked = _licence_block(trip)
    if blocked:
        # 12 Dec: production sends no receipt without the licence/permit; kept for a re-send.
        logger.error('receipt_licence_missing: receipt=%s not sent (%s)', receipt.id, blocked,
                     extra={'event': 'receipt_licence_missing', 'receipt_id': receipt.id})
        return False, blocked

    attachments = []
    try:
        if receipt.pdf_file:
            receipt.pdf_file.open('rb')
            attachments.append((
                f'{receipt.receipt_number}.pdf',
                receipt.pdf_file.read(),
                'application/pdf',
            ))
            receipt.pdf_file.close()
    except Exception as exc:  # noqa: BLE001
        # HTML-only is a usable receipt; no PDF is not a reason to send none.
        logger.warning('attach pdf failed for receipt=%s: %s', receipt.id, exc)

    country = getattr(getattr(getattr(receipt, 'trip_id', None), 'zone', None), 'country', None)
    text = _receipt_text(receipt, country)
    sent, reason = send_email(
        to=to_addr,
        subject=text.subject,
        body=text.text,
        html=receipt.html_body,
        attachments=attachments,
        country=country,
        reply_to=reply_to_for('ride.receipt', market_of(country)),
    )
    if not sent:
        logger.warning(
            'receipt email not sent for receipt=%s: %s', receipt.id, reason,
        )
    _log_receipt_email(receipt, to_addr, sent, reason)
    return sent, reason[:512]


def _licence_block(trip):
    from base import legal_entity
    zone = getattr(trip, 'zone', None)
    return legal_entity.receipt_blocked(getattr(zone, 'country', None), getattr(zone, 'state_code', None))


def _refresh_unsent(receipt):
    """A receipt held back for a missing licence was never delivered: re-render it (and its PDF) so
    the re-send carries the licence line now configured."""
    trip = receipt.trip_id
    from servers.ride.models import FarePricing
    rate = _resolve_tax_rate(trip)
    tax = _receipt_tax(trip, _tax_basis(trip, receipt.total_fare), rate)
    receipt.html_body = _render_receipt_html(
        trip=trip, rider=receipt.user_id, receipt_number=receipt.receipt_number,
        gst_rate=rate, gst_amount=receipt.gst_amount,
        fare_pricing=FarePricing.objects.filter(trip_id=trip).order_by('-id').first(),
        currency=receipt.currency, tax_label=tax['label'], tax_mode=tax['mode'],
        instrument=receipt.payment_method)
    receipt.save(update_fields=['html_body'])
    if receipt.pdf_file:
        receipt.pdf_file.delete(save=True)
    _attach_pdf_to_receipt(receipt)


def _log_receipt_email(receipt, to_addr, sent, reason):
    """14 Nov: every receipt email, sent or not, is a row in the console's message log, with the
    address masked. QA cannot send email, so there the row says why."""
    try:
        from servers.notifications.models import FAILED, SENT, NotificationMessage

        local, _, domain = (to_addr or '').partition('@')
        masked = f'{local[:2]}***@{domain}' if domain else '***'
        trip = getattr(receipt, 'trip_id', None)
        n = NotificationMessage.objects.filter(template_key='trip_receipt',
                                               idempotency_key__startswith=f'receipt:{receipt.id}:').count()
        # The trip's place, so the console's market filter and city scope find the row.
        city = getattr(getattr(trip, 'zone', None), 'geo_node', None)
        if city is None and getattr(receipt, 'user_id', None) is not None:
            from servers.notifications.recipients import city_of
            city = city_of(receipt.user_id)
        NotificationMessage.objects.create(
            template_key='trip_receipt', channel='email', category='transactional', city=city,
            country=getattr(getattr(trip, 'zone', None), 'country', '') or '',
            recipient_user_id=getattr(receipt, 'user_id_id', 0) or 0, recipient_masked=masked,
            provider='ses', status=SENT if sent else FAILED, attempts=1,
            last_error='' if sent else str(reason or '')[:500], source=f'receipt {receipt.receipt_number}',
            idempotency_key=f'receipt:{receipt.id}:{n + 1}',
            subject=f'Your {_brand()} receipt {receipt.receipt_number}'[:200],
            body=f'Receipt {receipt.receipt_number} for trip {getattr(trip, "id", "")}',
            sent_at=timezone.now() if sent else None)
    except Exception:  # noqa: BLE001 - the log never stops a receipt
        logger.exception('receipt email log failed receipt=%s', getattr(receipt, 'id', None))


def _resolve_tax_rate(trip):
    """The tax rate this trip's receipt must state, for its market.

    The rate comes from the zone's active rate card. When there is none the
    fallback comes from the country registry -- NOT from a literal 5.00, which
    is India's GST rate on taxi services and was silently applied to every
    market. The US default is deliberately 0.00: there is no national US rate
    to guess at, and guessing one onto a legal document is worse than stating
    zero and logging the misconfiguration.
    """
    card = _get_active_rate_card_for_trip(trip)
    if card is not None:
        return Decimal(str(card.gst_percent or '0'))

    country = get_country(getattr(getattr(trip, 'zone', None), 'country', None))
    rate = Decimal(country.default_tax_percent)
    logger.error(
        'no rate card for trip=%s zone=%s; taxing at the %s default of %s%%. '
        'This is a pricing misconfiguration -- the receipt is a legal '
        'document and this rate is a guess.',
        trip.pk, getattr(getattr(trip, 'zone', None), 'code', None),
        country.code, rate,
    )
    return rate


def _tax_basis(trip, total):
    """The amount the receipt's tax is worked out on. Normally the total. A US (additive-tax) trip
    that held a promo: the tax was charged on the fare AFTER the discount (AUDIT 27.59 ruling 2), so
    it is worked out on what the rider was actually charged. India and no-promo trips: the total."""
    zone = getattr(trip, 'zone', None)
    if (getattr(zone, 'tax_mode', '') or 'inclusive') != 'additive':
        return total
    basis = total
    try:
        from servers.promotions import rider_promos

        if rider_promos.discount_minor(trip):
            basis = rider_promos.payable(trip)
    except Exception:  # noqa: BLE001 - a receipt must still render
        logger.exception('promo tax basis failed for trip=%s', getattr(trip, 'pk', None))
    # Round 21: the waiting charge is added at completion with no tax on it (servers/ride/waiting.py),
    # so it is no part of what the tax is worked out on; the settlement splits it the same way.
    waiting = int(getattr(trip, 'waiting_minor', None) or 0)
    if waiting:
        from base.money import from_minor

        basis = max(Decimal('0'), Decimal(str(basis)) - from_minor(waiting, currency_for_trip(trip)))
    return basis


def _receipt_tax(trip, total, rate):
    """Tax, currency and label for one receipt, in this market's convention.

    This used to be inclusive extraction done unconditionally:

        gst = total * rate / (100 + rate)

    which is right for India, where GST is levied on the fare the rider is
    quoted so the quoted total already contains it. Applied to a US trip it
    carves a notional tax out of a total that never had any tax in it, and so
    both understates the fare and misstates the tax on the document the rider
    keeps.

    `inclusive`  the tax is already inside `total`; extract it for display and
                 leave `total` exactly as quoted. India.
    `additive`   `quote_fare` added the tax on top, so it is already part of
                 `total` as a real charge. Recompute it the way the quote did
                 -- on the pre-tax fare -- so the receipt's lines reconcile
                 with what was charged instead of re-deriving a different
                 number from the post-tax total.

    One function because there are two receipt-issuing paths, and the second
    one -- `reissue_receipt`, used after a fare adjustment -- carried a copy of
    the old India-only arithmetic. A reissued US receipt stated a tax that was
    never charged, at India's rate, in no stated currency. Two copies of tax
    law is one copy too many.
    """
    zone = getattr(trip, 'zone', None)
    mode = (getattr(zone, 'tax_mode', '') or 'inclusive')
    rate = Decimal(str(rate or '0'))
    from base import legal_entity
    if not legal_entity.tax_shown(zone):
        # Not GST-registered (13 Nov): no tax is stated; the total the rider pays is unchanged.
        rate = Decimal('0')
    if mode == 'additive' and zone is not None:
        from servers.pricing.regulation import rules_for_zone
        if not rules_for_zone(zone)['sales_tax_enabled']:
            rate = Decimal('0')  # 12 Dec: as `quote_fare`; no sales tax charged, so none stated
    total = Decimal(str(total))
    currency = currency_for_trip(trip)

    if mode == 'additive':
        per_trip_fee = Decimal(str(getattr(zone, 'per_trip_fee', None) or '0'))
        # total = fare + tax + fee, and tax = fare * rate/100, so
        # fare = (total - fee) / (1 + rate/100).
        taxable = max(Decimal('0'), total - per_trip_fee)
        divisor = (Decimal('1') + rate / Decimal('100'))
        pre_tax = (taxable / divisor) if divisor else taxable
        amount = quantize(pre_tax * rate / Decimal('100'), currency)
    else:
        # Inclusive GST (India) is whole rupees, half up (owner, 23 Nov), as `quote_fare` extracts it.
        from base.money import round_fare
        amount = round_fare(total * rate / (Decimal('100.00') + rate), currency)

    return {
        'amount': amount,
        'mode': mode,
        'label': get_country(getattr(zone, 'country', None)).tax_label,
        'currency': currency,
    }


def _next_receipt_number(trip):
    """The next number in the gap-free series of the entity operating the trip's market (owner,
    24 Nov): DTS/<FY>/NNNNNN in India, DTL/<year>/NNNNNN in the US. Call inside the transaction."""
    from servers.ride.receipt_numbers import allocate

    country = getattr(getattr(trip, 'zone', None), 'country', None) or 'IN'
    return allocate(country, trip.completed_at or timezone.now())


def issue_receipt(trip, force_resend: bool = False):
    """Generate (and email) a Receipt for a completed trip.

    Idempotent: if a Receipt already exists for the trip and
    `force_resend` is False, returns the existing Receipt without
    creating a new row. With `force_resend=True`, re-sends the existing
    Receipt (does NOT create a new version).

    To create a NEW version (e.g. after a fare adjustment), call
    `reissue_receipt(trip)` instead.
    """
    from servers.ride.models import FarePricing, Receipt

    rider = trip.user_id
    if not rider:
        return None

    existing = Receipt.objects.filter(trip_id=trip).order_by('-version', '-id').first()
    if existing and not force_resend:
        return existing
    if existing and force_resend:
        held = existing.last_sent_at is None and '_missing:' in (existing.send_failure_reason or '')
        if held and not _licence_block(trip):
            _refresh_unsent(existing)
        ok, err = _send_receipt_email(existing)
        existing.last_sent_at = timezone.now() if ok else existing.last_sent_at
        existing.send_failure_reason = err
        existing.save(update_fields=['last_sent_at', 'send_failure_reason'])
        return existing

    gst_rate = _resolve_tax_rate(trip)
    fare_pricing = FarePricing.objects.filter(trip_id=trip).order_by('-id').first()
    total = _total_fare(trip)

    tax = _receipt_tax(trip, _tax_basis(trip, total), gst_rate)
    gst_amount, tax_mode = tax['amount'], tax['mode']
    tax_label, currency = tax['label'], tax['currency']

    from django.db import IntegrityError

    instrument = new_receipt_instrument(trip)  # a gateway call at most: never inside the lock below
    try:
        with transaction.atomic():
            # 24 Nov (owner): the next number in the entity's gap-free series, taken in this transaction.
            # A second worker issuing the same trip at the same moment hits the one-per-trip-and-version
            # constraint; its transaction (and the number it took) rolls back and it returns the first.
            receipt_number = _next_receipt_number(trip)
            receipt = Receipt.objects.create(
                trip_id=trip,
                user_id=rider,
                receipt_number=receipt_number,
                total_fare=total,
                gst_amount=gst_amount,
                currency=currency,
                payment_method=instrument or trip.payment_method or '',
                payment_status=trip.payment_status or '',
                sent_to_email=rider.email or '',
                html_body=_render_receipt_html(
                    trip=trip, rider=rider, receipt_number=receipt_number,
                    gst_rate=gst_rate, gst_amount=gst_amount, fare_pricing=fare_pricing,
                    currency=currency, tax_label=tax_label, tax_mode=tax_mode, instrument=instrument,
                ),
                version=1,
            )
    except IntegrityError:
        # Another worker issued this trip's receipt first: return that one (no number was used).
        return Receipt.objects.filter(trip_id=trip).order_by('-version', '-id').first()

    # Build + attach the PDF blob BEFORE we email so we can include it
    # as an attachment. Failure to render PDF does not block the email.
    _attach_pdf_to_receipt(receipt)

    ok, err = _send_receipt_email(receipt)
    if ok:
        receipt.last_sent_at = timezone.now()
    receipt.send_failure_reason = err
    receipt.save(update_fields=['last_sent_at', 'send_failure_reason'])
    logger.info('Receipt issued trip=%s number=%s sent=%s', trip.id, receipt_number, ok)
    return receipt


def reissue_receipt(trip):
    """Issue a NEW receipt version (e.g. after a fare adjustment)."""
    from servers.ride.models import Receipt
    latest = Receipt.objects.filter(trip_id=trip).order_by('-version').first()
    new_version = (latest.version + 1) if latest else 1
    # Bypass the idempotency check by inlining the body; we want a new row.
    rider = trip.user_id
    if not rider:
        return None
    gst_rate = _resolve_tax_rate(trip)
    from servers.ride.models import FarePricing
    fare_pricing = FarePricing.objects.filter(trip_id=trip).order_by('-id').first()
    total = _total_fare(trip)
    tax = _receipt_tax(trip, _tax_basis(trip, total), gst_rate)
    gst_amount = tax['amount']
    instrument = new_receipt_instrument(trip)
    with transaction.atomic():
        receipt_number = _next_receipt_number(trip)  # 24 Nov: a new document takes the next number
        receipt = Receipt.objects.create(
            trip_id=trip, user_id=rider, receipt_number=receipt_number,
            total_fare=total, gst_amount=gst_amount,
            currency=tax['currency'],
            payment_method=instrument or trip.payment_method or '',
            payment_status=trip.payment_status or '',
            sent_to_email=rider.email or '',
            html_body=_render_receipt_html(
                trip=trip, rider=rider, receipt_number=receipt_number,
                gst_rate=gst_rate, gst_amount=gst_amount, fare_pricing=fare_pricing,
                currency=tax['currency'], tax_label=tax['label'],
                tax_mode=tax['mode'], instrument=instrument,
            ),
            version=new_version,
        )
    _attach_pdf_to_receipt(receipt)
    ok, err = _send_receipt_email(receipt)
    if ok:
        receipt.last_sent_at = timezone.now()
    receipt.send_failure_reason = err
    receipt.save(update_fields=['last_sent_at', 'send_failure_reason'])
    return receipt
