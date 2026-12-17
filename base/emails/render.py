"""Render one transactional email for the recipient's market (IN or US) and language, and send it
through `base.auth_email.send_message`, which applies the QA allowlist and the market's sender."""

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.template.loader import render_to_string

from base import email_layout
from base.market_dates import full_date, stamp
from base.money import format_money, whole_units

from .catalog import CATALOG
from .render_types import Money, Phone
from .strings import LANGUAGES, STRINGS

logger = logging.getLogger(__name__)

MARKETS = ('IN', 'US')

#: Emails to staff: their "Questions?" line names the internal support contact, never the app's Help.
STAFF_KEYS = frozenset({'auth.staff_invite', 'approvals.waiting', 'reports.daily_summary',
                        'reports.city_ops_daily', 'security.mfa_reset',
                        'fleet.partner_invite'})  # partners use the console (owner, 14 Dec)


#: Driver-facing emails: India's grievance officer line is printed on them (IT Rules 2021).
DRIVER_PREFIXES = ('driver.', 'payout.', 'commission.')


@dataclass(frozen=True)
class Rendered:
    subject: str
    text: str
    html: str


def market_of(country):
    code = str(country or '').upper()[:2]
    return code if code in MARKETS else 'IN'


def money(value):
    """India: whole rupees ("₹1,250"). USA: dollars and cents ("$23.65")."""
    amount = Decimal(str(value.amount if value.amount is not None else 0))
    if whole_units(value.currency):
        amount = amount.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
        text = format_money(abs(amount), value.currency).removesuffix('.00')
    else:
        text = format_money(abs(amount), value.currency)
    return f'-{text}' if amount < 0 else text


def masked_phone(number):
    digits = re.sub(r'\D', '', str(number or ''))
    return f'•••• {digits[-4:]}' if digits else ''


def fmt(value, market, tz):
    if isinstance(value, Money):
        return money(value)
    if isinstance(value, Phone):
        return masked_phone(value.number)
    if isinstance(value, datetime):
        return stamp(value.astimezone(tz), market)
    if isinstance(value, date):
        return full_date(value, market)
    if isinstance(value, (list, tuple, dict)):
        return value
    return '' if value is None else str(value)


def first_name(full_name):
    """The greeting's name: the first word of a full name, never an email or phone ('' when unusable)."""
    word = (str(full_name or '').split() or [''])[0].strip(',')
    return '' if '@' in word or any(ch.isdigit() for ch in word) else word[:40]


class _Blank(dict):
    def __missing__(self, key):
        return ''


def _strings(key, language, values):
    table = STRINGS.get(key, {})
    words = dict(table.get('en', {}))
    words.update(table.get(language, {}))
    flat = _Blank({k: v for k, v in values.items() if isinstance(v, str)})
    return {k: v.format_map(flat) for k, v in words.items()}


def support_text(market):
    from base import legal_entity

    e = legal_entity.entity(market)
    return ' or '.join(x for x in (e.get('support_email'), e.get('support_phone')) if x)


def reply_to_for(key, market):
    """Reply-To for a rider/driver email: the market's support mailbox. Staff emails have none."""
    if key in STAFF_KEYS:
        return []
    address = (getattr(settings, 'SUPPORT_EMAIL_BY_COUNTRY', None) or {}).get(market)
    return [address] if address else []


def _tidy(text):
    text = re.sub(r'[ \t]+\n', '\n', text)
    return re.sub(r'\n{3,}', '\n\n', text).strip() + '\n'


def render(key, *, country=None, language=None, facts=None, html=True):
    """Subject, plain text and HTML for `key`. Facts are raw values; Money, Phone, dates and
    datetimes are formatted here for the market (datetimes in facts['tz'], else the market's zone)."""
    from base import legal_entity
    from base.countries import get_country

    spec = CATALOG[key]
    market = market_of(country)
    language = language if language in LANGUAGES else 'en'
    facts = dict(facts or {})
    if market != 'US':
        facts.pop('tips', None)  # India has no tips (D5): never a tip line, even a zero one
        facts.pop('tip', None)
    tz = ZoneInfo(facts.pop('tz', None) or get_country(market).default_timezone)
    brand = getattr(settings, 'PLATFORM_BRAND_NAME', 'SaaradhiGo')
    values = {k: fmt(v, market, tz) for k, v in facts.items()}
    values['brand'] = brand
    values['first_name'] = first_name(values.get('first_name'))
    # English-only emails (console, receipt body) keep an English greeting and footer too.
    if language not in STRINGS.get(key, {}) or set(STRINGS[key][language]) <= {'subject'}:
        common_language = 'en'
    else:
        common_language = language
    support = (getattr(settings, 'INTERNAL_SUPPORT_CONTACT', '') if key in STAFF_KEYS else '') or support_text(market)
    common = _strings('_common', common_language, {**values, 'support': support})
    if 'method' in values:
        values['method'] = common.get(f'method_{values["method"]}', values['method'])
    words = _strings(key, language, values)
    context = {
        's': words, 'c': common, 'v': values, 'brand': brand, 'market': market, 'language': common_language,
        'greeting': common['hello'] if values['first_name'] else common['hello_anon'],
        'support_line': (common['support'] if support else common['support_app']) if key in STAFF_KEYS
        else common['support_reply'],
        'grievance_line': (legal_entity.grievance_line(market) if market == 'IN'
                           and key.startswith(DRIVER_PREFIXES) else ''),
        'rows': [(words.get(sk, sk), values.get(vk, '')) for sk, vk in spec.rows],
        'next_text': words.get(f'next_{market}', words.get('next', '')),
        'ink': email_layout.INK, 'text2': email_layout.TEXT_2, 'text3': email_layout.TEXT_3,
        'band': email_layout.BAND, 'line': email_layout.LINE, 'gold': email_layout.GOLD,
        'gold_light': email_layout.GOLD_LIGHT, 'font': email_layout.FONT,
        'logo_url': email_layout.logo_url(market),
    }
    text = _tidy(render_to_string(f'emails/{spec.template}.txt', context))
    body = render_to_string(f'emails/{spec.template}.html', context) if html else ''
    return Rendered(subject=words.get('subject', brand), text=text, html=body)


def user_language(user):
    try:
        return user.preference.preferred_language or 'en'
    except (ObjectDoesNotExist, AttributeError):
        return 'en'


def user_market(user):
    """IN or US: a `country` the object carries, else the country of the account's phone number."""
    from base.countries import country_of_phone

    explicit = getattr(user, 'country', '')
    if explicit:
        return market_of(explicit)
    found = country_of_phone(getattr(user, 'phone_number', None) or None)
    return market_of(found.code if found else 'IN')


def send(key, *, to, country=None, language=None, facts=None, attachments=None, html=True):
    """Render and hand to `send_email`. Returns (sent, reason); never raises from the send."""
    from servers.notifications.direct.email import send_email

    r = render(key, country=country, language=language, facts=facts, html=html)
    return send_email(to=to, subject=r.subject, body=r.text, html=r.html or None,
                        attachments=attachments, country=market_of(country),
                        reply_to=reply_to_for(key, market_of(country)))


def send_to_user(key, user, facts=None, *, country=None):
    if not getattr(user, 'email', ''):
        return False, 'no_email'
    facts = {'first_name': getattr(user, 'full_name', ''), **(facts or {})}
    return send(key, to=user.email, country=country or user_market(user),
                language=user_language(user), facts=facts)


def send_after_commit(key, user, facts=None, *, country=None):
    """Send once the current transaction commits (at once outside one). A failure is logged and
    swallowed: an email never undoes or breaks the state change that caused it."""
    def _go():
        try:
            sent, reason = send_to_user(key, user, facts, country=country)
            if not sent:
                logger.info('transactional_email_not_sent key=%s user_id=%s reason=%s',
                            key, getattr(user, 'pk', None), reason)
        except Exception:  # noqa: BLE001
            logger.exception('transactional_email_failed key=%s user_id=%s', key, getattr(user, 'pk', None))

    transaction.on_commit(_go)
