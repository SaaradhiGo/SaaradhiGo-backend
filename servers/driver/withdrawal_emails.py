"""A withdrawal that becomes `completed` (paid) or `failed` emails the driver after the change
commits. Signals, so none of the payout paths change; the status before the save is read in
pre_save, as admin_audit.access_audit does."""

import logging

from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)

TEMPLATES = {'completed': 'payout.withdrawal_paid', 'failed': 'payout.withdrawal_failed'}


@receiver(pre_save, sender='driver.WithdrawalRequest', dispatch_uid='withdrawal_email_before')
def _remember_status(sender, instance, raw=False, update_fields=None, **kwargs):
    instance._status_before_save = None
    if raw or not instance.pk or (update_fields is not None and 'status' not in update_fields):
        return
    instance._status_before_save = (sender.objects.filter(pk=instance.pk)
                                    .values_list('status', flat=True).first())


@receiver(post_save, sender='driver.WithdrawalRequest', dispatch_uid='withdrawal_email_after')
def _email_on_change(sender, instance, created=False, raw=False, **kwargs):
    before = getattr(instance, '_status_before_save', None)
    key = TEMPLATES.get(instance.status)
    if raw or created or key is None or before is None or before == instance.status:
        return
    try:
        send_withdrawal_email(instance, key)
    except Exception:  # noqa: BLE001 - an email never breaks a payout save
        logger.exception('withdrawal_email_schedule_failed withdrawal=%s', instance.pk)


def send_withdrawal_email(withdrawal, key):
    from django.utils import timezone

    from base.emails import Money, send_after_commit
    from base.market_time import driver_timezone
    from base.money import from_minor

    from .kyc_emails import driver_country

    driver = withdrawal.driver
    currency = withdrawal.currency
    fee_minor = withdrawal.fee_minor or 0
    facts = {'amount': Money(from_minor(withdrawal.amount_minor, currency), currency),
             'when': timezone.now(), 'tz': str(driver_timezone(driver))}
    if key == 'payout.withdrawal_paid':
        facts.update(fee=Money(from_minor(fee_minor, currency), currency) if fee_minor else None,
                     net=Money(from_minor(withdrawal.amount_minor - fee_minor, currency), currency),
                     method=withdrawal.payout_method)
    send_after_commit(key, driver.user_id, facts, country=driver_country(driver))
