"""Create or update the app's non-owner database role and grant it row access (AUDIT §18 #3).

Run by the deploy as the owner, right after `migrate`, so every table a migration adds is granted
before the new code starts. Idempotent and additive: it never revokes, drops or changes ownership.
Without DB_APP_USER / DB_APP_PASSWORD it does nothing (QA and production switch over separately).
"""
import os
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

TABLE_PRIVILEGES = 'SELECT, INSERT, UPDATE, DELETE'
SEQUENCE_PRIVILEGES = 'USAGE, SELECT, UPDATE'
# No superuser, no DDL-adjacent rights, and no inheritance from roles that might be granted later.
CREATE_ATTRIBUTES = 'LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT'
# On PG16 only a superuser may even name SUPERUSER/REPLICATION/BYPASSRLS in ALTER ROLE, and the RDS
# owner is not one: an existing role is checked for those instead (see handle).
ALTER_ATTRIBUTES = 'LOGIN NOCREATEDB NOCREATEROLE NOINHERIT'


def grant_statements(app, owner, database, schema='public'):
    """The statements after the role exists; identifiers arrive already quoted."""
    return [
        f'GRANT CONNECT ON DATABASE {database} TO {app}',
        f'GRANT USAGE ON SCHEMA {schema} TO {app}',
        f'GRANT {TABLE_PRIVILEGES} ON ALL TABLES IN SCHEMA {schema} TO {app}',
        f'GRANT {SEQUENCE_PRIVILEGES} ON ALL SEQUENCES IN SCHEMA {schema} TO {app}',
        # Tables and sequences later migrations create (as the owner) are granted at creation.
        f'ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA {schema} '
        f'GRANT {TABLE_PRIVILEGES} ON TABLES TO {app}',
        f'ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA {schema} '
        f'GRANT {SEQUENCE_PRIVILEGES} ON SEQUENCES TO {app}',
    ]


class Command(BaseCommand):
    help = 'Create/update the non-owner app database role and grant it DML on every table (deploy step).'

    def handle(self, *args, **options):
        app_user = (os.environ.get('DB_APP_USER') or '').strip()
        app_password = os.environ.get('DB_APP_PASSWORD') or ''
        if not (app_user and app_password):
            self.stdout.write('app db role: DB_APP_USER/DB_APP_PASSWORD not set; nothing to do')
            return
        if not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', app_user):
            raise CommandError('app db role: DB_APP_USER must be a plain lower-case identifier')
        if connection.vendor != 'postgresql':
            raise CommandError('app db role: PostgreSQL only')

        from psycopg2.extensions import encrypt_password

        connection.ensure_connection()
        quote = connection.ops.quote_name
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute('SELECT current_user, current_database()')
            owner, database = cur.fetchone()
            if app_user == owner:
                raise CommandError('app db role: DB_APP_USER is the role running this command; '
                                   'run it as the owner (DB_CONNECT_AS=owner)')
            cur.execute('SELECT rolsuper OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname = %s',
                        [app_user])
            row = cur.fetchone()
            if row and row[0]:
                raise CommandError(f'app db role: {app_user} has SUPERUSER, REPLICATION or BYPASSRLS; '
                                   'refusing to use it')
            if row:
                cur.execute("SELECT pg_has_role(%s, %s, 'MEMBER')", [app_user, owner])
                if cur.fetchone()[0]:
                    raise CommandError(f'app db role: {app_user} is a member of {owner}; refusing to use it')
            cur.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND pg_get_userbyid(c.relowner) = %s", [app_user])
            if cur.fetchone()[0]:
                raise CommandError(f'app db role: {app_user} owns tables; it must not own the schema')

            # A SCRAM verifier, hashed here: the plain password never reaches the server or its log.
            verifier = encrypt_password(app_password, app_user, connection.connection, 'scram-sha-256')
            verb, attributes = ('ALTER', ALTER_ATTRIBUTES) if row else ('CREATE', CREATE_ATTRIBUTES)
            cur.execute(f'{verb} ROLE {quote(app_user)} WITH {attributes} PASSWORD %s', [verifier])
            for statement in grant_statements(quote(app_user), quote(owner), quote(database)):
                cur.execute(statement)
        self.stdout.write(f'app db role: {app_user} {"updated" if row else "created"}; '
                          f'DML granted on public tables and sequences, defaults set for {owner}')
