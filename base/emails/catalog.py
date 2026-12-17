"""Every transactional email template, with fake sample facts per market for previews and tests.
Sample data is invented (example.com addresses, sample names); never a real person. Links use the
market's real host (base.emails.links), so a sample sent from QA opens QA."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Callable

from .links import console_link, web_link
from .render_types import Money


@dataclass(frozen=True)
class Email:
    key: str
    template: str
    sample: Callable[[str], dict]
    #: (string key, fact key) pairs shown as a label/value table; a blank value hides its row.
    rows: tuple = ()


def _cur(market):
    return 'USD' if market == 'US' else 'INR'


def _m(market, inr, usd):
    return Money(Decimal(usd if market == 'US' else inr), _cur(market))


_WHEN = datetime(2027, 11, 30, 14, 5, tzinfo=timezone.utc)
def _link(market):
    return web_link(market, '/reset-password') + '?uid=MQ&token=sample-token'


def _receipt_sample(market):
    us = market == 'US'
    # 12 Dec: every line adds up to the total; the booking fee is its own line, never "(included above)".
    rows = ([{'label': 'Fare', 'amount': '$20.40'}, {'label': 'Booking fee', 'amount': '$1.85'},
             {'label': 'Tip (100% to your driver)', 'amount': '$3.40'}] if us else
            [{'label': 'Base fare', 'amount': '₹50'}, {'label': 'Distance and time', 'amount': '₹110'},
             {'label': 'Booking fee', 'amount': '₹10'}])
    return {
        'day': 'Nov 30, 7:35 PM' if us else '30 Nov, 7:35 PM', 'receipt_number': 'SG-SAMPLE-0001', 'trip_ref': 'BOI-271130-SAMP' if us else 'HYD-271130-SAMP',
        'title': 'Receipt', 'issuer': 'DeepTrics LLC' if us else 'DeepTrics Software Solutions Pvt Ltd',
        'when': _WHEN, 'pickup': 'Downtown' if us else 'Madhapur', 'drop': 'Airport' if us else 'Gachibowli',
        'distance': '6.2 mi' if us else '10.0 km', 'driver_name': 'Ravi K.', 'vehicle': 'White Sedan',
        'fare_rows': rows, 'note': '', 'total_label': 'Total charged' if us else 'Total fare',
        'total': '$25.65' if us else '₹170', 'after_rows': [],
        'payment_method': 'card' if us else 'cash', 'payment_status': 'Paid by card' if us else 'Paid in cash',
        'aggregator_line': ('This trip was arranged by DeepTrics LLC.' if us else
                            'DeepTrics Software Solutions Pvt Ltd is a licensed aggregator under the Motor '
                            'Vehicles Aggregator Guidelines 2025, licence SAMPLE-0001.'),
    }


def _named(email):
    """Every sample greets an invented first name ("Hi Asha,"), as a real send does."""
    sample = email.sample
    return Email(email.key, email.template, lambda m: {'first_name': 'Asha', **sample(m)}, email.rows)


CATALOG = {e.key: _named(e) for e in (
    Email('auth.verify_email', 'auth_verify_email', lambda m: {
        'link': web_link(m, '/verify-email') + '?uid=MQ&token=sample-token'}),
    Email('auth.password_reset', 'auth_password_reset', lambda m: {'link': _link(m), 'minutes': 120, 'hours': 2}),
    Email('auth.staff_invite', 'auth_staff_invite', lambda m: {
        'link': _link(m), 'role': 'Support agent', 'invited_by': 'Priya S., Super admin'}),
    Email('security.password_changed', 'security_password_changed', lambda m: {'when': _WHEN}),
    Email('security.mfa_reset', 'security_mfa_reset', lambda m: {'when': _WHEN}),
    Email('driver.statement', 'driver_statement', lambda m: {
        'period': 'Nov 2027' if m == 'US' else 'November 2027',
        'earnings': _m(m, '18450', '1240.50'), 'tips': _m(m, '0', '86.20'), 'fees': _m(m, '1845', '124.05'),
        'paid_out': _m(m, '15000', '1000.00'), 'closing': _m(m, '1605', '202.65')},
        rows=(('earnings', 'earnings'), ('tips', 'tips'), ('fees', 'fees'), ('paid_out', 'paid_out'),
              ('closing', 'closing'))),
    Email('payout.withdrawal_paid', 'payout_withdrawal_paid', lambda m: {
        'amount': _m(m, '2000', '150.00'), 'fee': _m(m, '0', '1.50') if m == 'US' else None,
        'net': _m(m, '2000', '148.50'), 'method': 'bank' if m == 'US' else 'upi', 'when': _WHEN},
        rows=(('amount', 'amount'), ('fee', 'fee'), ('net', 'net'))),
    Email('payout.withdrawal_failed', 'payout_withdrawal_failed', lambda m: {
        'amount': _m(m, '2000', '150.00'), 'when': _WHEN}),
    Email('driver.kyc_approved', 'driver_kyc_approved', lambda m: {}),
    Email('driver.kyc_rejected', 'driver_kyc_rejected', lambda m: {
        'reason': 'The driving licence photo is blurred.'}),
    Email('fleet.partner_invite', 'fleet_partner_invite', lambda m: {
        'link': _link(m), 'fleet_name': 'Sample Fleet Co'}),
    Email('reports.city_ops_daily', 'reports_city_ops_daily', lambda m: {
        'city': 'Boise' if m == 'US' else 'Hyderabad', 'date': date(2027, 11, 30),
        'completed': 120, 'cancelled': 9, 'fares': _m(m, '21400', '2140.00'), 'refunds': _m(m, '300', '30.00'),
        'sos': 0, 'link': console_link(m, '/reports')},
        rows=(('completed', 'completed'), ('cancelled', 'cancelled'), ('fares', 'fares'), ('refunds', 'refunds'),
              ('sos', 'sos'))),
    Email('approvals.waiting', 'approvals_waiting', lambda m: {
        'ref': 'APR-271130-SAMP', 'action': 'Refund issued by finance',
        'place': 'United States' if m == 'US' else 'India', 'amount': _m(m, '450', '18.00'),
        'raised': _WHEN, 'link': console_link(m, '/approvals')},
        rows=(('place', 'place'), ('amount', 'amount'), ('raised', 'raised'))),
    Email('commission.increase_notice', 'commission_increase_notice', lambda m: {
        'effective_date': date(2027, 12, 1), 'scope': 'Boise' if m == 'US' else 'Hyderabad',
        'old_rate': '10%', 'new_rate': '12%'}),
    Email('payout.missing_details', 'payout_missing_details', lambda m: {}),
    Email('reports.daily_summary', 'reports_daily_summary', lambda m: {
        'date': date(2027, 11, 30),
        'summary': ['Boise: 40 trips completed, 3 cancelled, fares $820.00, refunds $0.00, 0 SOS.'] if m == 'US'
        else ['Hyderabad: 120 trips completed, 9 cancelled, fares ₹21,400, refunds ₹300, 0 SOS.']}),
    Email('ride.receipt', 'ride_receipt', _receipt_sample),
)}
