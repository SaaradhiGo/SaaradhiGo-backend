"""Direct FCM push through firebase_admin: the sender `servers.notifications.direct.push` uses.

This is the OLD direct-push path (ride offers, SOS, safety), moved behind `integrations/` so no
business module imports the vendor SDK. The app is initialised once, at import of
`servers.notifications.direct.push`, from FIREBASE_CREDENTIALS_JSON (or the credentials file),
and with no credentials push is disabled and `is_initialised()` is False. The notifications
module's `FcmPush` adapter shares this same app.

The business layer sees only: `ensure_initialised()`, `is_initialised()`, `send()`,
`android_channel()` and the typed errors `InvalidTokenError` and `QuotaExceededError`.
"""

import json
import logging
import os
import re
import time

import firebase_admin
from django.conf import settings
from firebase_admin import credentials, messaging

logger = logging.getLogger(__name__)


_SAFETY = {'sos', 'safety', 'incident', 'emergency'}
_PAYMENTS = ('payment', 'payout', 'receipt', 'wallet', 'refund')


def android_channel(kind):
    """The Android notification channel the apps create (16 Dec) for a push's type or template key:
    'safety', 'payments' or 'rides'."""
    words = [w for w in re.split(r'[^a-z]+', str(kind or '').lower()) if w]
    if any(w in _SAFETY for w in words):
        return 'safety'
    if any(w.startswith(_PAYMENTS) for w in words):
        return 'payments'
    return 'rides'


def android_config(kind):
    return messaging.AndroidConfig(
        notification=messaging.AndroidNotification(channel_id=android_channel(kind)))


# 22 Dec (device feedback): a ride offer must ring like a call on a locked or backgrounded phone.
# A push with a `notification` block is drawn by Android itself (one quiet line, no full-screen
# alert), so an offer goes as a high-priority DATA-ONLY message: the driver app's background
# handler shows its own full-screen, ringing notification on the `ride_requests` channel. The
# title and body ride in the data for that handler. It expires with the offer: a phone that was
# off must not ring for a ride that is gone.
RINGING_TYPES = {'ride_request'}
#: Round 16: silent, data-only orders to the driver app, e.g. stop ringing for an offer another
#: driver took or the rider cancelled. Nothing is shown; the app's handler acts on it.
SILENT_TYPES = {'offer_closed'}
#: iOS delivers a silent push only as a low-priority background push with content-available.
SILENT_APNS = messaging.APNSConfig(
    headers={'apns-priority': '5', 'apns-push-type': 'background'},
    payload=messaging.APNSPayload(aps=messaging.Aps(content_available=True)))


def ringing_message(token, title, body, payload):
    ttl = 90
    expires = payload.get('expires_at')
    if expires:
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime
        at = parse_datetime(expires)
        if at is not None:
            left = int((at - timezone.now()).total_seconds())
            if left <= 0:
                return None
            ttl = min(300, left)
    return messaging.Message(
        data={**payload, 'title': str(title or ''), 'body': str(body or '')},
        android=messaging.AndroidConfig(priority='high', ttl=ttl),
        apns=ringing_apns(title, body, ttl),
        token=token,
    )


def ringing_apns(title, body, ttl):
    # iOS will not wake a closed app for data-only pushes, so iPhones get a visible alert instead:
    # time-sensitive (breaks through Focus; iOS has no full-screen intent), gone when the offer is.
    return messaging.APNSConfig(
        headers={'apns-priority': '10', 'apns-push-type': 'alert',
                 'apns-expiration': str(int(time.time()) + ttl)},
        payload=messaging.APNSPayload(aps=messaging.Aps(
            alert=messaging.ApsAlert(title=str(title or ''), body=str(body or '')),
            sound='default', category='ride_offer', thread_id='ride_offer',
            custom_data={'interruption-level': 'time-sensitive'})),
    )


class InvalidTokenError(Exception):
    """The device token is permanently invalid (unregistered, or from another sender)."""


class QuotaExceededError(Exception):
    """FCM is throttling this project."""


def _firebase_credentials():
    """Service-account credentials, from the environment or a file.

    FIREBASE_CREDENTIALS_JSON holds the service-account JSON itself, which is what a platform
    with environment variables and no persistent filesystem can actually supply. The file path
    (FIREBASE_CREDENTIALS_PATH) still works for local development. Neither value is ever logged.
    """
    raw = (getattr(settings, 'FIREBASE_CREDENTIALS_JSON', '') or '').strip()
    if raw:
        try:
            return credentials.Certificate(json.loads(raw)), 'FIREBASE_CREDENTIALS_JSON'
        except Exception as exc:  # noqa: BLE001
            # Never log the value: it is a private key.
            logger.error(
                'FIREBASE_CREDENTIALS_JSON is set but unusable (%s): %s',
                type(exc).__name__, exc,
            )
            return None, None

    cred_path = getattr(settings, 'FIREBASE_CREDENTIALS_PATH', '') or 'firebase-credentials.json'
    if not os.path.isabs(cred_path):
        cred_path = os.path.join(settings.BASE_DIR, cred_path)
    if os.path.exists(cred_path):
        return credentials.Certificate(cred_path), cred_path
    return None, None


def ensure_initialised():
    """Initialise the firebase_admin app if credentials exist. Never raises."""
    try:
        if not firebase_admin._apps:
            cred, source = _firebase_credentials()
            if cred is not None:
                firebase_admin.initialize_app(cred)
                logger.info('Firebase Admin initialized from %s.', source)
            else:
                logger.warning(
                    'No Firebase credentials. Push notifications are DISABLED. '
                    'Set FIREBASE_CREDENTIALS_JSON (the service-account JSON) or '
                    'place the file at FIREBASE_CREDENTIALS_PATH.'
                )
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to initialize Firebase Admin: {str(e)}")


def is_initialised():
    return bool(firebase_admin._apps)


def send(token, title, body, data):
    """Send one push. Returns the FCM message id.

    Raises InvalidTokenError (clear the token), QuotaExceededError (retry later) or the
    provider's own exception for anything else (the caller treats that as transient).
    """
    payload = {str(k): str(v) for k, v in (data or {}).items()}
    if payload.get('type') in SILENT_TYPES:
        message = messaging.Message(data=payload, android=messaging.AndroidConfig(priority='high', ttl=120),
                                    apns=SILENT_APNS, token=token)
    elif payload.get('type') in RINGING_TYPES and getattr(settings, 'RINGING_OFFER_PUSH', False):
        message = ringing_message(token, title, body, payload)
        if message is None:
            return None  # the offer has already expired: never ring for a ride that is gone
    else:
        message = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            data=payload,
            android=android_config(payload.get('type')),
            token=token,
        )
    try:
        return messaging.send(message)
    except (messaging.UnregisteredError, messaging.SenderIdMismatchError) as exc:
        raise InvalidTokenError(type(exc).__name__) from exc
    except messaging.QuotaExceededError as exc:
        raise QuotaExceededError(type(exc).__name__) from exc
