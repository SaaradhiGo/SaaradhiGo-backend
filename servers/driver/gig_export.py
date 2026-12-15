"""The gig-worker database for the Telangana Welfare Board (Act 21 of 2026 s. 10; Rules rule 3).
No schema has been notified, so the columns map rule 3's categories onto what we hold; the rule
numbers, sources and gaps are in docs/telangana-gig-worker-export.md."""

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.utils import timezone

from servers.auth_user.erasure import PLACEHOLDER_PREFIX
from servers.payments.finance_common import csv_safe

COUNTRY = 'IN'
AUDIT_ACTION = 'gig_worker_export'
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


_PERIOD = re.compile(r'(\d{4})-(?:Q([1-4])|(0[1-9]|1[0-2]))')


def parse_period(label):
    """`2026-Q4` (a quarter) or `2026-11` (a month); one spelling each, so one file per period."""
    match = _PERIOD.fullmatch((label or '').strip().upper())
    if match is None or int(match.group(1)) < 2000:
        raise ValueError(f'period must look like 2026-Q4 or 2026-11, not {label!r}')
    year = int(match.group(1))
    if match.group(2):
        q = int(match.group(2))
        start, label = date(year, 3 * q - 2, 1), f'{year}-Q{q}'
        end = date(year + (q == 4), 1 if q == 4 else 3 * q + 1, 1)
    else:
        month = int(match.group(3))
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


def last_completed_month(today=None):
    first = (today or timezone.localdate()).replace(day=1)
    prev = first - timedelta(days=1)
    return parse_period(f'{prev.year}-{prev.month:02d}')


def _aware(d):
    return timezone.make_aware(datetime(d.year, d.month, d.day))


def _is_anonymised(user):
    return str(user.phone_number or '').startswith(PLACEHOLDER_PREFIX)


def _country(driver, memo):
    from servers.driver.compliance import driver_country_code

    city = driver.home_city
    if city is not None:
        if city.pk not in memo:
            memo[city.pk] = getattr(city.country, 'code', None)
        if memo[city.pk]:
            return memo[city.pk]
    # No city, or a city node with no country (Global): the driver's own phone decides.
    return driver_country_code(driver)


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
    parts = [p for p in (city.path or '').split('/') if p]
    state = next((p for p in parts if p.count('-') == 1), '')
    return city.name, state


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
        'aadhaar_last4': driver.aadhaar_last4 or '',
        'bank_ifsc': bank.ifsc_code if bank is not None else '',
        'bank_account_last4': account[-4:] if len(account) >= 4 else '',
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
    from servers.driver.models import Driver

    tests = set(TestAccount.objects.values_list('user_id', flat=True))
    closing = set(AccountClosure.objects.exclude(status='closed').values_list('user_id', flat=True))
    counts = {'drivers_seen': 0, 'excluded_not_india': 0, 'excluded_anonymised': 0,
              'excluded_test': 0, 'rows': 0}
    memo, kept = {}, []
    drivers = (Driver.objects.select_related('user_id', 'home_city', 'bank_account')
               .filter(user_id__created_at__lt=_aware(period.end)).order_by('pk'))
    for driver in drivers.iterator(chunk_size=500):
        counts['drivers_seen'] += 1
        if _is_anonymised(driver.user_id):
            counts['excluded_anonymised'] += 1
        elif _country(driver, memo) != COUNTRY:
            counts['excluded_not_india'] += 1
        elif driver.is_seed or driver.user_id_id in tests:
            counts['excluded_test'] += 1
        else:
            kept.append(driver)
    activity = _activity([d.pk for d in kept], period)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator='\n')
    writer.writeheader()
    status_counts = dict.fromkeys(STATUSES, 0)
    for driver in kept:
        row = _row(driver, activity, closing)
        status_counts[row['engagement_status']] += 1
        writer.writerow(row)
    counts['rows'] = len(kept)
    counts['by_status'] = status_counts
    counts['added_in_period'] = sum(1 for d in kept if _aware(period.start) <= d.user_id.created_at)
    return buf.getvalue().encode('utf-8-sig'), counts


def _write(row, period, name):
    """Build and store the file on `row`; the CSV bytes live only in this frame."""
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
