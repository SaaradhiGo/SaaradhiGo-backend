"""QA only (round 22): put a QA email rider back to "no verified mobile number", the state of a rider who signed
up by email, so the first booking asks for a number (the web/app phone step). Only qa.*@saaradhigo.test riders;
audited; prints the user id only. Fails closed outside QA.

    manage.py qa_email_rider_unverified --email qa.rider-receipt@saaradhigo.test
"""
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

QA_EMAIL = re.compile(r'^qa\.[a-z0-9.-]+@saaradhigo\.test$')


class Command(BaseCommand):
    help = 'QA only: give a QA email rider a placeholder phone again, so booking asks for a number.'

    def add_arguments(self, parser):
        parser.add_argument('--email', required=True)

    def handle(self, *args, email, **opts):
        if settings.IS_PRODUCTION or (settings.ENVIRONMENT or '').strip().lower() != 'qa':
            raise CommandError('QA only.')
        email = email.strip().lower()
        if not QA_EMAIL.match(email):
            raise CommandError('Only qa.*@saaradhigo.test accounts.')
        from servers.admin_audit.services import record_admin_action
        from servers.auth_user.phone_identity import is_placeholder_phone, placeholder_phone

        with transaction.atomic():
            user = get_user_model().objects.select_for_update().filter(email__iexact=email).first()
            if user is None or getattr(user, 'role', None) != 'rider' or user.is_staff or user.is_superuser:
                raise CommandError('No QA rider with that email.')
            if is_placeholder_phone(user.phone_number):
                self.stdout.write(f'qa_email_rider_unverified: user {user.pk} already has no verified number')
                return
            old = user.phone_number
            user.phone_number = placeholder_phone()
            fields = ['phone_number']
            if user.username == old:
                user.username = user.phone_number
                fields.append('username')
            user.save(update_fields=fields)
            record_admin_action(None, action='qa_phone_unverified', target_type='user', target_id=user.pk,
                                reason='QA round 22: email rider without a verified number (web phone step test)')
        self.stdout.write(f'qa_email_rider_unverified: user {user.pk} now has no verified number')
