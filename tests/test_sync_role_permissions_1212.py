"""sync_role_permissions: the deploy step only ADDS permissions to built-in roles (owner, 12 Dec)."""

from io import StringIO

import pytest
from django.core.management import call_command

from servers.admin_access.management.commands.sync_role_permissions import ACTOR_LABEL
from servers.admin_access.models import AdminRole
from servers.admin_access.roles import ROLE_TEMPLATES
from servers.admin_audit.models import AdminAuditLog

pytestmark = pytest.mark.django_db

TEMPLATE = {t['code']: t for t in ROLE_TEMPLATES}


def _run(*args):
    out = StringIO()
    call_command('sync_role_permissions', *args, stdout=out)
    return out.getvalue()


def _seed_all():
    for t in ROLE_TEMPLATES:
        AdminRole.objects.create(code=t['code'], name=t['name'], description=t['description'],
                                 permissions=sorted(t['permissions']), is_template=True,
                                 is_global_only=t.get('is_global_only', False))


def test_adds_missing_and_keeps_extra_permissions():
    _seed_all()
    analyst = AdminRole.objects.get(code='analyst')
    dropped = sorted(TEMPLATE['analyst']['permissions'])[0]
    analyst.permissions = [p for p in analyst.permissions if p != dropped] + ['fleet.manage']
    analyst.save()
    before = AdminAuditLog.objects.count()

    out = _run()

    analyst.refresh_from_db()
    assert dropped in analyst.permissions
    assert 'fleet.manage' in analyst.permissions          # an extra grant is never removed
    assert f'analyst: added {dropped}' in out
    rows = AdminAuditLog.objects.order_by('id')[before:]
    assert [r.actor_label for r in rows] == [ACTOR_LABEL]
    assert rows[0].actor_id is None


def test_custom_role_and_flags_untouched():
    _seed_all()
    AdminRole.objects.filter(code='marketing').update(is_template=False, permissions=['x.y'])
    AdminRole.objects.filter(code='finance').update(is_active=False, is_global_only=True)

    _run()

    assert AdminRole.objects.get(code='marketing').permissions == ['x.y']
    finance = AdminRole.objects.get(code='finance')
    assert (finance.is_active, finance.is_global_only) == (False, True)


def test_creates_missing_built_in_role():
    _seed_all()
    AdminRole.objects.filter(code='support_lead').delete()

    out = _run()

    role = AdminRole.objects.get(code='support_lead')
    assert role.is_template and set(role.permissions) == set(TEMPLATE['support_lead']['permissions'])
    assert 'support_lead: added role' in out


def test_second_run_is_silent_and_writes_no_audit_rows():
    _seed_all()
    AdminRole.objects.filter(code='analyst').update(permissions=[])
    _run()
    before = AdminAuditLog.objects.count()

    assert 'nothing to add' in _run()
    assert AdminAuditLog.objects.count() == before


def test_dry_run_writes_nothing():
    _seed_all()
    AdminRole.objects.filter(code='analyst').update(permissions=[])

    out = _run('--dry-run')

    assert 'analyst: would add' in out
    assert AdminRole.objects.get(code='analyst').permissions == []


def test_runs_in_production_without_an_actor(settings):
    settings.IS_PRODUCTION = True
    _seed_all()
    AdminRole.objects.filter(code='analyst').update(permissions=[])

    _run()

    assert AdminRole.objects.get(code='analyst').permissions


def test_assignments_are_never_touched(django_user_model):
    from servers.admin_access.models import ACTIVE, COUNTRY, GLOBAL, AdminAssignment, GeoNode

    _seed_all()
    root = GeoNode.objects.create(kind=GLOBAL, code='GLOBAL', name='Global', status=ACTIVE)
    node = GeoNode.objects.create(kind=COUNTRY, code='IN', name='India', parent=root, status=ACTIVE)
    user = django_user_model.objects.create_user(phone_number='+919600000077', username='x77',
                                                 email='x77@saaradhigo.test', role='admin', is_staff=True)
    a = AdminAssignment.objects.create(admin=user, role=AdminRole.objects.get(code='analyst'), scope=node)
    AdminRole.objects.filter(code='analyst').update(permissions=[])
    snapshot = AdminAssignment.objects.filter(pk=a.pk).values().get()

    _run()

    assert AdminAssignment.objects.filter(pk=a.pk).values().get() == snapshot
    assert AdminAssignment.objects.count() == 1


def test_permission_removed_on_purpose_stays_removed():
    _seed_all()
    _run()                                                   # first sync records what it offered
    analyst = AdminRole.objects.get(code='analyst')
    dropped = analyst.permissions[0]
    analyst.permissions = analyst.permissions[1:]
    analyst.save()

    assert 'nothing to add' in _run()
    assert dropped not in AdminRole.objects.get(code='analyst').permissions


def test_permission_new_in_code_is_added(monkeypatch):
    _seed_all()
    _run()
    assert 'fleet.manage' not in TEMPLATE['analyst']['permissions']
    monkeypatch.setitem(TEMPLATE['analyst'], 'permissions',
                        list(TEMPLATE['analyst']['permissions']) + ['fleet.manage'])

    assert 'analyst: added fleet.manage' in _run()
    assert 'fleet.manage' in AdminRole.objects.get(code='analyst').permissions
