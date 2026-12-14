"""AWS SNS as an SMS provider (alternative adapter; SANDBOX-ONLY until the owner confirms).

  sns.publish(PhoneNumber=<E.164>, Message=<body>, MessageAttributes={SMSType, SenderID?})

Selected per country with NOTIFY_PROVIDERS (`{"sms": {"US": "sns"}}`). It never calls AWS unless
NOTIFY_LIVE_SEND and SNS_LIVE_CONFIRMED are both true (see `integrations.aws_sns`). There is no
per-message delivery webhook (delivery status needs CloudWatch delivery-status logging, a go-live
item), so a message is `sent` once SNS accepts it.
"""

from django.conf import settings

from integrations import aws_sns
from servers.notifications.providers.base import PermanentProviderError, Provider, SendResult


class SnsSms(Provider):
    name = 'sns'
    channels = ('sms',)

    def __init__(self):
        self._client = aws_sns.client()

    def send(self, outbound):
        if not outbound.to_phone:
            raise PermanentProviderError('The recipient has no phone number.')
        attributes = {'AWS.SNS.SMS.SMSType': {
            'DataType': 'String',
            'StringValue': 'Promotional' if outbound.category == 'promotional' else 'Transactional'}}
        sender = getattr(settings, 'SNS_SMS_SENDER_ID', '')
        reg = {}
        if outbound.country == 'IN' and (outbound.registration or {}).get('dlt_template_id'):
            # The row's own ids win; the account's DLT entity and header otherwise.
            # Without a template id the send stays as before (no DLT header or entity).
            reg = dict(outbound.registration or {})
            reg['entity_id'] = reg.get('entity_id') or getattr(settings, 'MSG91_DLT_ENTITY_ID', '')
            reg['sender_id'] = reg.get('sender_id') or getattr(settings, 'MSG91_SENDER_ID', '')
        sender = reg.get('sender_id') or sender
        if sender:
            attributes['AWS.SNS.SMS.SenderID'] = {'DataType': 'String', 'StringValue': sender}
        # India (TRAI DLT): the registered entity and template ids ride with the message.
        for key, name in (('entity_id', 'AWS.MM.SMS.EntityId'),
                          ('dlt_template_id', 'AWS.MM.SMS.TemplateId')):
            if reg.get(key):
                attributes[name] = {'DataType': 'String', 'StringValue': reg[key]}
        reply = aws_sns.call(self._client.publish, 'SMS', PhoneNumber=outbound.to_phone,
                             Message=outbound.body, MessageAttributes=attributes)
        message_id = reply.get('MessageId')
        if not message_id:
            raise PermanentProviderError('SNS accepted the request but returned no MessageId.')
        return SendResult(provider_message_id=message_id, status='sent')
