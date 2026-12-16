"""Direct SMS by market (13 Nov): sign-in codes, trip shares, SOS alerts and on-call pages.

Owner ruling (14 Dec): every +91 number goes through MSG91 only, never AWS SNS; without MSG91
configured the send fails as "not configured". Other markets: `SMS_DIRECT_PROVIDERS` (JSON, e.g.
{"US": "twilio"}) picks the provider by the number's country; a country not listed keeps AWS SNS.

MSG91 needs, per message kind (base/sms_templates.py): the DLT template id
(`MSG91_DLT_TEMPLATE_IDS`) and the MSG91 flow id that carries it (`MSG91_FLOW_IDS`); the flow holds
the sender id (`MSG91_SENDER_ID`) and the DLT entity (`MSG91_DLT_ENTITY_ID`). A text that does not
match its registered template exactly is refused here, before MSG91 or an operator drops it.
"""

import logging
from types import SimpleNamespace

from django.conf import settings

from base import sms_templates
from servers.notifications.providers.base import PermanentProviderError

logger = logging.getLogger(__name__)


def provider_for(phone):
    country = sms_templates.country_of_phone(phone)
    if country == 'IN':
        return 'msg91'  # whatever the table says: India never falls back to SNS
    table = getattr(settings, 'SMS_DIRECT_PROVIDERS', None) or {}
    return (table.get(country) or '').strip().lower()


def production_sms_missing(phone):
    """Production, and nothing can text this number: India without the MSG91 key or OTP ids, or another
    market with no direct provider and AWS SNS not confirmed (17 Nov). False outside production."""
    if not getattr(settings, 'IS_PRODUCTION', False):
        return False
    provider = provider_for(phone)
    if provider == 'msg91':
        # Sign-in is the only caller, so the OTP template's flow and DLT ids must be set too.
        flow = (getattr(settings, 'MSG91_FLOW_IDS', None) or {}).get('otp_in')
        dlt = (getattr(settings, 'MSG91_DLT_TEMPLATE_IDS', None) or {}).get('otp_in')
        return not (getattr(settings, 'MSG91_AUTH_KEY', '') and flow and dlt)
    return not provider and not getattr(settings, 'SNS_LIVE_CONFIRMED', False)


def send(phone, text, kind='', values=None, registration=None):
    """Send through the market's provider. Returns a message id. Raises the provider's
    PermanentProviderError (do not retry) or TransientProviderError (retry). `registration` is
    India's DLT ids (servers.notifications.direct.sms.dlt_registration)."""
    provider = provider_for(phone)
    if provider == 'msg91':
        return _msg91(phone, text, kind, values or {}, registration or {})
    if provider == 'twilio':
        from integrations.sms.twilio import TwilioSms

        result = TwilioSms().send(SimpleNamespace(to_phone=phone, body=text))
        return result.provider_message_id
    raise LookupError(provider)


def _msg91(phone, text, kind, values, registration):
    from integrations.sms import msg91

    if not getattr(settings, 'MSG91_AUTH_KEY', ''):
        raise PermanentProviderError(f'MSG91 not configured for "{kind or "-"}": auth key missing')
    if not kind or kind not in sms_templates.TEMPLATES:
        raise PermanentProviderError('MSG91: this message has no registered DLT template kind')
    if not sms_templates.matches(kind, text):
        raise PermanentProviderError(f'MSG91: the text does not match DLT template "{kind}"')
    flow = (getattr(settings, 'MSG91_FLOW_IDS', None) or {}).get(kind)
    dlt = registration.get('dlt_template_id')
    if not (flow and dlt and getattr(settings, 'MSG91_AUTH_KEY', '')):
        raise PermanentProviderError(
            f'MSG91 not configured for "{kind}": flow id, DLT template id or auth key missing')
    recipient = {'mobiles': ''.join(ch for ch in phone if ch.isdigit())}
    recipient.update({name: str(values.get(name, '')) for name in sms_templates.variables(kind)})
    data = msg91._post(msg91.SMS_URL, {'template_id': flow, 'short_url': '0', 'recipients': [recipient]})
    return str(data.get('message') or '')
