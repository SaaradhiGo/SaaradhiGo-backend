"""Why a driver cannot withdraw right now: one answer for the balance and the request.

Round 6 (22 Dec): the app's withdrawal sheet let a driver type an amount and tap Confirm, and
only the POST said no (`PAYOUTS_NOT_ACTIVE` for the QA India driver). The balance call knew two
of the five reasons and the request knew all five, in a different order. Both now ask this one
function, so the sheet can say the reason, and its fix, before the driver taps anything.

The 7-day block is not here: Withdraw now skips it, so it stays the separate `blocked` field.
"""

NOT_AVAILABLE_CODE = 'WITHDRAWALS_NOT_AVAILABLE'
ON_HOLD_CODE = 'PAYOUT_ON_HOLD'
#: Neutral words: never why the payouts are held (see test_fraud_money_holds).
ON_HOLD_MESSAGE = 'Your payouts are on hold right now. Please contact support.'


def withdrawal_refusal(driver, country, config):
    """`None` when nothing stops a withdrawal, else a dict with `code`, `message`, `field`,
    `issue` and `until` (an aware datetime for a payout-details change hold, else None).
    In the request's order: country, hold, missing details, recent change, inactive account."""
    from servers.fraud import money as fraud_money
    from servers.payments.payout_config import NOT_AVAILABLE_MESSAGE
    from servers.payments.payout_conflict import has_open_conflict
    from servers.payments.payout_destination import (
        HELD_CODE, MISSING_CODE, MISSING_MESSAGE, MISSING_MESSAGE_US, NOT_ACTIVE_CODE, has_payout_destination,
        held_message, not_active_message, payout_hold_until, payouts_active,
    )

    def refuse(code, message, field, issue, until=None):
        return {'code': code, 'message': message, 'field': field, 'issue': issue, 'until': until}

    if config is None:
        return refuse(NOT_AVAILABLE_CODE, NOT_AVAILABLE_MESSAGE, 'withdrawal',
                      'No payout configuration exists for your country')
    # A payout waiting for a Finance decision (AUDIT 27.75) holds every other payout too.
    if fraud_money.active_payout_hold(driver) is not None or has_open_conflict(driver.id):
        return refuse(ON_HOLD_CODE, ON_HOLD_MESSAGE, 'withdrawal', 'Payouts on hold')
    if not has_payout_destination(driver, config.currency):
        if str(config.currency or '').upper() == 'USD':
            return refuse(MISSING_CODE, MISSING_MESSAGE_US, 'payout_details', 'No Stripe account ready')
        return refuse(MISSING_CODE, MISSING_MESSAGE, 'payout_details',
                      'No UPI ID or bank account on file')
    held = payout_hold_until(driver)
    if held is not None:
        return refuse(HELD_CODE, held_message(held, driver), 'payout_details',
                      'Payout details changed in the last 24 hours', until=held)
    # Details on file are not enough: the payout account must be able to send money (8 Dec).
    if not payouts_active(driver, config.currency):
        return refuse(NOT_ACTIVE_CODE, not_active_message(driver, country), 'payout_details',
                      'Payout account not active yet')
    return None
