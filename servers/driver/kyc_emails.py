"""The driver's KYC decision by email (templates driver_kyc_approved / driver_kyc_rejected), queued
after the decision commits. The rejection reason is the one the operator wrote for the driver."""


def driver_country(driver):
    from servers.payments.payout_config import driver_payout_country

    try:
        return driver_payout_country(driver) or getattr(driver.user_id, 'country', '') or 'IN'
    except Exception:  # noqa: BLE001 - the market only picks the footer and formats
        return 'IN'


def send_kyc_decision(driver):
    from base.emails import send_after_commit

    if driver.doc_status == 'approved':
        send_after_commit('driver.kyc_approved', driver.user_id, {}, country=driver_country(driver))
    elif driver.doc_status == 'rejected':
        send_after_commit('driver.kyc_rejected', driver.user_id, {'reason': driver.doc_rejection_reason or ''},
                          country=driver_country(driver))
