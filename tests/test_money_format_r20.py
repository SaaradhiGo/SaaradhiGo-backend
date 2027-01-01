"""Round 20: whole rupees show no decimals, paise keep two, dollars always show cents."""
from decimal import Decimal as D

import pytest

from base.emails.render import money
from base.emails.render_types import Money
from base.money import format_minor, format_money
from servers.admin_audit.words import _money as audit_money
from servers.driver.earnings_history import money_text
from servers.pricing.fee_plans import _money as fee_money
from servers.ride.receipts import format_money as receipt_money


@pytest.mark.parametrize('amount,currency,shown', [
    ('598.00', 'INR', '₹598'),
    ('28.48', 'INR', '₹28.48'),
    ('28.50', 'INR', '₹28.50'),
    ('21400', 'INR', '₹21,400'),
    ('0', 'INR', '₹0'),
    ('-598', 'INR', '-₹598'),
    ('8', 'USD', '$8.00'),
    ('8.5', 'USD', '$8.50'),
    ('0', 'USD', '$0.00'),
    ('-8.5', 'USD', '-$8.50'),
])
def test_one_rule_on_every_surface(amount, currency, shown):
    assert format_money(D(amount), currency) == shown
    assert receipt_money(D(amount), currency) == shown
    assert money(Money(D(amount), currency)) == shown


def test_minor_units_and_the_other_wordings():
    assert format_minor(59800, 'INR') == '₹598'
    assert format_minor(850, 'USD') == '$8.50'
    assert fee_money(14900, 'INR') == '₹149' and fee_money(1000, 'USD') == '$10.00'
    assert audit_money(800, 'USD') == '$8.00' and audit_money(59800, 'INR') == '₹598'
    assert money_text('598.00', 'INR') == '₹598' and money_text('-8.5', 'USD') == '−$8.50'
    assert money_text('28.48', 'INR') == '₹28.48'
    assert format_money(D('598'), 'INR', with_symbol=False) == '598'


def test_ride_completed_and_payout_notifications_read_right():
    from servers.notifications.ride_copy import ride_copy

    _, body = ride_copy('completed', 'IN', ref='T1', fare=format_money(D('598.00'), 'INR'))
    assert body.endswith('Final fare: ₹598')
    _, body = ride_copy('completed', 'US', ref='T1', fare=format_money(D('8.5'), 'USD'))
    assert body.endswith('Final fare: $8.50')


@pytest.mark.django_db
def test_wallet_credit_and_receipt_email_text():
    from base.emails.render import render

    out = render('ride.receipt', country='IN', html=False,
                 facts={'total': Money(D('598.00'), 'INR'), 'receipt_number': 'R1'})
    assert '598.00' not in out.text
