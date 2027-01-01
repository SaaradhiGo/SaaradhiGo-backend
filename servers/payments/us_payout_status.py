"""Re-check a US payout (a Stripe Connect transfer) with Stripe (owner, round 21).

From the console (one payout, `finance.payout`) and on a schedule (`payments.recheck_us_payouts`,
every day). What Stripe says decides:

* the transfer stands and we still had it as `processed` -> `completed` (Paid);
* the transfer stands and it is already Paid -> nothing moves; the check is recorded;
* the transfer was reversed after it was paid -> the existing reversal path
  (`reverse_paid_payout`): status `reversed`, the amount credited back as a new ledger line,
  a Finance alert and a message to the driver. Idempotent;
* reversed before we had it as Paid -> nothing moves; a Finance alert asks a person to look
  (the refund of an unpaid payout is the webhook's job);
* refunded here while the transfer stands -> frozen for Finance (`payout_conflict.freeze`);
* no answer from Stripe -> nothing moves.

Only USD withdrawals sent as Stripe Connect transfers are checked. Money moves only through
`reverse_paid_payout`, which is append-only.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

STRIPE_MODE = 'STRIPE_CONNECT'
RECHECK_DAYS = 30
RECHECK_LIMIT = 200


def _gateway():
    from servers.payments.payment_gateways.factory import get_payment_gateway_for_payouts

    gateway = get_payment_gateway_for_payouts('US')
    return gateway if gateway and callable(getattr(gateway, 'get_payout_status', None)) else None


def checkable(withdrawal):
    return (str(withdrawal.currency or '').upper() == 'USD'
            and withdrawal.payout_mode == STRIPE_MODE
            and bool(withdrawal.payout_reference_id))


def _alert_needs_review(row, provider):
    from base import refs
    from base.money import format_money
    from servers.command_centre.models import FINANCE_PAYOUT_REVERSED, WARNING
    from servers.command_centre.services import raise_alert

    city = getattr(row.driver, 'home_city', None)
    raise_alert(
        FINANCE_PAYOUT_REVERSED, severity=WARNING,
        title=(f'{refs.payout_ref(row)} of {format_money(row.amount, row.currency)}: Stripe says '
               f'{provider.lower() or "nothing"} while we have it {row.status}; please check')[:200],
        payload={'withdrawal_id': row.id, 'driver_id': row.driver_id, 'status': row.status,
                 'provider_status': provider, 'amount_minor': row.amount_minor,
                 'currency': row.currency, 'payout_reference_id': row.payout_reference_id or ''},
        source_type='withdrawal_recheck', source_id=str(row.id), city=city)


def recheck(withdrawal_id, *, gateway=None, on_result=None):
    """Ask Stripe about one US payout and apply the answer. Returns a dict with `outcome`:
    paid, still_paid, reversed, conflict, needs_review, unknown, not_checkable.

    Stripe is asked before the row is locked. `on_result(result)` runs inside the same
    transaction as the change (the console writes its audit row there)."""
    from servers.driver.models import WithdrawalRequest
    from servers.payments.payout_conflict import REFUNDED_STATUSES, freeze
    from servers.payments.payout_paid import record_paid
    from servers.payments.payout_reversal import reverse_paid_payout

    w = WithdrawalRequest.objects.get(pk=withdrawal_id)
    if not checkable(w):
        return {'outcome': 'not_checkable', 'status': w.status}
    gateway = gateway or _gateway()
    info = gateway.get_payout_status(w.payout_reference_id) if gateway else None
    checked_at = timezone.now()
    if not info:
        logger.warning('us_payout_recheck_unknown', extra={'withdrawal_id': w.id})
        return {'outcome': 'unknown', 'status': w.status, 'checked_at': checked_at}
    provider = str(info.get('status') or '').upper()
    stored = provider.lower()
    reversed_ = info.get('bucket') == 'reversed' or provider == 'REVERSED'
    with transaction.atomic():
        row = (WithdrawalRequest.objects.select_for_update(of=('self',))
               .select_related('driver__user_id', 'driver__home_city').get(pk=w.pk))
        if reversed_ and row.status == 'completed':
            reverse_paid_payout(row, provider_status=stored)
            outcome = 'reversed'
        elif reversed_ and row.status == 'reversed':
            outcome = 'reversed'
        elif reversed_ and row.status in REFUNDED_STATUSES:
            outcome = 'still_refunded'          # failed and refunded here, reversed there: agree
        elif reversed_:
            _alert_needs_review(row, provider)  # reversed before we had it paid
            outcome = 'needs_review'
        elif row.status == 'processed':
            record_paid(row, provider_status=stored, provider='stripe_connect',
                        payout_id=info.get('payout_id') or row.payout_reference_id,
                        reference_id=row.payout_reference_id)
            outcome = 'paid'
        elif row.status == 'completed':
            outcome = 'still_paid'              # nothing changes
        elif row.status in REFUNDED_STATUSES:
            # Refunded here, yet the transfer stands: paid twice. Frozen for Finance, as the
            # webhook does (AUDIT 27.72).
            freeze(row, provider_status=stored, provider='stripe_connect',
                   payout_id=info.get('payout_id') or '')
            outcome = 'conflict'
        elif row.status in ('conflict',):
            outcome = 'conflict'
        else:
            _alert_needs_review(row, provider)
            outcome = 'needs_review'
        result = {'outcome': outcome, 'status': row.status, 'provider_status': stored,
                  'checked_at': checked_at}
        if on_result is not None:
            on_result(result)
    if outcome in ('needs_review', 'conflict'):
        logger.warning('us_payout_recheck_' + outcome, extra={
            'withdrawal_id': w.id, 'status': row.status, 'provider_status': stored})
    return result


def recheck_recent(days=RECHECK_DAYS, limit=RECHECK_LIMIT, gateway=None):
    """The scheduled sweep: US payouts sent in the last `days`, newest first: in flight, Paid
    (a reversal can come after Paid) and failed/refunded (a transfer that still stands is a
    payout paid twice). Returns counts per outcome."""
    from servers.driver.models import WithdrawalRequest

    gateway = gateway or _gateway()
    if gateway is None:
        return {'ok': False, 'reason': 'no_us_payout_provider'}
    since = timezone.now() - timedelta(days=days)
    ids = list(WithdrawalRequest.objects
               .filter(currency='USD', payout_mode=STRIPE_MODE,
                       status__in=('processed', 'completed', 'failed', 'rejected'),
                       processed_at__gte=since)
               .exclude(payout_reference_id__isnull=True).exclude(payout_reference_id='')
               .order_by('-processed_at').values_list('id', flat=True)[:limit])   # newest first
    counts = {}
    for wid in ids:
        try:
            outcome = recheck(wid, gateway=gateway)['outcome']
        except Exception:  # noqa: BLE001 - one bad row never stops the sweep
            logger.exception('us_payout_recheck_failed', extra={'withdrawal_id': wid})
            outcome = 'error'
        counts[outcome] = counts.get(outcome, 0) + 1
    logger.info('us_payout_recheck_done', extra={'checked': len(ids), **counts})
    return {'ok': True, 'checked': len(ids), **counts}
