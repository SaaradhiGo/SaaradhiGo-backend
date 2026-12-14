"""Authentication emails: reset a password, verify an address.

WHY THIS IS NOT `send_mail` AT THE CALL SITE
--------------------------------------------
Email delivery is **not configured in this deployment**. There is no
`EMAIL_BACKEND`, `EMAIL_HOST` or `DEFAULT_FROM_EMAIL` in settings and none in
the QA environment's variables, so Django falls back to its default: SMTP on
`localhost:25`, which does not exist on Railway. Receipt email has the same
gap and fails silently today — the Receipt row is written, `send_failure_reason`
is populated, and nobody notices because nobody is watching that column.

A password reset cannot be allowed to fail that quietly. If the mail does not
leave, the user is waiting for a link that will never arrive, and the only
clue is a field in a database row.

So this module:

  * returns a **boolean** that says whether the message was handed to a
    working backend, which the views log;
  * logs at **ERROR** with a named event when delivery is impossible, so it
    appears in the Railway log stream rather than only in a column;
  * **refuses to report success** for a send that cannot have happened.

It deliberately does NOT raise. A failed reset email must not 500 the
endpoint, because the response is identical for every outcome by design (see
`password_views.FORGOT_MESSAGE`) and a 500 would itself be an enumeration
signal.

LINKS POINT AT THE FRONTEND, NOT THE API
----------------------------------------
`FRONTEND_URL` is already set in the QA environment and is where a human
should land. The token is carried in the query string for the page to post
back to `/auth/password/reset/`. If `FRONTEND_URL` is unset the mail still
goes out with a bare token and an instruction, which is ugly but recoverable
— better than no mail.
"""

import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection

logger = logging.getLogger(__name__)

#: Backends that genuinely discard the message.
#:
#: Only `dummy` qualifies. `locmem` was here too at first, which was wrong on
#: reflection: locmem *captures* the message in `mail.outbox`, it is the
#: standard Django test backend, and it cannot be reached by accident — a
#: deployment has to set EMAIL_BACKEND to it explicitly AND set
#: DEFAULT_FROM_EMAIL. Treating it as undeliverable made every test that
#: asserts a message was composed fail, which is a sign the rule was drawn in
#: the wrong place.
#:
#: The guard's real teeth are the two checks below — SMTP with no host, and no
#: From address — because those are the live QA situation: no mail
#: configuration at all, Django defaulting to localhost:25, and receipts
#: failing silently.
_NON_DELIVERING_BACKENDS = (
    'django.core.mail.backends.dummy.EmailBackend',
)


def _from_address(country=None):
    """The From: address, or '' when nothing is explicitly configured.

    Per market (13 Nov): `EMAIL_FROM_BY_COUNTRY` ({"IN": "...", "US": "..."}, JSON) wins for the
    recipient's market, else `DEFAULT_FROM_EMAIL`.

    Deliberately does NOT fall back to `SERVER_EMAIL`. Django defaults that
    to 'root@localhost', which is non-empty, so falling back made
    `delivery_is_configured()` answer True on a deployment with no mail
    configuration at all -- the precise false reassurance this module exists
    to prevent.
    """
    by_country = getattr(settings, 'EMAIL_FROM_BY_COUNTRY', None) or {}
    if country and by_country.get(str(country).upper()):
        return by_country[str(country).upper()]
    return getattr(settings, 'DEFAULT_FROM_EMAIL', '') or ''


def _market_of(to, country=None):
    """The recipient's market: the caller's, else the account's (by its phone number), else India."""
    if country:
        return str(country).upper()[:2]
    try:
        from django.contrib.auth import get_user_model

        from base.emails.render import user_market

        user = (get_user_model().objects.filter(email__iexact=str(to or '').strip())
                .only('phone_number').first())
        return user_market(user) if user else 'IN'
    except Exception:  # noqa: BLE001 - a footer never blocks a message
        return 'IN'


def entity_footer(country):
    """'SaaradhiGo. Operated by DeepTrics Software Solutions Pvt Ltd.' plus the address when set."""
    from base import legal_entity

    e = legal_entity.entity(country)
    brand = getattr(settings, 'PLATFORM_BRAND_NAME', 'SaaradhiGo')
    lines = [f'{brand}. Operated by {e["legal_name"]}.']
    if e.get('registered_address'):
        lines.append(e['registered_address'])
    return lines


def email_suppressed(address):
    """True when SES reported a permanent bounce or a complaint for an account on this address
    (the SNS webhook opted it out of all email, source `webhook:ses`). Nothing is sent to it."""
    try:
        from servers.notifications.models import NotificationPreference

        return NotificationPreference.objects.filter(
            user__email__iexact=str(address or '').strip(), channel='email', opted_in=False,
            source__startswith='webhook:ses').exists()
    except Exception:  # noqa: BLE001 - a lookup failure never blocks mail
        return False


def delivery_is_configured():
    """Can this deployment actually send a message?

    Checked explicitly rather than discovered through a swallowed exception,
    so the reason appears in the log once and clearly.
    """
    backend = getattr(settings, 'EMAIL_BACKEND', '')
    if not backend:
        return False, 'EMAIL_BACKEND is not set'
    if backend in _NON_DELIVERING_BACKENDS:
        # Correct for tests and local development. Reported as "not
        # delivering" so nothing upstream claims a message was sent.
        return False, f'EMAIL_BACKEND is {backend.rsplit(".", 2)[-2]}'
    if backend.endswith('console.EmailBackend'):
        # A developer reading stdout IS delivery, for their purposes. Reported
        # as configured so local flows work end to end, and named in the log
        # so nobody mistakes a console deployment for a mailing one.
        logger.info('auth_email_console_backend — messages print to stdout')
        return True, ''
    if backend.endswith('smtp.EmailBackend'):
        host = getattr(settings, 'EMAIL_HOST', '') or ''
        if not host or host in ('localhost', '127.0.0.1'):
            return False, 'EMAIL_HOST is unset or localhost'
    if not _from_address():
        return False, 'DEFAULT_FROM_EMAIL is not set'
    return True, ''


def production_mail_missing():
    """Production with no working mail backend (17 Nov: PROD runs before SES). Registration, password
    reset and operator invites then answer EMAIL_NOT_CONFIGURED instead of pretending to send."""
    return bool(getattr(settings, 'IS_PRODUCTION', False)) and not delivery_is_configured()[0]


EMAIL_NOT_CONFIGURED_MESSAGE = "Email isn't set up yet. We're launching soon."


def verification_is_deliverable():
    """Can this deployment actually deliver an email verification link?

    WHY THE ANSWER CHANGES WHAT AUTH DOES.

    `email_login` refuses an unverified address, and an address is verified
    by clicking a link in an email. On a deployment with no mail backend
    that pair is a lock with no key: registration returns 201, the account
    exists, the screen says "check your email", and nothing is ever sent.
    The person can never sign in, and nothing they do can change that.

    So where mail cannot be delivered, the address is treated as verified --
    at registration, and on the way in for an account stranded before that
    rule existed.

    NOT IN PRODUCTION. There the same situation is a misconfiguration, and
    accepting a password for an address nobody proved they own would let
    anyone register against a stranger's address and hold a working account
    on it. Production refuses to boot without a mail backend (see the guard
    in base/settings.py), so this is unreachable there by construction --
    and gated here anyway, because "unreachable" is a property of today's
    settings and this is a property of the rule.

    Lives here rather than in a view so the registration path and the
    sign-in path cannot drift apart on it.
    """
    from django.conf import settings

    ok, _ = delivery_is_configured()
    if ok:
        return True
    return bool(getattr(settings, 'IS_PRODUCTION', False))


def backend_leaves_the_machine():
    """Does the configured backend actually put a message on the wire?

    console prints to stdout, locmem captures into `mail.outbox`, dummy
    discards. None of them can reach a real person, which is why
    `recipient_allowed()` exempts them -- enforcing an allowlist there would
    make local development and the test suite useless without protecting
    anybody.

    Exposed because the allowlist is only half the answer to "would this
    message reach that address": a deployment can be *allowed* to write to an
    address and still be incapable of it. `email_safety_check` reported "YES,
    it would be SENT" for a console deployment before this existed, which is
    the opposite of reassuring when the point of the command is to confirm
    that nothing can escape.
    """
    backend = getattr(settings, 'EMAIL_BACKEND', '') or ''
    if not backend:
        return False
    return not (
        backend.endswith('console.EmailBackend')
        or backend.endswith('locmem.EmailBackend')
        or backend in _NON_DELIVERING_BACKENDS
    )


def recipient_allowed(address):
    """May this deployment write to this address? Returns (ok, reason).

    Production is unrestricted -- it is supposed to email customers.

    Everywhere else, a delivering backend may only write to
    `settings.AUTH_EMAIL_ALLOWLIST`. The accident being prevented is concrete:
    QA pointed at real SES, a real customer's address in QA's database, and a
    password-reset link for a live account landing in that person's inbox.

    An EMPTY allowlist on a delivering non-production deployment blocks
    everything. That is the deliberate direction: the safe default for "we do
    not yet know who we may write to" is nobody, and the refusal is logged
    with the reason so it cannot be mistaken for a broken mailer.

    Console and locmem backends are exempt -- nothing leaves the machine, and
    blocking them would make local development and the test suite useless.
    """
    environment = str(getattr(settings, 'ENVIRONMENT', '') or '').lower()
    if environment == 'production':
        return True, ''

    if not backend_leaves_the_machine():
        return True, ''

    allowlist = [a.lower() for a in getattr(settings, 'AUTH_EMAIL_ALLOWLIST', [])]
    if not allowlist:
        return False, (
            f'environment={environment or "unset"} is not production and '
            'AUTH_EMAIL_ALLOWLIST is empty, so no address may be emailed'
        )

    target = str(address or '').strip().lower()
    if not target:
        return False, 'no recipient'

    for entry in allowlist:
        if entry.startswith('@'):
            if target.endswith(entry):
                return True, ''
        elif target == entry:
            return True, ''

    return False, (
        f'recipient is not in AUTH_EMAIL_ALLOWLIST (environment='
        f'{environment or "unset"})'
    )


def _frontend_link(path, uid, token, market=None):
    """The recipient's market www host (base.emails.links); FRONTEND_URL where no directory exists."""
    from base.emails.links import web_link

    base = web_link(market, path)
    return f'{base}?uid={uid}&token={token}' if base else ''


def with_entity_footer(body, html, market):
    """The market's entity under the text, and inside the card where the HTML marks `<!--footer-->`
    (templates/emails/base.html), else before </body>. The preview command uses it too."""
    footer = entity_footer(market)
    body = f"{body.rstrip()}\n\n--\n" + '\n'.join(footer)
    if html:
        from django.utils.html import escape as _esc
        foot = '<br>'.join(_esc(x) for x in footer)
        tail = (f'<p style="margin:24px 0 0;color:#6B6B6B;font-size:14px;line-height:20px;">{foot}</p>')
        if '<!--footer-->' in html:
            html = html.replace('<!--footer-->', tail, 1)
        else:
            html = html.replace('</body>', tail + '</body>', 1) if '</body>' in html else html + tail
    return body, html


def send_message(*, to, subject, body, html=None, attachments=None, country=None):
    """Hand one message to the configured backend. Returns (sent, reason).

    THE ONE WAY OUT
    ---------------
    This is the only place in the codebase that may call `message.send()`.
    Receipt email used to build its own `EmailMultiAlternatives` in
    `servers/ride/receipts.py` and send it directly, which meant it was
    governed by neither `delivery_is_configured()` nor
    `AUTH_EMAIL_ALLOWLIST`. The consequence was not theoretical: QA pointed
    at real SES, with a real customer address in a restored dump, would have
    emailed that person a GST receipt for a test trip. "An empty QA allowlist
    blocks all outbound email" is only true if every sender comes through
    here.

    `attachments` is a list of (filename, content, mimetype) tuples, which is
    what a receipt PDF needs. Never raises; the reason is returned so a caller
    with somewhere to record it (Receipt.send_failure_reason) can.
    """
    allowed, why = recipient_allowed(to)
    if allowed and email_suppressed(to):
        # 13 Nov: SES reported a hard bounce or a complaint for this address (SNS webhook).
        allowed, why = False, 'suppressed after a bounce or complaint'
    if not allowed:
        # The address is NOT logged, for the same reason as below.
        logger.warning(
            'auth_email_blocked reason=%s subject=%r — the message was NOT '
            'sent. Set AUTH_EMAIL_ALLOWLIST to permit a test recipient.',
            why, subject,
        )
        return False, f'blocked: {why}'

    ok, reason = delivery_is_configured()
    if not ok:
        # The address is NOT logged. An auth log that lists the addresses it
        # failed to reach is an account list.
        logger.error(
            'auth_email_undeliverable reason=%s subject=%r — the message was '
            'NOT sent. Configure EMAIL_BACKEND/EMAIL_HOST/DEFAULT_FROM_EMAIL.',
            reason, subject,
        )
        return False, f'undeliverable: {reason}'

    # Every message names the entity operating the recipient's market (13 Nov).
    market = _market_of(to, country)
    body, html = with_entity_footer(body, html, market)

    try:
        message = EmailMultiAlternatives(
            subject=subject,
            body=body,
            from_email=_from_address(market),
            to=[to],
            connection=get_connection(fail_silently=False),
        )
        if html:
            message.attach_alternative(html, 'text/html')
        for attachment in attachments or ():
            message.attach(*attachment)
        message.send(fail_silently=False)
        return True, ''
    except Exception as exc:  # noqa: BLE001
        logger.error(
            'auth_email_send_failed subject=%r error=%s: %s',
            subject, type(exc).__name__, exc,
        )
        return False, f'{type(exc).__name__}: {exc}'[:512]


def _send(*, to, subject, body, html=None, country=None):
    """Boolean form, for the auth flows whose callers only log success."""
    sent, _reason = send_message(to=to, subject=subject, body=body, html=html, country=country)
    return sent


def _auth_email(key, user, path, uid, token, **facts):
    """Render an account email from its template. No host for the link: text only, with the raw values."""
    from base.emails.render import render, user_language, user_market

    market = user_market(user)
    link = _frontend_link(path, uid, token, market)
    facts.update(link=link, uid='' if link else uid, token='' if link else token)
    r = render(key, country=market, language=user_language(user), facts=facts, html=bool(link))
    return _send(to=user.email, subject=r.subject, body=r.text, html=r.html or None, country=market)


def send_password_reset(*, user, uid, token):
    """A link to set a new password. Returns True if it was sent."""
    minutes = int(getattr(settings, 'PASSWORD_RESET_TIMEOUT', 7200)) // 60
    return _auth_email('auth.password_reset', user, '/reset-password',
                       uid, token, minutes=minutes)


def send_email_verification(*, user, uid, token):
    """A link that proves the recipient controls the address."""
    return _auth_email('auth.verify_email', user, '/verify-email', uid, token)


def send_account_invite(*, user, uid, token, role_label, invited_by):
    """An operator-created account's first set-password link. No password is generated or sent:
    the recipient chooses one through the reset flow, which also verifies the address.
    `invited_by` is the inviter's name and role (`inviter_label`), never a phone number."""
    return _auth_email('auth.staff_invite', user, '/reset-password',
                       uid, token, role=role_label, invited_by=invited_by)
