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
    """[(template, role or None, permissions to add)] for every built-in role that needs a write.

    Only permissions new in code since the last sync are added; the first sync offers the whole template."""
    out = []
    for template in ROLE_TEMPLATES:
        role = AdminRole.objects.select_for_update().filter(code=template['code']).first()
        if role is not None and not role.is_template:
            continue   # a custom role that shares the code: never ours to change
        wanted = set(template['permissions'])
        offered = set(role.synced_permissions or []) if role else set()
        have = set(role.permissions or []) if role else set()
        missing = sorted(wanted - offered - have)
        if role is None or missing or offered != wanted:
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
            if not any(role is None or missing for _, role, missing in todo):
                self.stdout.write('role sync: nothing to add')
            verb = 'would add' if options['dry_run'] else 'added'
            for template, role, missing in todo:
                if role is None:
                    self.stdout.write(f'role sync: {template["code"]}: {verb} role '
                                      f'({len(template["permissions"])} permissions)')
                elif missing:
                    self.stdout.write(f'role sync: {role.code}: {verb} {", ".join(missing)}')
            if options['dry_run'] or not todo:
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
                            synced_permissions=sorted(template['permissions']),
                        )
                    else:
                        role.permissions = sorted(set(role.permissions or []) | set(missing))
                        role.synced_permissions = sorted(template['permissions'])
                        role.save(update_fields=['permissions', 'synced_permissions', 'updated_at'])
        changed = sum(1 for _, role, missing in todo if role is None or missing)
        if changed:
            self.stdout.write(f'role sync: {changed} role(s) changed')
