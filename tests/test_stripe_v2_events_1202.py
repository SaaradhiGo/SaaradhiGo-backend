"""Accounts v2 move, step 1 (2 Dec): the thin-event endpoint. A signed v2 account event re-reads
that driver's onboarding status from Stripe; a forged, repeated or unrelated event changes nothing.
No network: the status refresh is replaced."""
import hashlib
import hmac
import json
import time

import pytest
from django.test import Client

from servers.driver import stripe_connect
from servers.driver.models import Driver
from servers.payments.models import WebhookEvent

URL = '/api/v1/webhooks/stripe-v2/'
SECRET = 'whsec_v2_test'


def _event(acct='acct_v2driver', kind='v2.core.account[configuration.recipient].capability_status_updated', eid='evt_1'):
    return {'id': eid, 'object': 'v2.core.event', 'type': kind, 'created': '2026-12-02T10:00:00.000Z', 'livemode': False,
            'related_object': {'id': acct, 'type': 'v2.core.account', 'url': f'/v2/core/accounts/{acct}'}}


def _post(payload, secret=SECRET):
    body = json.dumps(payload).encode()
    t = int(time.time())
    sig = hmac.new(secret.encode(), f'{t}.'.encode() + body, hashlib.sha256).hexdigest()
    return Client().post(URL, body, content_type='application/json', HTTP_STRIPE_SIGNATURE=f't={t},v1={sig}')


@pytest.fixture
def driver(auth_client_driver, settings, monkeypatch):
    settings.STRIPE_V2_WEBHOOK_SECRET = SECRET
    d = Driver.objects.get(user_id=auth_client_driver[1])
    d.stripe_account_id, d.stripe_onboarding_status = 'acct_v2driver', 'in_progress'
    d.save()
    calls = []

    def refresh(drv, fake_done=False):
        calls.append(drv.pk)
        return 'ready'
    monkeypatch.setattr(stripe_connect, 'refresh_status', refresh)
    return d, calls


def test_a_signed_account_event_rereads_that_driver(driver):
    d, calls = driver
    r = _post(_event())
    assert r.status_code == 200 and r.json()['onboarding'] == 'ready'
    assert calls == [d.pk]
    assert WebhookEvent.objects.get(gateway='stripe_v2').result == 'ok'


def test_the_same_event_twice_is_handled_once(driver):
    _, calls = driver
    _post(_event())
    assert _post(_event()).json()['status'] == 'already_processed'
    assert len(calls) == 1


def test_forged_unknown_and_other_events_change_nothing(driver):
    _, calls = driver
    assert _post(_event(), secret='whsec_wrong').status_code == 400
    assert _post(_event(acct='acct_someone_else', eid='evt_2')).json()['status'] == 'ignored'
    assert _post(_event(kind='v2.money_management.payout.created', eid='evt_3')).json()['status'] == 'ignored'
    assert calls == []


def test_no_secret_refuses_every_delivery(driver, settings):
    settings.STRIPE_V2_WEBHOOK_SECRET = ''
    assert _post(_event()).status_code == 400
