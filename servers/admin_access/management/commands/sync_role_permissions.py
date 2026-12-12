"""Deploy step: add missing permissions to the built-in roles.

Owner ruling (12 Dec): runs after migrations on QA and production; it may only ADD
permissions to built-in roles; never removes, never touches custom roles or anyone's grants.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from servers.admin_access.models import AdminRole
from servers.admin_access.roles import ROLE_TEMPLATES, validate_templates
from servers.admin_audit.context import audit_context

#: Unattended by design (no person at a deploy); the label names the step, not a person.
ACTOR_LABEL = 'system:deploy sync_role_permissions'
REASON = 'Deploy: add permissions new in code to the built-in roles (owner ruling 12 Dec).'


def plan():
    """[(code, role or None, permissions to add)] for every template that needs a write."""
    out = []
    for template in ROLE_TEMPLATES:
        role = AdminRole.objects.filter(code=template['code']).first()
        if role is not None and not role.is_template:
            continue   # a custom role that shares the code: never ours to change
        have = set(role.permissions or []) if role else set()
        missing = sorted(set(template['permissions']) - have)
        if role is None or missing:
            out.append((template, role, missing))
    return out


class Command(BaseCommand):
    help = 'Add permissions new in code to the built-in roles. Never removes anything.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Print the plan; write nothing.')

    def handle(self, *args, **options):
        problems = validate_templates()
        if problems:
            raise CommandError('Role templates reference unknown permissions: ' + '; '.join(problems))

        with transaction.atomic():
            todo = plan()
            if not todo:
                self.stdout.write('role sync: nothing to add')
                return
            for template, role, missing in todo:
                verb = 'would add' if options['dry_run'] else 'added'
                if role is None:
                    self.stdout.write(f'role sync: {template["code"]}: {verb} role '
                                      f'({len(template["permissions"])} permissions)')
                else:
                    self.stdout.write(f'role sync: {role.code}: {verb} {", ".join(missing)}')
            if options['dry_run']:
                return
            with audit_context(actor_label=ACTOR_LABEL, reason=REASON):
                for template, role, missing in todo:
                    if role is None:
                        AdminRole.objects.create(
                            code=template['code'], name=template['name'],
                            description=template['description'],
                            permissions=sorted(template['permissions']),
                            is_global_only=template.get('is_global_only', False),
                            is_template=True, is_active=True,
                        )
                    else:
                        role.permissions = sorted(set(role.permissions or []) | set(missing))
                        role.save(update_fields=['permissions', 'updated_at'])
        self.stdout.write(f'role sync: {len(todo)} role(s) changed')
