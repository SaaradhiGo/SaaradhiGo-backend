"""11 Dec (AWS QA review): a US driver's card read $199.58 + $23.65 = $233.87. The wallet held
$10.64 of rider tips the ledger did not list, so "balance now" disagreed with the payout balance.

Every credit to the driver's wallet is a ledger line: tips and tolls paid back included. The earnings
card's lines always add up, and "balance now" is the wallet balance."""
from datetime import datetime
from decimal import Decimal

import pytest

from base.market_time import driver_timezone
from finance_world import make_driver, make_rider, make_trip, settle
from servers.driver import earnings_history as eh
from servers.payments import card_hold
from servers.payments.ledger import ENTRY_LABELS, build_statement
from servers.payments.models import Tip
from servers.payments.scope import DRIVER_LEDGER_PURPOSES
from servers.rider.models import Wallet, WalletTransaction
from test_inr_whole_rupees_1123 import _balance
from test_pricing_module import geo, make_rule, world  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.no_default_commission]


@pytest.fixture
def us(world):  # noqa: F811
    make_rule('US', '20.00', node=world.geo['US'])
    world.driver = make_driver(world.geo, 'US-TX-AUS', 't', currency='USD', calling='1')
    world.rider = make_rider('t', '1')
    return world


def _tip(us, trip, minor):
    tip = Tip.objects.create(trip=trip, rider=us.rider, driver=us.driver, amount_minor=minor, currency='USD',
                             status=Tip.SUCCEEDED)
    card_hold._credit_driver(tip)
    return tip


def _toll(us, trip, minor):
    from servers.driver.toll_claims import PURPOSE_TOLL_CLAIM

    WalletTransaction.objects.create(
        user_id=us.driver.user_id, currency='USD', amount_minor=minor, txn_type='credit', status='completed',
        purpose=PURPOSE_TOLL_CLAIM, reference_id=f'TRIP_{trip.id}', idempotency_key=f'TOLL_CLAIM_T{trip.id}')
    w = Wallet.objects.get(user_id=us.driver.user_id, scope=Wallet.SCOPE_DRIVER)
    w.balance_minor += minor
    w.save(update_fields=['balance_minor'])


def _card(driver):
    today = datetime.now(driver_timezone(driver)).date()
    return eh.statement(driver, today.year, today.month)


def test_every_wallet_credit_purpose_is_a_ledger_line_with_a_label():
    for purpose in ('tip', 'toll_claim_paid_back'):
        assert purpose in DRIVER_LEDGER_PURPOSES
        assert ENTRY_LABELS[purpose]


def test_tips_and_tolls_are_in_the_balance_and_the_card_adds_up(us):
    trips = [make_trip(us.aus, us.rider, us.driver, fare=f) for f in ('23.65', '30.00')]
    for t in trips:
        settle(t)
    _tip(us, trips[0], 532)
    _tip(us, trips[1], 532)
    _toll(us, trips[1], 650)

    tz = driver_timezone(us.driver)
    start = datetime(2000, 1, 1, tzinfo=tz)
    end = datetime(2100, 1, 1, tzinfo=tz)
    st = build_statement(us.driver, start, end)
    assert st['unexplained_minor'] == 0
    assert st['closing_minor'] == _balance(us.driver)

    x = {k: Decimal(v) for k, v in _card(us.driver)['sum'].items()}
    assert x['balance_before'] + x['earned'] + x['tolls_paid_back'] - x['cash_collected'] + x['other_changes'] \
        == x['balance_now']
    assert x['balance_now'] * 100 == _balance(us.driver)
    assert x['other_changes'] == 0                    # the tips are earned, the toll is a toll; nothing unexplained
    assert x['tolls_paid_back'] == Decimal('6.50')


def test_a_repeated_tip_credit_is_one_line(us):
    trip = make_trip(us.aus, us.rider, us.driver, fare='23.65')
    settle(trip)
    tip = _tip(us, trip, 532)
    card_hold._credit_driver(tip)
    assert WalletTransaction.objects.filter(purpose='tip', user_id=us.driver.user_id).count() == 1
    tz = driver_timezone(us.driver)
    st = build_statement(us.driver, datetime(2000, 1, 1, tzinfo=tz), datetime(2100, 1, 1, tzinfo=tz))
    assert st['unexplained_minor'] == 0
