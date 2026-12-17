"""QA only: put the warm email copy of the three console-managed emails (commission notice, missing
payout details, daily report) live through the NORMAL path: draft and submit as one QA login, approve
as another, so the old version is superseded. Prints key, country and outcome; never an address."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from servers.admin_access.models import COUNTRY, AdminRole, GeoNode
from servers.admin_audit.actor_option import add_actor_argument, attributed, require_actor
from servers.approvals import service as approvals
from servers.approvals.models import REQUESTED, ApprovalRequest
from servers.notifications import seed_data, template_workflow
from servers.notifications.models import ACTIVE, ARCHIVED, DRAFT, PENDING_APPROVAL, NotificationTemplate
from base.seeding import create_assignment_if_missing

COMMAND = 'qa_apply_email_copy'
REASON = 'QA testing'
KEYS = (seed_data.COMMISSION, seed_data.PAYOUT, seed_data.REPORT_DAILY)
#: The maker holds notify.template (marketing); the checker also needs approval.check (finance).
MAKER, CHECKER = 'qa.marketing@saaradhigo.test', 'qa.finance@saaradhigo.test'
MAKER_ROLES, CHECKER_ROLES = ('marketing',), ('marketing', 'finance')
FIELDS = ('subject', 'body', 'variables')


def _same(template, copy):
    return all(getattr(template, f) == copy.get(f, '') for f in FIELDS)


class Command(BaseCommand):
    help = 'QA: apply the new console-email copy through draft, submit and a second login approving.'

    def add_arguments(self, parser):
        add_actor_argument(parser)

    def handle(self, *args, **options):
        # Fail-closed: only an explicit QA environment (dev, staging and production are refused).
        environment = (getattr(settings, 'ENVIRONMENT', '') or '').strip().lower()
        if settings.IS_PRODUCTION or environment != 'qa':
            raise CommandError('QA only.')
        actor = require_actor(options, COMMAND, unattended=True)
        from django.contrib.auth import get_user_model

        users = get_user_model().objects
        maker, checker = users.filter(email=MAKER).first(), users.filter(email=CHECKER).first()
        if maker is None or checker is None:
            raise CommandError('The QA marketing and finance logins are missing: run seed_admin_access --test-admins.')
        with attributed(actor, COMMAND, reason=REASON):
            nodes = {n.code: n for n in GeoNode.objects.filter(kind=COUNTRY, code__in=seed_data.COUNTRIES)}
            for who, roles in ((maker, MAKER_ROLES), (checker, CHECKER_ROLES)):
                for node in nodes.values():  # templates and their approvals sit at the country
                    for code in roles:
                        create_assignment_if_missing(who, AdminRole.objects.get(code=code), node, reason=REASON)
            for key, channel, country, copy, _active in seed_data.seed_rows():
                if key in KEYS and channel == 'email':
                    try:
                        line = self._apply(maker, checker, key, country, copy)
                    except Exception as exc:  # noqa: BLE001 - the next row still runs; the class name only
                        line = f'skipped: {type(exc).__name__}'
                    self.stdout.write(f'{key} {country}: {line}')

    def _apply(self, maker, checker, key, country, copy):
        latest = (NotificationTemplate.objects.filter(key=key, channel='email', country=country, locale='en')
                  .exclude(status=ARCHIVED).order_by('-version').first())
        if latest is not None and latest.status == ACTIVE and _same(latest, copy):
            return f'already current (version {latest.version})'
        if latest is not None and latest.status in (DRAFT, PENDING_APPROVAL) and _same(latest, copy):
            template = latest
        else:
            template = template_workflow.create_draft(maker, {
                'key': key, 'channel': 'email', 'country': country, 'locale': 'en', 'reason': REASON,
                'subject': copy['subject'], 'body': copy['body'], 'variables': copy['variables'],
                'sample_values': copy['sample'], 'personal_variables': []})
        if template.status == DRAFT:
            template_workflow.propose_activation(maker, template, reason=REASON)
        request = (ApprovalRequest.objects.filter(
            action_key='notification.template_change', status=REQUESTED,
            target_id=str(template.pk)).order_by('-pk').first())
        if request is None:
            return f'version {template.version} not waiting for approval'
        approvals.approve(request, checker, reason=REASON)
        template.refresh_from_db()
        return f'version {template.version} {template.status}'
