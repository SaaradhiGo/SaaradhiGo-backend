"""Round 22 (owner): the India driver Earnings ₹120 gap.

A toll or airport fee paid back to the driver on an online trip is a wallet credit
(`trip_extras_paid_back`). It was not a ledger purpose, so the statement (and the earnings card,
which reads it) closed below the wallet by the fee: "Balance from before ₹643" + "Today ₹0" but
"Waiting for payouts ₹763" on QA driver 236 (₹120 unexplained). Now the statement closes on the
wallet and the card's lines add up."""
from datetime import timedelta

import pytest
from django.utils import timezone

from servers.payments.scope import DRIVER_LEDGER_PURPOSES
from test_pricing_module import geo, world  # noqa: F401
from test_trip_charges_step3_1129 import ORR, RGIA, _trip

pytestmark = pytest.mark.django_db


def test_both_extras_purposes_are_driver_ledger_rows():
    assert {'trip_extras_paid_back', 'trip_extras_remit'} <= set(DRIVER_LEDGER_PURPOSES)


def test_the_statement_closes_on_the_wallet_after_a_paid_back_toll(world):  # noqa: F811
    from finance_world import settle
    from servers.payments.ledger import build_statement
    from servers.rider.models import Wallet, get_wallet

    trip = _trip(world, 'r22a', method='online', extras=[ORR, RGIA])
    settle(trip)
    driver = trip.driver_id
    wallet = get_wallet(driver.user_id, Wallet.SCOPE_DRIVER)
    now = timezone.now()
    st = build_statement(driver, now - timedelta(days=1), now + timedelta(seconds=1))
    assert st['unexplained_minor'] == 0
    assert st['closing_minor'] == wallet.balance_minor
    # The next day: "Balance from before" is the whole wallet, nothing left unexplained.
    later = build_statement(driver, now + timedelta(seconds=1), now + timedelta(days=1))
    assert later['opening_minor'] == wallet.balance_minor and later['unexplained_minor'] == 0


def test_the_earnings_card_adds_up_with_no_hidden_other_change(world):  # noqa: F811
    from base.money import from_minor
    from finance_world import settle
    from servers.driver.earnings_history import balance_sum
    from servers.payments.models import TripSettlement

    trip = _trip(world, 'r22b', method='online', extras=[ORR, RGIA])
    settle(trip)
    s = TripSettlement.objects.get(trip=trip)
    now = timezone.now()
    x = balance_sum(trip.driver_id, now - timedelta(days=1), now + timedelta(seconds=1),
                    from_minor(s.driver_net_minor, 'INR'), None, from_minor(s.extras_paid_back_minor, 'INR'), None)
    # Earned + tolls paid back = the day's balance; nothing shows up as "Payouts and fees".
    assert x['other_changes'] == 0
    assert x['balance_now'] == x['balance_before'] + x['period_balance']
