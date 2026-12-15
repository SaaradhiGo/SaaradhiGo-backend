"""The gig-worker database for the Telangana Welfare Board (Act 21 of 2026 s. 10; Rules rule 3).
No schema has been notified, so the columns map rule 3's categories onto what we hold; the rule
numbers, sources and gaps are in docs/telangana-gig-worker-export.md."""

import csv
import hashlib
import io
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.utils import timezone

from servers.auth_user.erasure import PLACEHOLDER_PREFIX
from servers.payments.finance_common import csv_safe

logger = logging.getLogger(__name__)

COUNTRY = 'IN'
#: Retention never goes below this, whatever the setting says (owner decision, 14 Dec).
MIN_RETENTION_MONTHS = 24
#: Weeks the beat looks back over, so an outage of up to this many weeks loses no file.
CATCH_UP_WEEKS = 5
AUDIT_ACTION = 'gig_worker_export'
EXPIRED_ACTION = 'gig_worker_export_expired'
#: Columns that carry an identifier cut to its last digits (owner, 14 Dec: last four only).
LAST4_COLUMNS = ('aadhaar_last4', 'bank_account_last4')
_LAST4 = re.compile(r'\d{4}|')
COLUMNS = (
    'worker_ref', 'full_name', 'gender', 'date_of_birth', 'mobile_number', 'email',
    'aadhaar_last4', 'bank_ifsc', 'bank_account_last4', 'operating_city', 'operating_state',
    'e_shram_uan', 'education', 'active_days', 'active_hours', 'onboarded_on', 'engagement_status',
)
STATUSES = ('active', 'onboarding', 'suspended', 'separating', 'separated')


@dataclass(frozen=True)
class Period:
    label: str
    start: date   # first day
    end: date     # first day AFTER the period


_PERIOD = re.compile(r'(\d{4})-(?:Q([1-4])|W(0[1-9]|[1-4]\d|5[0-3])|(0[1-9]|1[0-2]))')
_SHAPES = '2026-W51 (ISO week), 2026-Q4 or 2026-11'


def parse_period(label):
    """`2026-W51` (ISO week, Monday to Sunday), `2026-Q4` or `2026-11`; one spelling each, so one
    file per period. A week belongs to its ISO year: 2026-W53 runs 28 Dec 2026 to 3 Jan 2027."""
    match = _PERIOD.fullmatch((label or '').strip().upper())
    if match is None or int(match.group(1)) < 2000:
        raise ValueError(f'period must look like {_SHAPES}, not {label!r}')
    year = int(match.group(1))
    if match.group(2):
        q = int(match.group(2))
        start, label = date(year, 3 * q - 2, 1), f'{year}-Q{q}'
        end = date(year + (q == 4), 1 if q == 4 else 3 * q + 1, 1)
    elif match.group(3):
        week = int(match.group(3))
        try:
            start = date.fromisocalendar(year, week, 1)
        except ValueError:
            raise ValueError(f'{year} has no ISO week {week}') from None
        label, end = f'{year}-W{week:02d}', start + timedelta(days=7)
    else:
        month = int(match.group(4))
        start, label = date(year, month, 1), f'{year}-{month:02d}'
        end = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return Period(label, start, end)


def require_complete(period, today=None):
    """A stored file is final, so a period still running (IST) is refused."""
    if period.end > (today or timezone.localdate()):
        raise ValueError(f'{period.label} has not ended yet; only a completed period is stored.')


def last_completed_quarter(today=None):
    today = today or timezone.localdate()
    q = (today.month - 1) // 3 + 1
    year, q = (today.year - 1, 4) if q == 1 else (today.year, q - 1)
    return parse_period(f'{year}-Q{q}')


def last_completed_week(today=None):
    today = today or timezone.localdate()
    iso = (today - timedelta(days=today.weekday() + 7)).isocalendar()
    return parse_period(f'{iso[0]}-W{iso[1]:02d}')


def last_completed_month(today=None):
    first = (today or timezone.localdate()).replace(day=1)
    prev = first - timedelta(days=1)
    return parse_period(f'{prev.year}-{prev.month:02d}')


LAST_COMPLETED = {'week': last_completed_week, 'month': last_completed_month, 'quarter': last_completed_quarter}


def completed_weeks(today=None, count=CATCH_UP_WEEKS):
    """The last `count` completed ISO weeks, oldest first."""
    last = last_completed_week(today)
    return [parse_period('{0}-W{1:02d}'.format(*(last.start - timedelta(weeks=n)).isocalendar()[:2]))
            for n in range(count - 1, -1, -1)]


def scheduled_periods(today=None):
    """The periods the daily beat writes (GIG_EXPORT_PERIODS); weeks over a catch-up window, since run()
    skips a period already stored."""
    out = []
    for kind in getattr(settings, 'GIG_EXPORT_PERIODS', ['week', 'quarter']):
        out.extend(completed_weeks(today) if kind == 'week' else [LAST_COMPLETED[kind](today)])
    return out


def retention_months():
    """TELANGANA_EXPORT_RETENTION_MONTHS, read safely: a bad value means the default, and never below 24."""
    raw = getattr(settings, 'TELANGANA_EXPORT_RETENTION_MONTHS', MIN_RETENTION_MONTHS)
    try:
        months = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning('TELANGANA_EXPORT_RETENTION_MONTHS is not a whole number; using %s', MIN_RETENTION_MONTHS)
        return MIN_RETENTION_MONTHS
    if months < MIN_RETENTION_MONTHS:
        logger.warning('TELANGANA_EXPORT_RETENTION_MONTHS=%s is below the floor; using %s', months,
                       MIN_RETENTION_MONTHS)
        return MIN_RETENTION_MONTHS
    return months


def _aware(d):
    return timezone.make_aware(datetime(d.year, d.month, d.day))


def _is_anonymised(user):
    return str(user.phone_number or '').startswith(PLACEHOLDER_PREFIX)


def export_states():
    """GIG_EXPORT_STATES as upper-case state codes: {'TG'}."""
    return {s.strip().upper() for s in getattr(settings, 'GIG_EXPORT_STATES', ['TG'])}


def state_node(city):
    """The state node above (or at) a place, walking parents; None for no place or no state.
    The one rule for "in Telangana": export, notice and onboarding all read it."""
    node = city
    while node is not None and node.kind != 'state':
        node = node.parent
    return node


def _place(city):
    """(country code, state code) of the operating city: ('IN', 'TG'); '' where there is none."""
    state = state_node(city)
    if state is None:
        return '', ''
    country = (state.parent.code if state.parent is not None else '').upper()
    return country, state.code.split('-')[-1].upper()


def in_scope(city):
    """Is this operating city in an exported state? A driver with no city is not."""
    country, state = _place(city)
    return country == COUNTRY and state in export_states()


def _placement(driver):
    """Why a driver is or is not in the file: None (in scope) or an exclusion counter."""
    country, state = _place(driver.home_city)
    if not state:
        return 'excluded_no_city'       # none, or a country/global node rather than a city
    if country != COUNTRY:
        return 'excluded_not_india'
    return None if state in export_states() else 'excluded_other_state'


def require_last4_only():
    """Full numbers need the Board's notified format and the owner's legal sign-off, then a code change:
    the setting alone never switches them on."""
    if getattr(settings, 'GIG_EXPORT_FULL_IDENTIFIERS', False):
        raise ImproperlyConfigured('GIG_EXPORT_FULL_IDENTIFIERS is refused: the export writes the last '
                                   'four digits only (docs/telangana-gig-worker-export.md).')


def _status(driver, closing):
    if not driver.user_id.is_active:
        return 'separated'
    if driver.user_id_id in closing:
        return 'separating'
    if driver.status == 'blocked':
        return 'suspended'
    return 'active' if driver.approved else 'onboarding'


def _activity(driver_ids, period):
    """{driver_id: (days, seconds)} from online sessions, clipped to the period."""
    from servers.driver.models import DriverSession

    start, end = _aware(period.start), _aware(period.end)
    out = {}
    sessions = (DriverSession.objects.filter(driver_id__in=driver_ids, started_at__lt=end)
                .exclude(ended_at__lte=start).values_list('driver_id', 'started_at', 'ended_at'))
    for driver_id, began, ended in sessions.iterator():
        s, e = max(began, start), min(ended or end, end)
        if e <= s:
            continue
        days, secs = out.get(driver_id, (set(), 0))
        # The end is exclusive: a session that stops at midnight does not touch the next day.
        d, last = timezone.localtime(s).date(), timezone.localtime(e - timedelta(microseconds=1)).date()
        while d <= last:
            days.add(d)
            d += timedelta(days=1)
        out[driver_id] = (days, secs + (e - s).total_seconds())
    return {k: (len(days), secs) for k, (days, secs) in out.items()}


def _location(city):
    if city is None:
        return '', ''
    state = state_node(city)
    return city.name, state.code if state is not None else ''


def _last4(value):
    digits = re.sub(r'\D', '', value or '')
    return digits[-4:] if len(digits) >= 4 else ''


def _guard(row):
    """The last line before a row is written: an identifier column holds four digits or nothing."""
    for column in LAST4_COLUMNS:
        if not _LAST4.fullmatch(str(row[column])):
            raise ValueError(f'gig export: {column} is not four digits; refusing to write the file')
    return row


def _row(driver, activity, closing):
    user = driver.user_id
    bank = getattr(driver, 'bank_account', None)
    account = (bank.account_number or '') if bank is not None else ''
    city, state = _location(driver.home_city)
    days, secs = activity.get(driver.pk, (0, 0))
    return {
        'worker_ref': driver.public_ref or f'D-{driver.pk}',
        'full_name': csv_safe((user.full_name or '').strip()),
        'gender': user.gender or '',
        'date_of_birth': user.dob.isoformat() if user.dob else '',
        'mobile_number': csv_safe(user.phone_number or ''),
        'email': csv_safe(user.email or ''),
        'aadhaar_last4': _last4(driver.aadhaar_last4),
        'bank_ifsc': bank.ifsc_code if bank is not None else '',
        'bank_account_last4': _last4(account),
        'operating_city': city,
        'operating_state': state,
        'e_shram_uan': '',
        'education': '',
        'active_days': days,
        'active_hours': f'{secs / 3600:.1f}',
        'onboarded_on': timezone.localtime(user.created_at).date().isoformat(),
        'engagement_status': _status(driver, closing),
    }


def build(period):
    """(csv bytes, counts) for the period. Reads only; counts carry no personal data."""
    from servers.auth_user.models import AccountClosure, TestAccount
    from servers.driver.gig_board_notice import accepted_driver_ids
    from servers.driver.models import Driver

    require_last4_only()
    tests = set(TestAccount.objects.values_list('user_id', flat=True))
    closing = set(AccountClosure.objects.exclude(status='closed').values_list('user_id', flat=True))
    accepted = accepted_driver_ids()
    require_notice = getattr(settings, 'GIG_EXPORT_REQUIRE_NOTICE', False)
    counts = {'drivers_seen': 0, 'excluded_no_city': 0, 'excluded_other_state': 0, 'excluded_not_india': 0,
              'excluded_anonymised': 0, 'excluded_test': 0, 'excluded_no_notice': 0, 'rows': 0}
    kept = []
    drivers = (Driver.objects.select_related('user_id', 'home_city__parent__parent', 'bank_account')
               .filter(user_id__created_at__lt=_aware(period.end)).order_by('pk'))
    for driver in drivers.iterator(chunk_size=500):
        counts['drivers_seen'] += 1
        outside = _placement(driver)
        if _is_anonymised(driver.user_id):
            counts['excluded_anonymised'] += 1
        elif outside:
            counts[outside] += 1
        elif driver.is_seed or driver.user_id_id in tests:
            counts['excluded_test'] += 1
        elif require_notice and driver.pk not in accepted:
            counts['excluded_no_notice'] += 1
        else:
            kept.append(driver)
    activity = _activity([d.pk for d in kept], period)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator='\n')
    writer.writeheader()
    status_counts = dict.fromkeys(STATUSES, 0)
    for driver in kept:
        row = _guard(_row(driver, activity, closing))
        status_counts[row['engagement_status']] += 1
        writer.writerow(row)
    counts['rows'] = len(kept)
    counts['by_status'] = status_counts
    counts['added_in_period'] = sum(1 for d in kept if _aware(period.start) <= d.user_id.created_at)
    counts['notice_accepted'] = sum(1 for d in kept if d.pk in accepted)
    counts['notice_pending'] = len(kept) - counts['notice_accepted']
    return buf.getvalue().encode('utf-8-sig'), counts


def require_encrypted(storage, name):
    """Files are encrypted at rest: on S3 every write must ask for SSE; a local disk is for dev and tests only."""
    from storages.backends.s3boto3 import S3Boto3Storage

    if isinstance(storage, S3Boto3Storage):
        if not storage.get_object_parameters(name).get('ServerSideEncryption'):
            raise ImproperlyConfigured('gig export: the storage does not ask for server-side encryption')
    elif getattr(settings, 'IS_PRODUCTION', True):
        raise ImproperlyConfigured('gig export: production stores the file only in the encrypted private bucket')


def _write(row, period, name):
    """Build and store the file on `row`; the CSV bytes live only in this frame."""
    require_encrypted(row.file.storage, name)
    content, counts = build(period)
    row.sha256, row.row_count, row.counts = hashlib.sha256(content).hexdigest(), counts['rows'], counts
    row.file.save(name, ContentFile(content), save=False)


def run(period, *, actor_label, rebuild=False, today=None):
    """Store a completed period's export once; a repeat returns the existing row. Audited."""
    from servers.admin_audit.services import record_admin_action
    from servers.driver.models import GigWorkerExport

    require_complete(period, today)
    existing = GigWorkerExport.objects.filter(period=period.label).first()
    if existing is not None and not rebuild:
        return existing, False
    if existing is not None and existing.file_deleted_at is not None:
        raise ValueError(f'{period.label} passed its retention period; its file is not rebuilt.')
    if existing is not None and existing.uploads.exists():
        raise ValueError(f'{period.label} was submitted to the Board; a submitted file is a statutory record '
                         'and is not rebuilt.')
    row = existing or GigWorkerExport(period=period.label, period_start=period.start,
                                      period_end=period.end - timedelta(days=1))
    row.columns, row.created_by_label = list(COLUMNS), actor_label[:255]
    old_name = existing.file.name if existing is not None else ''
    if existing is not None:
        row.rebuilt_at = timezone.now()
    try:
        _write(row, period, f'gig-workers-{period.label}.csv')
    except Exception:
        # Error reporters keep frame locals and the frames below hold the CSV: none travel with this.
        raise RuntimeError(f'gig export {period.label}: building or storing the file failed') from None
    try:
        with transaction.atomic():
            row.save()
            record_admin_action(
                None, action=AUDIT_ACTION, target_type='gig_worker_export', target_id=row.pk,
                after={'period': period.label, 'rebuilt': existing is not None, 'sha256': row.sha256,
                       'counts': row.counts, 'environment': getattr(settings, 'ENVIRONMENT', '')},
                reason=f'Telangana gig-worker database {period.label} (Act 21 of 2026 s. 10)')
    except IntegrityError:
        # A concurrent run stored this period first: drop our copy, keep theirs.
        row.file.delete(save=False)
        return GigWorkerExport.objects.get(period=period.label), False
    if old_name and old_name != row.file.name:
        row.file.storage.delete(old_name)
    return row, True


def summary_lines(period, counts):
    """What a log may print: the period, counts and column names. Never a row."""
    flat = {k: v for k, v in counts.items() if not isinstance(v, dict)}
    flat.update({f'status_{k}': v for k, v in counts.get('by_status', {}).items()})
    return [f'gig export: period={period.label} ' + ' '.join(f'{k}={v}' for k, v in flat.items()),
            'gig export: columns=' + ','.join(COLUMNS)]


def expires_on(row, months=None):
    """The first day a stored file is past retention: its period's end plus the retention months."""
    months = retention_months() if months is None else months
    return row.period_end + timedelta(days=1) + relativedelta(months=months)


def expire(today=None):
    """Delete stored files past retention; each row keeps its counts, audit trail and upload records."""
    from servers.admin_audit.services import record_admin_action
    from servers.driver.models import GigWorkerExport

    today = today or timezone.localdate()
    months = retention_months()
    expired = []
    for row in GigWorkerExport.objects.filter(file_deleted_at__isnull=True).order_by('period_start'):
        if expires_on(row, months) > today:
            continue
        try:
            # The file goes first; the row is marked only once it is gone, so a failure is retried tomorrow.
            if row.file.name:
                row.file.storage.delete(row.file.name)
            with transaction.atomic():
                row.file, row.file_deleted_at = '', timezone.now()
                row.save(update_fields=['file', 'file_deleted_at'])
                record_admin_action(
                    None, action=EXPIRED_ACTION, target_type='gig_worker_export', target_id=row.pk,
                    after={'period': row.period, 'retention_months': months},
                    reason=f'Telangana gig-worker file {row.period} past retention')
        except Exception:  # noqa: BLE001 - one bad row must not keep the others past retention
            logger.exception('gig export retention: export #%s (%s) not deleted; retried next run', row.pk,
                             row.period)
            continue
        expired.append(row.period)
    return expired
