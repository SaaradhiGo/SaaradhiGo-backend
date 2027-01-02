"""Payout setup as one honest state (2 Dec review), read by the app, the driver web and the console.

The steps, in order: add a bank account or UPI ID (or Stripe in the USA) -> it is verified ->
SaaradhiGo's payout account is active -> payouts go out. `setup()` names the one step that is
missing, and an action only when the driver has something to do.
"""
from base.encrypted import mask

ADD, FINISH, FIX, VERIFYING, ACTIVATION, HELD, READY = (
    'add', 'finish', 'fix', 'verifying', 'activation', 'held', 'ready')
ACTIONS = {ADD: 'Set up payouts', FINISH: 'Finish payout setup', FIX: 'Fix payout details'}


def _line(step, method, held_until, country='IN'):
    return {
        # Round 22: US payouts go to a bank account through Stripe; UPI is India only.
        ADD: 'Add a bank account to get paid.' if country == 'US' else 'Add a bank account or UPI ID to get paid.',
        FINISH: 'Finish your Stripe setup to get paid.',
        FIX: f'{method}: we could not verify it. Check the details.',
        # Round 19: plain sentences; the app's home banner, payout screen and notices all show these.
        VERIFYING: f'{method} added. We are checking it; payouts start once it is confirmed.',
        ACTIVATION: (f'{method} added. Nothing more to do: payouts start once SaaradhiGo activates '
                     'your payout account.'),
        HELD: f'{method} was just changed, so payouts pause for 24 hours.',
        READY: f'{method} added. Your payouts go here.',
    }[step]


def _payout_account_active():
    from .profile_views import razorpayx_configured

    return razorpayx_configured()


def setup(driver, country, lang='en'):
    """{'step', 'method', 'line', 'action', 'held_until'} for the driver's market."""
    from servers.notifications.i18n_copy import localize
    from servers.payments.payout_destination import payout_hold_until
    from servers.payments.weekly_payout import has_payout_handle

    from .models import DriverBankAccount, DriverUPIContact

    hold = payout_hold_until(driver)
    if country == 'US':
        from . import stripe_connect

        status = stripe_connect.confirmed_status(driver) if driver.stripe_account_id else 'not_started'
        method = 'Stripe'
        step = {'ready': READY, 'in_progress': FINISH}.get(status, ADD)
    else:
        bank = DriverBankAccount.objects.filter(driver=driver).first()
        upi = (driver.upi_id or '').strip()
        method = (f'Bank account ••{(bank.account_number or "")[-4:]}' if bank
                  else f'UPI {mask(upi, 5)}' if upi else None)
        if has_payout_handle(driver, 'INR'):
            step = READY
        elif bank is not None and bank.verification_status == 'failed':
            step = FIX
        elif bank is None and not upi:
            step = ADD
        elif not _payout_account_active() or (bank is not None and bank.verification_status == 'pending_config'):
            # Nothing for the driver to do: our RazorpayX account is not switched on yet.
            step = ACTIVATION
        else:
            contact = DriverUPIContact.objects.filter(driver=driver, is_active=True).first()
            step = VERIFYING if bank is not None or contact is not None or upi else ADD
    if step == READY and hold:
        step = HELD
    return {'step': step, 'method': method, 'line': localize(_line(step, method, hold, country), lang),
            'action': localize(ACTIONS.get(step), lang), 'held_until': hold.isoformat() if hold else None}
