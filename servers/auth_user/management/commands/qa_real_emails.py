"""QA only: put in the test inbox exactly what users get, by running the real views and tasks for
the QA account holding the inbox (no samples, no labels). One line per flow: name, user id, sent or
skipped and why; never an address, link, token or password."""
import secrets
from contextlib import contextmanager
from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from .qa_receipt_inbox import HOLDER, RIDERS, inbox_address

# password_changed runs before password_reset: a reset invalidates every earlier reset link.
FLOWS = ('verify_email', 'password_changed', 'password_reset', 'receipt_in', 'receipt_us')


@contextmanager
def _watch(inbox):
    """Record what happened to each message for the inbox. Wraps the one way out (and the name
    receipts imported from it) without changing what it does."""
    import servers.notifications.direct.email as direct
    import servers.ride.receipts as receipts

    real, seen = direct.send_email, []

    def watched(*, to, **kwargs):
        result = real(to=to, **kwargs)
        if (to or '').strip().lower() == inbox.lower():
            seen.append(result)
        return result

    direct.send_email = receipts.send_email = watched
    try:
        yield seen
    finally:
        direct.send_email = receipts.send_email = real


def _outcome(seen):
    sent = sum(1 for ok, _ in seen if ok)
    if sent:
        return 'sent' if sent == 1 else f'sent x{sent}'
    if not seen:
        return 'skipped: no email was sent'
    # The first word only ("blocked", "undeliverable", an exception class): never an address.
    return f'skipped: {seen[-1][1].split(":")[0][:60]}'


def _post(view, user=None, data=None, **kwargs):
    """Call a real API view in-process, as a request from that user (or anonymous)."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    hosts = [h.lstrip('.') for h in settings.ALLOWED_HOSTS if h.strip('.*')]
    request = APIRequestFactory().post('/', data or {}, format='json', HTTP_HOST=hosts[0] if hosts else 'localhost')
    if user is not None:
        force_authenticate(request, user=user)
    return view(request, **kwargs)


def _reset(user):
    """The real reset: a token from the real generator, a random password never printed or kept."""
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    from servers.auth_user.password_views import reset_password, reset_tokens

    user.refresh_from_db()
    data = {'uid': urlsafe_base64_encode(force_bytes(user.pk)), 'token': reset_tokens.make_token(user),
            'new_password': secrets.token_urlsafe(24)}
    return _post(reset_password, data=data)


class Command(BaseCommand):
    help = 'QA: send the test inbox the real emails of the chosen flows (verify, reset, receipts).'

    def add_arguments(self, parser):
        parser.add_argument('--flows', default='all', help=f'comma-separated: {", ".join(FLOWS)}; or all')

    def handle(self, *args, flows='all', **opts):
        if settings.IS_PRODUCTION:
            raise CommandError('QA only.')
        inbox = inbox_address()
        if not inbox:
            raise CommandError('AUTH_EMAIL_ALLOWLIST holds no exact address.')
        wanted = set(FLOWS) if flows.strip() == 'all' else {f.strip() for f in flows.split(',') if f.strip()}
        unknown = wanted - set(FLOWS)
        if unknown or not wanted:
            raise CommandError(f'Unknown flow(s): {", ".join(sorted(unknown)) or "(none)"}. Choose from {", ".join(FLOWS)}.')
        try:
            for flow in (f for f in FLOWS if f in wanted):
                try:
                    user_id, result = self._run(flow, inbox)
                except CommandError as exc:  # ours and qa_receipt_inbox's carry ids, never an address
                    user_id, result = '-', f'skipped: {exc}'
                except Exception as exc:  # noqa: BLE001 - the next flow still runs; the class name only
                    user_id, result = '-', f'skipped: {type(exc).__name__}'
                self.stdout.write(f'{flow}: user {user_id} {result}')
        finally:
            # The inbox always ends back on its usual holder.
            call_command('qa_receipt_inbox', restore=True, stdout=StringIO())

    def _run(self, flow, inbox):
        from django.contrib.auth import get_user_model

        if flow.startswith('receipt_'):
            country = flow[-2:].upper()
            call_command('qa_receipt_inbox', country=country, stdout=StringIO())
            rider = get_user_model().objects.get(pk=RIDERS[country])
            with _watch(inbox) as seen:
                how = self._receipt(rider, inbox)
            return rider.pk, how if how.startswith('skipped') else f'{how} {_outcome(seen)}'

        call_command('qa_receipt_inbox', restore=True, stdout=StringIO())
        user = get_user_model().objects.get(pk=HOLDER)
        with _watch(inbox) as seen:
            note = getattr(self, f'_{flow}')(user, inbox)
        result = note if note and note.startswith('skipped') else _outcome(seen) + (note or '')
        return user.pk, result

    def _verify_email(self, user, inbox):
        from servers.auth_user.password_views import request_email_verification

        # The real "send me the link again"; it does not refuse an address that is already verified.
        _post(request_email_verification, user=user)

    def _password_reset(self, user, inbox):
        from servers.auth_user.password_views import forgot_password

        if _post(forgot_password, data={'email': inbox}).status_code == 429:
            return 'skipped: rate-limited for this address (try again within the hour)'

    def _password_changed(self, user, inbox):
        note = ''
        user.refresh_from_db()
        if not user.has_usable_password():
            # A first password is not a change, so the real path sends nothing for it.
            if _reset(user).status_code != 200:
                return 'skipped: setting a first password was refused'
            note = ' (the account had no password: one was set first, silently)'
        response = _reset(user)
        if response.status_code != 200:
            return f'skipped: reset refused ({response.status_code})'
        return note

    def _receipt(self, rider, inbox):
        """The NEWEST paid trip only: issue its receipt as the payment does, or resend it through the
        rider's own "resend receipt". A receipt first sent elsewhere is pointed at the inbox only while
        the rider holds the inbox, so nothing is ever sent to any other address."""
        from servers.ride.models import Receipt, Trip
        from servers.ride.receipt_on_payment import payment_is_final
        from servers.ride.tasks import issue_receipt_for_trip
        from servers.ride.views import resend_receipt

        trips = (Trip.objects.filter(user_id=rider, status_id__status_code='completed')
                 .select_related('status_id').order_by('-completed_at', '-id')[:50])
        trip = next((t for t in trips if payment_is_final(t)), None)
        if trip is None:
            return 'skipped: no completed, paid trip'
        receipt = Receipt.objects.filter(trip_id=trip).order_by('-version', '-id').first()
        if receipt is None:
            issue_receipt_for_trip.run(trip.id)
            made = Receipt.objects.filter(trip_id=trip).order_by('-version', '-id').first()
            return f'trip {trip.id} new receipt {made.receipt_number if made else "(none)"}'
        rider.refresh_from_db(fields=['email'])
        note = ''
        if (receipt.sent_to_email or '').strip().lower() != inbox.lower():
            if (rider.email or '').strip().lower() != inbox.lower():
                return f'skipped: trip {trip.id} receipt was sent elsewhere and the rider does not hold the inbox'
            Receipt.objects.filter(pk=receipt.pk).update(sent_to_email=rider.email)
            note = ' (now to the inbox)'
        _post(resend_receipt, user=rider, trip_id=trip.id)
        return f'trip {trip.id} resend receipt {receipt.receipt_number}{note}'
