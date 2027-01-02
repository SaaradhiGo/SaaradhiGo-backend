"""Direct SMS: sign-in codes, trip shares, SOS alerts and on-call pages.

`send_sms` stashes the text and enqueues `send_sms_task`; the text never travels as a task
argument (see SMS_MESSAGE_CACHE_PREFIX). The task's Celery name stays `base.utils.send_otp_via_sns`
so queued tasks survive the move and the recovery policy keeps describing it.

India: every +91 SMS goes through MSG91 only (owner ruling, 14 Dec), with the DLT template id of
its kind (`MSG91_DLT_TEMPLATE_IDS[kind]`); the MSG91 flow holds the entity and header. Without
MSG91 configured the send fails terminal ("not configured"); it never falls back to AWS SNS.
"""

import logging
import uuid
from typing import Any, Dict

from celery import shared_task
from celery.exceptions import Retry
from django.conf import settings
from django.core.cache import cache

from base import sms_templates
from integrations.sms.sns_otp import (
    OtpTerminalError, OtpTransientError, get_sns_client, publish_otp,
)

logger = logging.getLogger(__name__)

# The SMS text never travels as a task argument. It carries the login OTP, and
# task arguments are copied to places a secret must not go: the Redis broker,
# the worker's "received" log line, and Sentry, whose CeleryIntegration
# attaches args/kwargs to every event from a failing task. The caller stashes
# the text in the cache (Redis, shared by web and worker) under a random id,
# and only that id is enqueued. The task reads the text and deletes it once
# the send is final, so it lives no longer than one delivery.
SMS_MESSAGE_CACHE_PREFIX = 'sms_message:'
SMS_MESSAGE_TTL_SECONDS = 600  # the login OTP's own lifetime; a later send is useless anyway


def stash_sms_message(message: str, ttl: int = SMS_MESSAGE_TTL_SECONDS, kind: str = '',
                      values=None) -> str:
    """Store an SMS text for `send_sms_task` and return the reference to enqueue.

    `kind` and `values` name its template in base/sms_templates.py (India DLT needs them); they
    ride in the cache with the text, never in the task arguments."""
    ref = uuid.uuid4().hex
    payload = {'text': message, 'kind': kind, 'values': dict(values or {})} if kind else message
    cache.set(f'{SMS_MESSAGE_CACHE_PREFIX}{ref}', payload, ttl)
    return ref


def send_sms(phone, text, *, kind='', values=None, ttl=SMS_MESSAGE_TTL_SECONDS, safety=False):
    """Stash `text` and enqueue its send. `safety` puts it on the `safety` queue (SOS, on-call
    pages, SOS trip links). Returns the Celery result; raises if the broker refuses."""
    from servers.auth_user.phone_identity import is_placeholder_phone
    if is_placeholder_phone(phone):
        return None  # an email-only or test account has no number to text
    ref = stash_sms_message(text, ttl=ttl, kind=kind, values=values)
    if safety:
        return send_sms_task.apply_async((phone, ref), **settings.SAFETY_TASK_OPTIONS)
    return send_sms_task.delay(phone, ref)


def sms_route_missing(phone):
    """Production with nothing able to text this number (no provider for its market)."""
    from integrations.sms.direct import production_sms_missing

    return production_sms_missing(phone)


def dlt_registration(phone, kind):
    """The DLT template id an India SMS of `kind` must carry (MSG91 refuses the send without it).
    Empty for any other market. Values come from settings and are never logged."""
    if sms_templates.country_of_phone(phone) != 'IN':
        return {}
    ids = getattr(settings, 'MSG91_DLT_TEMPLATE_IDS', None) or {}
    template_id = str(ids.get(kind) or '') if kind else ''
    if not template_id:
        logger.warning('sms_dlt_template_missing kind=%s', kind or '-')
        return {}
    return {'dlt_template_id': template_id}


#: The sign-in code kinds (base/sms_templates.otp_kind). Only these may use SMS_OTP_OPEN_COUNTRIES.
OTP_KINDS = frozenset({'otp', 'otp_in'})
OPEN_OTP_COUNT_PREFIX = 'sms_otp_open_day:'
OPEN_OTP_COUNTED_PREFIX = 'sms_otp_open_counted:'
OTP_DAILY_PREFIX = 'otp_daily:'
#: Round 20 (owner): real sign-in codes per number per day, outside production.
OTP_DAILY_LIMIT = 20


def _otp_daily_key(phone):
    from django.utils import timezone
    digits = ''.join(ch for ch in str(phone or '') if ch.isdigit())
    return f'{OTP_DAILY_PREFIX}{timezone.now():%Y-%m-%d}:{digits}'


def otp_daily_limit_reached(phone):
    """True when this number already had OTP_DAILY_LIMIT real codes today (never in production)."""
    if getattr(settings, 'IS_PRODUCTION', False):
        return False
    return int(cache.get(_otp_daily_key(phone)) or 0) >= OTP_DAILY_LIMIT


def count_otp_sent(phone):
    """One real code queued for `phone` today (outside production). Never raises."""
    if getattr(settings, 'IS_PRODUCTION', False):
        return
    key = _otp_daily_key(phone)
    try:
        cache.add(key, 0, 2 * 86400)
        cache.incr(key)
    except Exception:  # noqa: BLE001 - counting never blocks a sign-in
        logger.warning('otp_daily_count_failed')


def sms_recipient_allowed(phone, kind='', ref=''):
    """Production texts anyone; QA and every other environment only its test numbers, except
    sign-in codes to a country in SMS_OTP_OPEN_COUNTRIES (round 20: QA India), within the daily cap."""
    if not getattr(settings, 'SMS_TEST_ALLOWLIST_ENFORCED', True):
        return True
    from servers.notifications.config import on_allowlist
    if on_allowlist(phone):
        return True
    return open_otp_allowed(phone, kind, ref)


def otp_can_reach(phone):
    """Round 22 (owner): whether a sign-in code could reach this number in this environment, asked
    before "code sent" is answered, so no screen (apps or website) waits for a text that never goes.
    The same rule as the send: production texts anyone; elsewhere the allowlisted test numbers and
    the open countries (QA: India, with its daily limits). Counts nothing."""
    if not getattr(settings, 'SMS_TEST_ALLOWLIST_ENFORCED', True):
        return True
    from servers.notifications.config import on_allowlist
    if on_allowlist(phone):
        return True
    if sms_templates.country_of_phone(phone) not in (getattr(settings, 'SMS_OTP_OPEN_COUNTRIES', None) or ()):
        return False
    # The shared daily cost cap of open codes (open_otp_allowed): past it, no code would go out.
    from django.utils import timezone
    sent = int(cache.get(f'{OPEN_OTP_COUNT_PREFIX}{timezone.now():%Y-%m-%d}') or 0)
    return sent < int(getattr(settings, 'SMS_OTP_OPEN_DAILY_CAP', 200) or 0)


def open_otp_allowed(phone, kind, ref=''):
    """True when a sign-in code to a number off the allowlist may go out (and counts it).

    Only the sign-in code kinds, only countries in SMS_OTP_OPEN_COUNTRIES, and at most
    SMS_OTP_OPEN_DAILY_CAP such codes per UTC day across every number (a cost guard; the
    per-number limits are the /auth/otp/ throttles)."""
    if kind not in OTP_KINDS:
        return False
    if sms_templates.country_of_phone(phone) not in (getattr(settings, 'SMS_OTP_OPEN_COUNTRIES', None) or ()):
        return False
    from django.utils import timezone
    key = f'{OPEN_OTP_COUNT_PREFIX}{timezone.now():%Y-%m-%d}'
    cache.add(key, 0, 2 * 86400)
    # One message counts once, however many times Celery retries it.
    if ref and not cache.add(f'{OPEN_OTP_COUNTED_PREFIX}{ref}', 1, 86400):
        sent = int(cache.get(key) or 0)
    else:
        try:
            sent = cache.incr(key)
        except ValueError:                               # evicted between add and incr
            cache.set(key, 1, 2 * 86400)
            sent = 1
    if sent > int(getattr(settings, 'SMS_OTP_OPEN_DAILY_CAP', 200) or 0):
        logger.warning('sms_blocked reason=open_otp_daily_cap')  # never the number
        return False
    logger.info('sms_allowed reason=open_otp country=%s today=%s', sms_templates.country_of_phone(phone), sent)
    return True


@shared_task(
    name='base.utils.send_otp_via_sns',
    bind=True,
    max_retries=3,
    default_retry_delay=5,
    retry_backoff=True,
    retry_jitter=True,
)
def send_sms_task(self, phone_number: str, message_ref: str) -> Dict[str, Any]:
    """Send one stashed SMS: MSG91 for India (always), Twilio when SMS_DIRECT_PROVIDERS names it
    for the number's market, else AWS SNS.

    Transient failures raise so Celery retries them, with backoff. Terminal failures (a malformed
    number, an opted-out recipient, a text that does not match its DLT template) return a dict,
    because retrying those only delays the same answer.
    """
    message_key = f'{SMS_MESSAGE_CACHE_PREFIX}{message_ref}'
    try:
        stashed = cache.get(message_key) if message_ref else None
        kind, values = '', {}
        if isinstance(stashed, dict):
            message, kind, values = stashed.get('text'), stashed.get('kind', ''), stashed.get('values') or {}
        else:
            message = stashed
        from servers.auth_user.phone_identity import is_placeholder_phone
        if is_placeholder_phone(phone_number):
            return {"success": False, "error": "No phone number on file"}
        if phone_number and not sms_recipient_allowed(phone_number, kind, message_ref):
            cache.delete(message_key)
            logger.warning('sms_blocked reason=not_on_test_allowlist kind=%s', kind or '-')  # never the number
            return {"success": False, "error": "not on test allowlist", "terminal": True}
        if not phone_number or not message:
            # Missing, expired (the TTL outlived every retry) or already sent.
            # Terminal: retrying cannot bring the text back.
            logger.warning("Missing phone_number or SMS message (expired or already sent)")
            return {
                "success": False,
                "error": "Phone number and message are required",
                "terminal": True,
            }

        registration = dlt_registration(phone_number, kind)
        from integrations.sms import direct as direct_sms
        if direct_sms.provider_for(phone_number):
            from servers.notifications.providers.base import (
                PermanentProviderError, TransientProviderError)
            try:
                message_id = direct_sms.send(phone_number, message, kind, values, registration)
            except PermanentProviderError as exc:
                cache.delete(message_key)
                # By kind and provider only: never the number or the text (SOS failures show here).
                logger.error('otp_send_terminal provider=%s kind=%s reason=%s',
                             direct_sms.provider_for(phone_number), kind or '-', str(exc)[:200])
                return {'success': False, 'error': str(exc)[:200], 'terminal': True}
            except TransientProviderError as exc:
                logger.error('otp_send_failure reason=direct_transient retry=%s/%s',
                             self.request.retries, self.max_retries)
                raise self.retry(exc=exc)
            cache.delete(message_key)
            logger.info('sms_sent provider=%s kind=%s', direct_sms.provider_for(phone_number), kind or '-')
            return {'success': True, 'message_id': message_id}

        client = get_sns_client()
        if client is None:
            # Configuration or credentials: commonly transient (a credential refresh, a metadata
            # endpoint hiccup), so retried rather than reported as done.
            logger.error(
                "otp_send_failure reason=sns_client_unavailable retry=%s/%s",
                self.request.retries, self.max_retries,
            )
            raise self.retry(exc=RuntimeError('SNS client unavailable'))

        message_id = publish_otp(client, phone_number, message)
        cache.delete(message_key)

        logger.info("OTP sent successfully kind=%s", kind or '-')  # never the number: logs are not private
        return {
            "success": True,
            "message_id": message_id
        }

    except OtpTerminalError as e:
        cache.delete(message_key)
        logger.error(
            "otp_send_terminal reason=sns_client_error code=%s kind=%s", e.code, kind or '-',
        )
        return {
            "success": False,
            "error": e.message,
            "terminal": True,
        }
    except OtpTransientError as e:
        logger.error(
            "otp_send_failure reason=%s retry=%s/%s",
            'botocore_error' if e.code == 'botocore_error' else f'sns_client_error code={e.code}',
            self.request.retries, self.max_retries,
        )
        raise self.retry(exc=e.cause)
    except Retry:
        # self.retry() signals by raising. Never swallow it into the generic handler below.
        raise
    except Exception as e:
        logger.exception(
            "otp_send_failure reason=unexpected retry=%s/%s",
            self.request.retries, self.max_retries,
        )
        raise self.retry(exc=e)
