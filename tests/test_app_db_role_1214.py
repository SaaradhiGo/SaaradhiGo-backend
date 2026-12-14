"""AUDIT §18 #3: the web and Celery connect as a non-owner role; only the migrate step is the owner.

Covers the credential choice and its production guard (base/db_role.py and a real boot), the grant
command's SQL, the deploy wiring (production migrate step, QA deploy.sh/compose, user data) and, on
real PostgreSQL (`-m postgres`), that the app role can write rows but cannot run DDL.
"""
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError

from base import db_role
from servers.platform_ops.management.commands.grant_app_db_role import grant_statements
from tests.test_production_boot_guards import _boot

ROOT = Path(__file__).resolve().parents[1]
OWNER_ENV = {'DB_USER': 'saaradhigo', 'DB_PASSWORD': 'owner-pw'}
APP_ENV = {**OWNER_ENV, 'DB_APP_USER': 'saaradhigo_app', 'DB_APP_PASSWORD': 'app-pw'}


# --- which role a process connects as ------------------------------------------------------------

@pytest.mark.parametrize('kind', ['web', 'worker', 'manage'])
def test_every_process_uses_the_app_role_when_it_is_configured(kind):
    assert db_role.resolve(APP_ENV, kind, production=True) == ('saaradhigo_app', 'app-pw', 'app', None)


def test_only_manage_py_asked_for_the_owner_gets_it():
    env = {**APP_ENV, 'DB_CONNECT_AS': 'owner'}
    user, password, role, warning = db_role.resolve(env, 'manage', production=True)
    assert (user, password, role, warning) == ('saaradhigo', 'owner-pw', 'owner', None)
    for kind in ('web', 'worker'):
        with pytest.raises(ImproperlyConfigured, match='manage.py'):
            db_role.resolve(env, kind, production=True)


def test_without_the_app_role_it_falls_back_to_the_owner_with_a_warning():
    user, _, role, warning = db_role.resolve(OWNER_ENV, 'web', production=True)
    assert (user, role) == ('saaradhigo', 'owner') and 'owner' in warning


def test_production_never_falls_back_once_the_app_role_is_provisioned():
    env = {**OWNER_ENV, 'DB_APP_USER': 'saaradhigo_app'}
    with pytest.raises(ImproperlyConfigured, match='DB_APP_PASSWORD'):
        db_role.resolve(env, 'web', production=True)
    assert db_role.resolve(env, 'web', production=False)[2] == 'owner'  # QA/dev: warn, keep running


@pytest.mark.parametrize('env, message', [
    ({**APP_ENV, 'DB_APP_USER': 'saaradhigo'}, 'must not be the owner'),
    ({**APP_ENV, 'DB_CONNECT_AS': 'root'}, 'DB_CONNECT_AS'),
    ({**OWNER_ENV, 'DB_CONNECT_AS': 'app'}, 'DB_CONNECT_AS=app'),
])
def test_unsafe_mixes_are_refused(env, message):
    with pytest.raises(ImproperlyConfigured, match=message):
        db_role.resolve(env, 'web', production=False)


@pytest.mark.parametrize('argv, kind', [
    (['uvicorn', 'base.asgi:application'], 'web'),
    (['/usr/local/bin/celery', '-A', 'base', 'worker', '-B'], 'worker'),
    (['manage.py', 'migrate'], 'manage'),
])
def test_process_kind(argv, kind):
    assert db_role.process_kind(argv) == kind


# --- a real production boot ------------------------------------------------------------------------

_SHOW_USER = ('import sys; sys.argv = ["uvicorn", "base.asgi:application"]; import django; django.setup(); '
              'from django.conf import settings; print("USER=" + settings.DATABASES["default"]["USER"])')


def test_production_web_boots_as_the_app_role():
    rc, out = _boot(_SHOW_USER, DB_APP_USER='saaradhigo_app', DB_APP_PASSWORD='rehearsal-only-app')
    assert rc == 0, out[-2000:]
    assert 'USER=saaradhigo_app' in out and 'as the owner' not in out


def test_production_web_refuses_the_owner_once_the_app_role_exists():
    rc, out = _boot(_SHOW_USER, DB_APP_USER='saaradhigo_app')
    assert rc != 0 and 'refuses to run as the database owner' in out
    rc, out = _boot(_SHOW_USER, DB_APP_USER='saaradhigo_app', DB_APP_PASSWORD='x', DB_CONNECT_AS='owner')
    assert rc != 0 and 'manage.py' in out


# --- the grant command ---------------------------------------------------------------------------

def test_grants_are_dml_only_additive_and_follow_future_tables():
    sql = grant_statements('"app"', '"owner"', '"db"')
    joined = ' '.join(sql).upper()
    for forbidden in ('REVOKE', 'DROP', 'OWNER TO', 'TRUNCATE', 'CREATE ON', 'ALL PRIVILEGES', 'ALTER TABLE'):
        assert forbidden not in joined
    assert 'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "app"' in sql
    assert 'GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO "app"' in sql
    defaults = [s for s in sql if s.startswith('ALTER DEFAULT PRIVILEGES FOR ROLE "owner" IN SCHEMA public')]
    assert len(defaults) == 2


def test_the_command_does_nothing_until_the_app_role_is_configured(monkeypatch, capsys):
    monkeypatch.delenv('DB_APP_USER', raising=False)
    monkeypatch.delenv('DB_APP_PASSWORD', raising=False)
    call_command('grant_app_db_role')
    assert 'nothing to do' in capsys.readouterr().out


@pytest.mark.parametrize('user', ['Bad-Name', 'x"; DROP ROLE y; --'])
def test_the_command_refuses_odd_role_names(monkeypatch, user):
    monkeypatch.setenv('DB_APP_USER', user)
    monkeypatch.setenv('DB_APP_PASSWORD', 'pw')
    with pytest.raises(CommandError, match='identifier'):
        call_command('grant_app_db_role')


# --- deploy wiring ---------------------------------------------------------------------------------

def _migrate_step():
    wf = yaml.safe_load((ROOT / '.github/workflows/deploy.yml').read_text(encoding='utf-8'))
    step = next(s for s in wf['jobs']['deploy']['steps'] if s.get('name', '').startswith('Migrate'))
    return step['run']


def _render_migrate_script():
    """Expand the runner-side heredoc exactly as CI does: the script the worker instance runs."""
    run = _migrate_step()
    heredoc = run[run.index('cat > /tmp/migrate.sh <<EOF'):run.index('\nEOF\n') + 5]
    bash = shutil.which('bash')
    if not bash:
        pytest.skip('bash not available')
    env = {**os.environ, 'AWS_REGION': 'ap-south-1', 'SSM': '/saaradhigo/production', 'REGISTRY': 'reg',
           'IMAGE': 'reg/saaradhigo/backend@sha256:abc', 'DB_SECRET': 'rds!db-mock'}
    script = heredoc.replace('cat > /tmp/migrate.sh <<EOF', 'cat <<EOF')
    return subprocess.run([bash, '-c', script], env=env, capture_output=True, text=True, check=True).stdout


def test_production_migrate_runs_ddl_as_the_owner_and_checks_as_the_app():
    lines = _render_migrate_script().splitlines()
    docker = [line for line in lines if line.startswith('docker run')]
    assert [d.split()[-1] for d in docker] == ['--noinput', 'grant_app_db_role', 'check_deployment_markets',
                                              'sync_role_permissions']
    assert all('--env-file $O ' in d for d in docker[:2]) and all('--env-file $E ' in d for d in docker[2:])
    assert "trap 'rm -f $O $O.pw' EXIT" in lines
    assert 'echo DB_CONNECT_AS=owner >> $O' in lines
    # The runtime file gets the owner's password only while the app role is absent.
    assert "grep -q '^DB_APP_PASSWORD=' $E.new || cat $O.pw >> $E.new" in lines
    assert 'secret-id "rds!db-mock"' in ' '.join(lines)


def test_production_boot_adds_the_owner_password_only_as_a_fallback():
    text = (ROOT / 'infra/production/user_data.sh.tftpl').read_text(encoding='utf-8')
    block = text[text.index("if ! grep -q '^DB_APP_PASSWORD='"):]
    assert block.index('secretsmanager get-secret-value') < block.index('\nfi\n')
    assert text.count('secretsmanager get-secret-value') == 1


def test_qa_migrates_as_the_owner_and_runs_the_stack_as_the_app():
    deploy = (ROOT / 'infra/qa/files/deploy.sh').read_text(encoding='utf-8')
    assert 'compose run --rm --no-deps migrate python manage.py migrate --noinput' in deploy
    assert 'compose run --rm --no-deps migrate python manage.py grant_app_db_role' in deploy
    assert deploy.index('grant_app_db_role') < deploy.index('backend python manage.py check_deployment_markets')
    assert re.search(r"if grep -q '\^DB_APP_PASSWORD=' /etc/saaradhigo/backend.env; then\n"
                     r"  grep -v '\^DB_PASSWORD='", deploy)
    services = yaml.safe_load((ROOT / 'infra/qa/files/compose.yml').read_text(encoding='utf-8'))['services']
    assert services['migrate']['env_file'] == '/etc/saaradhigo/owner.env' and services['migrate']['profiles']
    assert services['backend']['env_file'] == services['worker']['env_file'] == '/etc/saaradhigo/backend.env'


# --- on real PostgreSQL ----------------------------------------------------------------------------

@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_the_app_role_writes_rows_but_cannot_change_the_schema(monkeypatch):
    import psycopg2
    from django.db import connection

    name = f'sg_app_{uuid.uuid4().hex[:8]}'
    password = uuid.uuid4().hex
    monkeypatch.setenv('DB_APP_USER', name)
    monkeypatch.setenv('DB_APP_PASSWORD', password)
    call_command('grant_app_db_role')
    call_command('grant_app_db_role')  # idempotent
    with connection.cursor() as cur:  # a table a later migration adds, created by the owner
        cur.execute('CREATE TABLE app_role_probe (id bigint GENERATED BY DEFAULT AS IDENTITY, v text)')

    s = connection.settings_dict
    app = psycopg2.connect(dbname=s['NAME'], user=name, password=password, host=s['HOST'], port=s['PORT'])
    app.autocommit = True
    try:
        cur = app.cursor()
        cur.execute("INSERT INTO app_role_probe (v) VALUES ('x') RETURNING id")
        cur.execute("UPDATE app_role_probe SET v = 'y'")
        cur.execute('DELETE FROM app_role_probe')
        cur.execute('SELECT count(*) FROM django_migrations')
        cur.execute('SELECT pg_advisory_xact_lock(1)')
        for ddl in ('CREATE TABLE app_role_evil (id int)',
                    'ALTER TABLE admin_audit_adminauditlog DISABLE TRIGGER ALL',
                    'TRUNCATE app_role_probe',
                    'DROP TABLE app_role_probe'):
            with pytest.raises(psycopg2.Error):
                cur.execute(ddl)
    finally:
        app.close()
        with connection.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS app_role_probe')
            cur.execute(f'DROP OWNED BY "{name}"')
            cur.execute(f'DROP ROLE "{name}"')
