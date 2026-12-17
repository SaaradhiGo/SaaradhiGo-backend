"""qa_apply_email_copy: the warm console-email copy goes live on QA through draft, submit and a
DIFFERENT login approving; never on production; missing QA grants are made with reason 'QA testing'."""
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from servers.admin_access.models import AdminAssignment
from servers.notifications import seed_data
from servers.notifications.models import ACTIVE, ARCHIVED, NotificationTemplate
from tests.conftest import SEED_ACTOR_EMAIL, seed_admin_access

pytestmark = pytest.mark.django_db
KEYS = ('commission.increase_notice', 'payout.missing_details', 'reports.daily_summary')


@pytest.fixture
def qa(settings):
    settings.IS_PRODUCTION = False
    settings.ENVIRONMENT = 'qa'
    seed_admin_access('--test-admins')
    call_command('seed_approval_policies', actor_email=SEED_ACTOR_EMAIL, stdout=StringIO())
    call_command('seed_notification_templates', actor_email=SEED_ACTOR_EMAIL, stdout=StringIO())
    # QA still holds the old formal copy.
    NotificationTemplate.objects.filter(key__in=KEYS, channel='email').update(body='Hello,\n\nold copy.\n')


def _run():
    out = StringIO()
    call_command('qa_apply_email_copy', actor_email=SEED_ACTOR_EMAIL, stdout=out)
    return out.getvalue()


def _email_rows(**filters):
    return NotificationTemplate.objects.filter(key__in=KEYS, channel='email', **filters)


def test_it_refuses_outside_qa(qa, settings):
    settings.IS_PRODUCTION = True
    with pytest.raises(CommandError, match='QA only'):
        _run()
    assert not _email_rows(version=2).exists()


@pytest.mark.parametrize('environment', ['', 'dev', 'staging', 'local'])
def test_it_refuses_any_environment_that_is_not_qa(qa, settings, environment):
    settings.ENVIRONMENT = environment
    with pytest.raises(CommandError, match='QA only'):
        _run()
    assert not _email_rows(version=2).exists()


def test_new_copy_is_approved_by_another_login_and_supersedes_the_old(qa):
    out = _run()
    assert out.count('active') == 6 and 'skipped' not in out
    for country in ('IN', 'US'):
        for key in KEYS:
            old = _email_rows(country=country, key=key, version=1).get()
            new = _email_rows(country=country, key=key, version=2).get()
            assert old.status == ARCHIVED and new.status == ACTIVE
            assert new.body.startswith('Hi there,') and 'Hello,' not in new.body
    new = _email_rows(version=2).first()
    assert new.created_by_email == 'qa.marketing@saaradhigo.test'
    from servers.approvals.models import ApprovalRequest
    for row in ApprovalRequest.objects.filter(action_key='notification.template_change'):
        assert row.maker_id != row.checker_id and row.checker_id
    grants = AdminAssignment.objects.filter(admin__email__in=['qa.marketing@saaradhigo.test',
                                                             'qa.finance@saaradhigo.test'],
                                           scope__code__in=['IN', 'US'])
    assert grants.count() == 6 and set(grants.values_list('reason', flat=True)) == {'QA testing'}


def test_a_second_run_changes_nothing(qa):
    _run()
    again = _run()
    assert again.count('already current') == 6
    assert not _email_rows(version=3).exists()


def test_the_new_copy_is_warm_and_keeps_its_variables():
    for key, channel, country, copy, _ in seed_data.seed_rows():
        if channel == 'email' and key in KEYS:
            assert copy['body'].startswith('Hi there,') and 'Hello' not in copy['body'], (key, country)
    assert 'UPI' not in dict(
        ((k, c), v) for k, ch, c, v, _ in seed_data.seed_rows() if ch == 'email' and k == 'payout.missing_details'
    )['payout.missing_details', 'US']['body']
