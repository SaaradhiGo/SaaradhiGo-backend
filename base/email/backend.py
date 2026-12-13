"""Django email backend over SES (SESv2 raw send): every EmailMessage the code builds, with its
HTML and text parts, goes out through SES_AWS_REGION with the configuration set, so bounces and
complaints reach the webhook. Allowlist and suppression checks stay in base.auth_email."""
import logging

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)


class SesEmailBackend(BaseEmailBackend):
    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self._client = None

    def open(self):
        if self._client is None:
            from integrations.email.ses import ses_client

            self._client = ses_client()
        return True

    def close(self):
        self._client = None

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        self.open()
        sent = 0
        for message in email_messages:
            recipients = message.recipients()
            if not recipients:
                continue
            kwargs = {
                'FromEmailAddress': message.from_email or settings.DEFAULT_FROM_EMAIL,
                'Destination': {'ToAddresses': recipients},
                'Content': {'Raw': {'Data': message.message().as_bytes(linesep='\r\n')}},
            }
            if getattr(settings, 'SES_CONFIGURATION_SET', ''):
                kwargs['ConfigurationSetName'] = settings.SES_CONFIGURATION_SET
            try:
                self._client.send_email(**kwargs)
                sent += 1
            except Exception as exc:  # noqa: BLE001 - reported per Django's fail_silently contract
                logger.warning('ses_send_failed error=%s', type(exc).__name__)
                if not self.fail_silently:
                    raise
        return sent
