"""Migration 0005: a database seeded with the old 4-variable India commission SMS gets a new draft
version in two variables (TRAI DLT limit); the old row stays and a person's edit is left alone."""
import importlib
from io import StringIO

import pytest
from django.apps import apps
from django.core.management import call_command

from conftest import seed_actor
from servers.notifications import seed_data
from servers.notifications.models import NotificationTemplate
from test_pricing_module import geo  # noqa: F401

pytestmark = pytest.mark.django_db
mig = importlib.import_module('servers.notifications.migrations.0005_commission_sms_in_dlt')


def _rows():
    return NotificationTemplate.objects.filter(key=seed_data.COMMISSION, channel='sms', country='IN')


def test_old_india_text_gets_a_two_variable_draft(geo):
    call_command('seed_notification_templates', actor_email=seed_actor().email, stdout=StringIO())
    _rows().update(body=mig.OLD_BODY)                 # as seeded before this change
    mig.forward(apps, None)
    latest = _rows().order_by('-version').first()
    assert _rows().count() == 2 and latest.version == 2 and latest.status == 'draft'
    assert latest.variables == ['new_rate', 'effective_date']
    assert latest.registrations.get(provider='msg91').registered_text == seed_data.dlt_text(latest.body)
    mig.forward(apps, None)                           # run twice: nothing more
    assert _rows().count() == 2


def test_an_edited_text_is_left_alone(geo):
    call_command('seed_notification_templates', actor_email=seed_actor().email, stdout=StringIO())
    _rows().update(body='Edited by a person: {new_rate}')
    mig.forward(apps, None)
    assert _rows().count() == 1
