"""Direct device push over FCM: ride offers, trip events, SOS and safety pages.

`send_push_notification` enqueues `send_push_notification_task` and returns at once, so request
and websocket handlers never wait on Google. The Celery name is unchanged
(`auth_user.send_push_notification_task`); `servers.auth_user.services` re-exports these names.
"""

import logging
import re

from celery import shared_task
from django.contrib.auth import get_user_model

from integrations.push import fcm_direct

logger = logging.getLogger(__name__)

# Initialise Firebase on module load if credentials exist (the vendor SDK lives in
# integrations/push/fcm_direct.py; this module never imports it).
fcm_direct.ensure_initialised()


def _clear_fcm_token(user_id):
    """Drop a stale FCM token so we don't keep retrying it forever."""
    try:
        User = get_user_model()
        User.objects.filter(pk=user_id).update(fcm_token=None)
        logger.info(f"Cleared stale FCM token for user {user_id}")
    except Exception as e:
        logger.error(f"Failed to clear stale FCM token for user {user_id}: {e}")


@shared_task(
    name='auth_user.send_push_notification_task',
    bind=True,
    max_retries=3,
    default_retry_delay=15,
    acks_late=True,
)
def send_push_notification_task(self, user_id, title, body, data=None):
    """Celery task: send a push notification to a user by id.

    Stale tokens (UnregisteredError, SenderIdMismatchError) are cleared from
    the user row so we stop retrying them. Transient errors are retried up
    to 3 times with a 15s backoff.
    """
    if not fcm_direct.is_initialised():
        logger.warning("Firebase Admin not initialized. Skipping push.")
        return False

    User = get_user_model()
    try:
        user = User.objects.only('id', 'fcm_token').get(pk=user_id)
    except User.DoesNotExist:
        logger.warning(f"FCM task: user {user_id} no longer exists")
        return False

    token = user.fcm_token
    if not token:
        return False

    try:
        response = fcm_direct.send(token, title, body, data)
        logger.info(f"FCM sent to user {user_id}: {response}")
        return True
    except fcm_direct.InvalidTokenError as e:
        # Token is permanently invalid — clear it so we stop retrying.
        logger.info(f"FCM token invalid for user {user_id} ({e}); clearing")
        _clear_fcm_token(user_id)
        return False
    except fcm_direct.QuotaExceededError as exc:
        logger.warning(f"FCM quota exceeded for user {user_id}; retrying")
        raise self.retry(exc=exc, countdown=30)
    except Exception as exc:
        logger.error(f"FCM send failed for user {user_id}: {exc}")
        # Transient errors → bounded retry.
        try:
            raise self.retry(exc=exc)
        except self.MaxRetriesExceededError:
            return False


_PUSH_PHONE = re.compile(r'\+\d[\d \-]{7,}\d|\b\d{10,}\b|\b\d{5} \d{5}\b')


def push_safe(text):
    """Push text shows on a locked screen: never a phone number (names and places are kept
    out at the call sites and in push templates)."""
    return _PUSH_PHONE.sub('a number', text or '')


def send_push_notification(user, title, body, data=None):
    """Enqueue an FCM task and return immediately (True when enqueued)."""
    user_id = getattr(user, 'id', None) or getattr(user, 'pk', None)
    if not user_id:
        return False
    if not getattr(user, 'fcm_token', None):
        # Cheap fast-path: if the in-memory user object already shows no
        # token, don't bother enqueuing.
        logger.info(f"User {user_id} has no FCM token. Skipping push notification.")
        return False

    title, body = push_safe(title), push_safe(body)
    try:
        send_push_notification_task.delay(user_id, title, body, data or {})
        return True
    except Exception as e:
        logger.error(f"Failed to enqueue FCM task for user {user_id}: {e}")
        return False


def send_test_push(user):
    """QA test push, sent now (not queued). Returns an outcome word or the error class name,
    never the token; the caller refuses production."""
    fcm_direct.ensure_initialised()
    if not fcm_direct.is_initialised():
        return 'push disabled'
    if not user.fcm_token:
        return 'no device token'
    try:
        fcm_direct.send(user.fcm_token, 'SaaradhiGo test', 'QA push test. You can ignore this.',
                        {'type': 'qa_push_test'})
        return 'sent'
    except Exception as exc:  # noqa: BLE001 -- class name only, never the token
        return f'failed ({type(exc).__name__})'
