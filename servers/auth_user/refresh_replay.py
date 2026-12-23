"""A refresh whose answer never reached the phone (round 9, 23 Dec 2026).

Refresh tokens are single-use: /auth/refresh/ blacklists the token it is given
and returns a new pair. If the app is killed, or the request times out, after
the server rotated but before the app saved the new pair, the app still holds
the old token. Its next refresh was refused (400) and the rider or driver was
signed out after a plain restart. Access tokens live 15 minutes, so most
restarts refresh, and round 8 saw this on a real phone.

The rule: a rotated refresh token is accepted again ONLY while the token that
replaced it has never been used. An unused replacement proves the client never
received it. Accepting the old token blacklists that replacement first, so
there is never more than one live token in the chain.

Anything that ended the session still ends it. Logout, sign out everywhere, a
password change and deactivation all blacklist every outstanding token, the
replacement included, and a blacklisted replacement means no second chance. A
replacement that was redeemed (rotated again) is blacklisted too. So a copied
old token is only useful until the real app next refreshes, and using it signs
the real app out, which is noticed.

The record of which token replaced which lives in the cache for the refresh
token's lifetime. If the cache loses it, the old behaviour returns (refused).
"""

import logging

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction

logger = logging.getLogger(__name__)

_KEY = 'refresh_successor:{}'


def _lifetime_seconds() -> int:
    return int(settings.SIMPLE_JWT['REFRESH_TOKEN_LIFETIME'].total_seconds())


def remember_successor(old_jti: str, new_jti: str) -> None:
    """Record that `new_jti` replaced `old_jti`. Never raises."""
    try:
        cache.set(_KEY.format(old_jti), new_jti, timeout=_lifetime_seconds())
    except Exception:  # noqa: BLE001 - a cache fault must not fail a refresh
        logger.warning('refresh_successor_not_recorded')


def redeem_unanswered(token: str):
    """The user id when `token` is a rotated refresh token whose replacement
    was never used, after blacklisting that replacement; otherwise None.

    The signature, expiry, issuer and token type are all checked: only the
    blacklist check is set aside, and only under the rule above.
    """
    try:
        from rest_framework_simplejwt.state import token_backend
        from rest_framework_simplejwt.token_blacklist.models import (
            BlacklistedToken, OutstandingToken,
        )
    except Exception:  # noqa: BLE001 - blacklist app missing: nothing to relax
        return None
    try:
        payload = token_backend.decode(token, verify=True)
    except Exception:  # noqa: BLE001 - bad signature, expired, malformed
        return None
    if payload.get('token_type') != 'refresh' or not payload.get('jti'):
        return None
    try:
        successor_jti = cache.get(_KEY.format(payload['jti']))
    except Exception:  # noqa: BLE001
        return None
    if not successor_jti:
        return None
    successor = OutstandingToken.objects.filter(jti=successor_jti).first()
    if successor is None:
        return None
    try:
        with transaction.atomic():
            _, created = BlacklistedToken.objects.get_or_create(token=successor)
    except IntegrityError:
        created = False
    if not created:
        # Already used, signed out or revoked; or a second replay won the race.
        return None
    user_id = payload.get(settings.SIMPLE_JWT.get('USER_ID_CLAIM', 'user_id'))
    logger.info('refresh_replayed user_id=%s', user_id)
    return user_id


def revoke_unanswered(token: str, user_id) -> bool:
    """Logout with a rotated token: blacklist the replacement chain it led to.

    A phone that never saved its new pair logs out with the old token, which is
    already blacklisted; without this its unused replacement stayed live and a
    copy of the old token could be replayed after logout (review, round 9).
    True when the token is `user_id`'s own validly signed refresh token whose
    chain is now fully blacklisted.
    """
    try:
        from rest_framework_simplejwt.state import token_backend
        from rest_framework_simplejwt.token_blacklist.models import (
            BlacklistedToken, OutstandingToken,
        )
        payload = token_backend.decode(token, verify=True)
    except Exception:  # noqa: BLE001
        return False
    claim = settings.SIMPLE_JWT.get('USER_ID_CLAIM', 'user_id')
    if payload.get('token_type') != 'refresh' or str(payload.get(claim)) != str(user_id):
        return False
    jti = payload.get('jti')
    for _ in range(20):  # a chain is a handful of links; never loop forever
        try:
            jti = cache.get(_KEY.format(jti))
        except Exception:  # noqa: BLE001
            return False
        if not jti:
            return True
        successor = OutstandingToken.objects.filter(jti=jti).first()
        if successor is not None:
            BlacklistedToken.objects.get_or_create(token=successor)
    return True
