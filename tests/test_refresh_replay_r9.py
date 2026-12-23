"""Round 9: an app killed mid-refresh stays signed in; ended sessions stay ended.

See servers/auth_user/refresh_replay.py for the rule.
"""

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

pytestmark = pytest.mark.django_db
User = get_user_model()
URL = '/api/v1/auth/refresh/'


@pytest.fixture(autouse=True)
def _locmem_cache(settings):
    settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
    cache.clear()


def _user(phone='+919000000901'):
    return User.objects.create_user(phone_number=phone, username=phone, role='rider')


def _refresh(token):
    return APIClient().post(URL, {'refresh_token': str(token)}, format='json')


def _pair(resp):
    assert resp.status_code == 200, resp.content
    return resp.json()['data']


def test_restart_during_refresh_keeps_the_session():
    """The server rotated, the app died before saving: the old token still works once."""
    old = str(RefreshToken.for_user(_user()))
    lost = _pair(_refresh(old))  # the answer the app never saved
    again = _pair(_refresh(old))  # next launch presents the old token
    assert again['refresh_token'] != lost['refresh_token']
    # The answer that was lost is now dead; the new one carries on.
    assert _refresh(lost['refresh_token']).status_code == 400
    assert _pair(_refresh(again['refresh_token']))['token']


def test_killed_twice_in_a_row_still_recovers():
    old = str(RefreshToken.for_user(_user()))
    _pair(_refresh(old))
    _pair(_refresh(old))
    final = _pair(_refresh(old))
    assert _pair(_refresh(final['refresh_token']))['token']


def test_old_token_is_refused_once_its_replacement_was_used():
    old = str(RefreshToken.for_user(_user()))
    new = _pair(_refresh(old))
    _pair(_refresh(new['refresh_token']))  # the app saved it and refreshed again
    assert _refresh(old).status_code == 400


def test_old_token_is_refused_after_logout():
    user = _user()
    old = str(RefreshToken.for_user(user))
    new = _pair(_refresh(old))
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {new['token']}")
    assert c.post('/api/v1/auth/logout/', {'refresh_token': new['refresh_token']},
                  format='json').status_code == 200
    assert _refresh(old).status_code == 400


def test_old_token_is_refused_after_sign_out_everywhere():
    user = _user()
    old = str(RefreshToken.for_user(user))
    new = _pair(_refresh(old))
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {new['token']}")
    assert c.post('/api/v1/auth/logout/all/').status_code == 200
    assert _refresh(old).status_code in (400, 401)


def test_deactivated_account_gets_nothing_from_a_replay():
    user = _user()
    old = str(RefreshToken.for_user(user))
    _pair(_refresh(old))
    User.objects.filter(pk=user.pk).update(is_active=False)
    assert _refresh(old).status_code in (400, 401)


def test_expired_old_token_is_refused():
    token = RefreshToken.for_user(_user())
    _pair(_refresh(str(token)))
    token.set_exp(lifetime=-timedelta(seconds=1))  # re-signed, already expired
    assert _refresh(str(token)).status_code == 400


def test_forged_token_is_refused():
    old = str(RefreshToken.for_user(_user()))
    _pair(_refresh(old))
    head, body, sig = old.split('.')
    assert _refresh(f'{head}.{body}.{sig[::-1]}').status_code == 400


def test_without_the_cache_record_the_old_rule_holds():
    old = str(RefreshToken.for_user(_user()))
    _pair(_refresh(old))
    cache.clear()
    assert _refresh(old).status_code == 400


def test_an_access_token_is_not_a_refresh_token():
    token = RefreshToken.for_user(_user())
    _pair(_refresh(str(token)))
    assert _refresh(str(token.access_token)).status_code == 400


def test_logout_with_the_stale_token_revokes_the_unsaved_replacement():
    """Review, round 9: the phone never saved B and logs out holding A."""
    user = _user()
    old_token = RefreshToken.for_user(user)
    old = str(old_token)
    lost = _pair(_refresh(old))
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f'Bearer {old_token.access_token}')
    assert c.post('/api/v1/auth/logout/', {'refresh_token': old},
                  format='json').status_code == 200
    assert _refresh(old).status_code == 400
    assert _refresh(lost['refresh_token']).status_code == 400


def test_someone_elses_stale_token_does_not_log_them_out():
    victim, caller = _user(), _user('+919000000902')
    old = str(RefreshToken.for_user(victim))
    _pair(_refresh(old))
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(caller).access_token}')
    assert c.post('/api/v1/auth/logout/', {'refresh_token': old},
                  format='json').status_code == 400
    assert _pair(_refresh(old))['token']  # the victim's replay still works


def test_a_used_token_cannot_mint_a_second_chain(monkeypatch):
    """Two refreshes with the same token: the one that loses the blacklist race is refused."""
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
    token = RefreshToken.for_user(_user())
    # Simulate the other request winning between verify() and blacklist().
    real = RefreshToken.blacklist

    def raced(self):
        BlacklistedToken.objects.get_or_create(
            token=OutstandingToken.objects.get(jti=self['jti']))
        return real(self)
    monkeypatch.setattr(RefreshToken, 'blacklist', raced)
    assert _refresh(str(token)).status_code == 400
