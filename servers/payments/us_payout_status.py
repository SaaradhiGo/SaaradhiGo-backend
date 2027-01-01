"""Re-check a US payout (a Stripe Connect transfer) with Stripe (owner, round 21).

From the console (one payout, `finance.payout`) and on a schedule (`payments.recheck_us_payouts`,
every day). What Stripe says decides:

* the transfer stands and we still had it as `processed` -> `completed` (Paid);
* the transfer stands and it is already Paid -> nothing moves; the check is recorded;
* the transfer was reversed after it was paid -> the existing reversal path
  (`reverse_paid_payout`): status `reversed`, the amount credited back as a new ledger line,
  a Finance alert and a message to the driver. Idempotent;
* reversed before we had it as Paid, or Stripe has no such transfer -> nothing moves; it is
  reported for a person to look at (the refund of an unpaid payout is the webhook's job).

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


def recheck(withdrawal_id, *, gateway=None):
    """Ask Stripe about one US payout and apply the answer. Returns a dict with `outcome`:
    paid, still_paid, reversed, needs_review, unknown, not_checkable."""
    from servers.driver.models import WithdrawalRequest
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
    reversed_ = info.get('bucket') == 'reversed' or provider == 'REVERSED'
    with transaction.atomic():
        row = (WithdrawalRequest.objects.select_for_update(of=('self',))
               .select_related('driver__user_id', 'driver__home_city').get(pk=w.pk))
        if reversed_ and row.status == 'completed':
            reverse_paid_payout(row, provider_status=provider)
            outcome = 'reversed'
        elif reversed_:
            outcome = 'reversed' if row.status == 'reversed' else 'needs_review'
        elif row.status == 'processed':
            row.status, row.payout_status = 'completed', provider
            row.save(update_fields=['status', 'payout_status'])
            outcome = 'paid'
        elif row.status == 'completed':
            if row.payout_status != provider:
                row.payout_status = provider
                row.save(update_fields=['payout_status'])
            outcome = 'still_paid'
        else:
            outcome = 'needs_review'
    if outcome == 'needs_review':
        logger.warning('us_payout_recheck_needs_review', extra={
            'withdrawal_id': w.id, 'status': row.status, 'provider_status': provider})
    return {'outcome': outcome, 'status': row.status, 'provider_status': provider,
            'checked_at': checked_at}


def recheck_recent(days=RECHECK_DAYS, limit=RECHECK_LIMIT, gateway=None):
    """The scheduled sweep: US payouts sent in the last `days` that are in flight or Paid
    (a reversal can come after Paid). Returns counts per outcome."""
    from servers.driver.models import WithdrawalRequest

    gateway = gateway or _gateway()
    if gateway is None:
        return {'ok': False, 'reason': 'no_us_payout_provider'}
    since = timezone.now() - timedelta(days=days)
    ids = list(WithdrawalRequest.objects
               .filter(currency='USD', payout_mode=STRIPE_MODE,
                       status__in=('processed', 'completed'), processed_at__gte=since)
               .exclude(payout_reference_id__isnull=True).exclude(payout_reference_id='')
               .order_by('processed_at').values_list('id', flat=True)[:limit])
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
