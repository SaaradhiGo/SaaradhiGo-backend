"""Direct email: the only place a message is handed to Django's mail backend.

Every email (account links, receipts, KYC/withdrawal/approval notices, samples) comes through
`send_email`, so the QA allowlist, the bounce suppression list and the delivery check apply to
all of them. The policy helpers stay in base.auth_email; this is the way out.
"""

import logging

from django.core.mail import EmailMultiAlternatives, get_connection

logger = logging.getLogger('base.auth_email')  # the log events keep their logger name


def send_email(*, to, subject, body, html=None, attachments=None, country=None, reply_to=None):
    """Hand one message to the configured backend. Returns (sent, reason); never raises.

    `attachments` is a list of (filename, content, mimetype) tuples (a receipt PDF). The reason
    is returned so a caller with somewhere to record it (Receipt.send_failure_reason) can.
    """
    from base.auth_email import (
        _from_address, _market_of, delivery_is_configured, email_suppressed, recipient_allowed,
        with_entity_footer,
    )

    allowed, why = recipient_allowed(to)
    if allowed and email_suppressed(to):
        # SES reported a hard bounce or a complaint for this address (SNS webhook).
        allowed, why = False, 'suppressed after a bounce or complaint'
    if not allowed:
        # The address is NOT logged, for the same reason as below.
        logger.warning(
            'auth_email_blocked reason=%s subject=%r — the message was NOT '
            'sent. Set AUTH_EMAIL_ALLOWLIST to permit a test recipient.',
            why, subject,
        )
        return False, f'blocked: {why}'

    ok, reason = delivery_is_configured()
    if not ok:
        # The address is NOT logged. An auth log that lists the addresses it
        # failed to reach is an account list.
        logger.error(
            'auth_email_undeliverable reason=%s subject=%r — the message was '
            'NOT sent. Configure EMAIL_BACKEND/EMAIL_HOST/DEFAULT_FROM_EMAIL.',
            reason, subject,
        )
        return False, f'undeliverable: {reason}'

    # Every message names the entity operating the recipient's market.
    market = _market_of(to, country)
    body, html = with_entity_footer(body, html, market)

    try:
        message = EmailMultiAlternatives(
            subject=subject,
            body=body,
            from_email=_from_address(market),
            to=[to],
            reply_to=list(reply_to or []),
            connection=get_connection(fail_silently=False),
        )
        if html:
            message.attach_alternative(html, 'text/html')
        for attachment in attachments or ():
            message.attach(*attachment)
        message.send(fail_silently=False)
        return True, ''
    except Exception as exc:  # noqa: BLE001
        logger.error(
            'auth_email_send_failed subject=%r error=%s: %s',
            subject, type(exc).__name__, exc,
        )
        return False, f'{type(exc).__name__}: {exc}'[:512]
