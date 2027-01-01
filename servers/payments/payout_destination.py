"""Has this driver told us where to send their money?

A withdrawal or payout with nowhere to go is a request nobody can complete:
it sits in the queue, a checker approves it, and the gateway step fails. The
owner's rule (2026-11-03): refuse it at the start and tell the driver why.

"Somewhere" is the payout run's own rule (`weekly_payout.has_payout_handle`:
an active UPI contact or a bank account) plus the UPI ID the driver typed into
their profile, which is what the payout step turns into a contact.
"""

MISSING_CODE = 'PAYOUT_DETAILS_MISSING'
MISSING_MESSAGE = 'Add your UPI ID or bank account in Payout details before you withdraw.'
#: Round 20: a US driver is paid through Stripe, never UPI or a typed bank account.
MISSING_MESSAGE_US = 'Set up Stripe in Payout details before you withdraw.'
#: What an operator sees on a payout that cannot be sent.
MISSING_FOR_OPERATORS = 'No payout details on file'
#: Bank or UPI changed (10 Nov): payouts wait this long, and the driver is told by SMS.
HOLD_HOURS = 24
HELD_CODE = 'PAYOUT_DETAILS_CHANGED'


def payout_hold_until(driver, now=None):
    """When payouts may resume after a bank or UPI change, or None when they are not held."""
    from datetime import timedelta

    from django.utils import timezone

    changed = getattr(driver, 'payout_details_changed_at', None)
    if not changed:
        return None
    until = changed + timedelta(hours=HOLD_HOURS)
    return until if until > (now or timezone.now()) else None


def held_message(until, driver=None):
    """In the driver's own time and market style (15 Nov): "Nov 15, 7:30 PM" in the USA."""
    from django.utils import timezone

    from base.market_dates import clock, day_month

    if driver is None:
        local, country = timezone.localtime(until), ''
    else:
        from base.market_time import driver_timezone
        from servers.payments.payout_config import driver_payout_country

        local, country = until.astimezone(driver_timezone(driver)), driver_payout_country(driver) or ''
    return ('Your payout details changed recently. For your safety, payouts resume at '
            f'{day_month(local, country)}, {clock(local, country)}.')


def has_payout_destination(driver, currency=''):
    """Round 20: in dollars the destination is the Stripe account Stripe confirms, never a typed
    UPI ID (the India rule refused every US driver: run 19's $25.30 showed "No payout details on
    file" for a driver whose Stripe account was ready). `currency` empty = the driver's own."""
    from servers.payments.weekly_payout import has_payout_handle

    if not currency:
        from servers.driver.services import driver_currency
        currency = driver_currency(driver)
    if str(currency or '').upper() == 'USD':
        return has_payout_handle(driver, 'USD')
    if (getattr(driver, 'upi_id', None) or '').strip():
        return True
    return has_payout_handle(driver, currency)


#: Details are on file but money cannot be sent yet (8 Dec): the API refuses, the app hides.
NOT_ACTIVE_CODE = 'PAYOUTS_NOT_ACTIVE'
#: What a checker sees on a payout whose driver's account cannot be paid yet.
NOT_ACTIVE_FOR_OPERATORS = 'Payout account not active yet'


def payouts_active(driver, currency):
    """Could a payout be sent now? The payout run's own rule (`has_payout_handle`): a UPI
    fund account RazorpayX created or a bank account it verified; in the USA a Stripe account
    Stripe confirms. A typed UPI ID alone is not enough (8 Dec: a ₹186 request on QA was
    accepted on a typed UPI ID while SaaradhiGo's payout account was not active)."""
    from servers.payments.weekly_payout import has_payout_handle

    return has_payout_handle(driver, currency)


def not_active_message(driver, country):
    """The driver's own payout-setup line, e.g. "... payouts start once SaaradhiGo activates
    your payout account"."""
    from servers.driver.payout_setup import setup

    return setup(driver, country)['line']


def destination_label(driver):
    """Where a payout goes, masked for the confirmation: "HDFC Bank ••1234" or "UPI ••kaxis".
    None when nothing is on file. Never the full account number or UPI ID."""
    from servers.driver.models import DriverBankAccount

    bank = DriverBankAccount.objects.filter(driver=driver).order_by('-id').first()
    if bank is not None and bank.account_number:
        return f'{(bank.bank_name or "Bank").strip()} \u2022\u2022{bank.account_number[-4:]}'
    upi = (getattr(driver, 'upi_id', None) or '').strip()
    if upi:
        return f'UPI \u2022\u2022{upi[-5:]}'
    return None
