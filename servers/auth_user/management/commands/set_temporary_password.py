"""Give an operator account a temporary password, or create one with it (owner, 24 Dec).

    QA_TEMP_PASSWORD=... manage.py set_temporary_password --user-id 327 --actor-email A --reason R
    QA_TEMP_PASSWORD=... manage.py set_temporary_password --create EMAIL --name N --phone P ...

The password is read from an environment variable and never printed, stored in clear or put
in an audit row. The account must choose its own password at the next sign-in (asked first,
before anything else) and, where two-step sign-in is on and nothing is enrolled, then scans a
fresh authenticator QR code. Every session ends. No role is granted or removed here.
"""

import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from base import ops_mfa
from base.countries import normalize_phone
from base.permissions import is_operator
from servers.admin_audit.actor_option import add_actor_argument, attributed, require_actor
from servers.admin_audit.services import record_admin_action
from servers.auth_user.identity import InvalidEmail, normalize_email
from servers.auth_user.session_revocation import revoke_all_refresh_tokens

COMMAND = 'set_temporary_password'
MIN_LENGTH = 16
User = get_user_model()


class Command(BaseCommand):
    help = 'Set a temporary password (read from an environment variable) on an operator account.'

    def add_arguments(self, parser):
        who = parser.add_mutually_exclusive_group(required=True)
        who.add_argument('--user-id', type=int, help='An existing operator account.')
        who.add_argument('--create', metavar='EMAIL', help='Create a new operator account (no role).')
        parser.add_argument('--name', default='', help='With --create: the person\'s name.')
        parser.add_argument('--phone', default='', help='With --create: phone with country code.')
        parser.add_argument('--password-env', default='QA_TEMP_PASSWORD',
                            help='Environment variable holding the temporary password.')
        parser.add_argument('--reason', required=True, help='Why; goes on the audit row.')
        add_actor_argument(parser, required=True)

    def handle(self, *args, **options):
        temporary = os.environ.get(options['password_env'], '')
        if len(temporary) < MIN_LENGTH:
            raise CommandError(f'${options["password_env"]} must hold a password of {MIN_LENGTH}+ characters.')
        reason = (options['reason'] or '').strip()
        if len(reason) < 10:
            raise CommandError('Give a reason of at least 10 characters.')
        actor = require_actor(options, COMMAND)

        with transaction.atomic(), attributed(actor, COMMAND, reason=reason):
            user = self._create(options) if options['create'] else self._existing(options['user_id'])
            user.set_password(temporary)
            user.must_change_password = True
            user.temporary_password_set_at = timezone.now()
            user.save(update_fields=['password', 'must_change_password', 'temporary_password_set_at'])
            ended = revoke_all_refresh_tokens(user)
            pending = False
            if ops_mfa.mfa_enabled() and not ops_mfa.has_device(user):
                if ops_mfa.pending_totp_device(user) is None:
                    ops_mfa.enroll_totp(user)
                pending = True
            record_admin_action(None, action='operator_temporary_password', target_type='User',
                                target_id=str(user.pk), reason=reason,
                                after={'must_change_password': True, 'sessions_ended': ended,
                                       'authenticator_pending': pending, 'created': bool(options['create'])})
        self.stdout.write(f'{COMMAND}: user id {user.pk} must choose a new password at next sign-in; '
                          f'authenticator pending: {"yes" if pending else "no"}; sessions ended: {ended}')

    def _existing(self, pk):
        user = User.objects.filter(pk=pk).first()
        if user is None or not is_operator(user):
            raise CommandError(f'No operator account has id {pk}.')
        if user.is_superuser or getattr(user, 'is_break_glass', False):
            raise CommandError('Superuser and break-glass accounts are managed from a shell only.')
        if not user.is_active:
            raise CommandError('The account is switched off; reactivate it first.')
        return user

    def _create(self, options):
        try:
            email = normalize_email(options['create'])
        except InvalidEmail as exc:
            raise CommandError(f'That is not a usable email address: {exc}') from exc
        from servers.platform_ops.markets import default_phone_country

        phone = normalize_phone(str(options['phone']).strip(), default_country=default_phone_country())
        name = (options['name'] or '').strip()
        if not phone or not name:
            raise CommandError('--create needs --name and --phone (with country code).')
        if User.objects.filter(email__iexact=email).exists() or User.objects.filter(phone_number=phone).exists():
            raise CommandError('An account already uses that email or phone; nothing was changed.')
        user = User(phone_number=phone, username=phone, email=email, email_verified_at=timezone.now(),
                    full_name=name, role='admin', is_staff=True, is_superuser=False)
        user.set_unusable_password()
        user.save()
        return user
