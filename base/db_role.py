"""Which Postgres role a process connects as (AUDIT §18 #3: a non-owner role for the app).

Web and Celery connect as the app role (DB_APP_USER / DB_APP_PASSWORD): rows only, no DDL, so
it cannot `ALTER TABLE ... DISABLE TRIGGER` on the audit log. Only `manage.py` started with
DB_CONNECT_AS=owner (the deploy's migrate step) connects as the owner (DB_USER / DB_PASSWORD).
"""
import sys

from django.core.exceptions import ImproperlyConfigured

OWNER, APP = 'owner', 'app'


def process_kind(argv=None):
    """'web', 'worker' or 'manage' (anything else: manage.py, a shell, a test run)."""
    args = ' '.join(sys.argv if argv is None else argv)
    if 'celery' in args:
        return 'worker'
    if any(server in args for server in ('uvicorn', 'gunicorn', 'daphne')):
        return 'web'
    return 'manage'


def resolve(env, kind, production):
    """(user, password, role, warning): role is OWNER or APP; warning is None or text to log.

    Falls back to the owner, with a warning, while the app role is not configured, so QA and
    production can switch over one at a time. Raises ImproperlyConfigured for an unsafe mix.
    """
    connect_as = (env.get('DB_CONNECT_AS') or '').strip().lower()
    if connect_as not in ('', APP, OWNER):
        raise ImproperlyConfigured("DB_CONNECT_AS must be 'app', 'owner' or unset.")
    owner_user, owner_password = env.get('DB_USER'), env.get('DB_PASSWORD')
    app_user = (env.get('DB_APP_USER') or '').strip()
    app_password = env.get('DB_APP_PASSWORD') or ''

    if connect_as == OWNER:
        if kind != 'manage':
            raise ImproperlyConfigured(
                'DB_CONNECT_AS=owner is for manage.py (migrations) only; the web and Celery '
                'connect as the app role.')
        return owner_user, owner_password, OWNER, None

    if app_user and app_password:
        if app_user == owner_user:
            raise ImproperlyConfigured('DB_APP_USER must not be the owner role (DB_USER).')
        return app_user, app_password, APP, None

    if production and app_user:
        # The app role is provisioned (DB_APP_USER comes from Terraform), so a missing password is a
        # broken configuration, not a reason to run the app as the owner.
        raise ImproperlyConfigured(
            'DB_APP_USER is set but DB_APP_PASSWORD is not: production refuses to run as the '
            'database owner once the app role exists.')
    if connect_as == APP:
        raise ImproperlyConfigured('DB_CONNECT_AS=app needs DB_APP_USER and DB_APP_PASSWORD.')
    return owner_user, owner_password, OWNER, (
        'WARNING: connecting to the database as the owner role; set DB_APP_USER and '
        'DB_APP_PASSWORD so the app runs without DDL rights (AUDIT §18 #3).')
