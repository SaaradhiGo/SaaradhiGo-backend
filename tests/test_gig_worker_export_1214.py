"""Telangana gig-worker export (docs/telangana-gig-worker-export.md): Telangana only, well-formed, private, once."""

import csv
import io
import re
from datetime import date, timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from conftest import seed_admin_access
from servers.admin_access.models import AdminAssignment, AdminRole, GeoNode
from servers.admin_audit.models import AdminAuditLog
from servers.auth_user.models import AccountClosure, TestAccount
from servers.driver import gig_export
from servers.driver.models import Driver, DriverBankAccount, DriverSession, GigWorkerExport
from servers.driver.tasks import export_gig_workers

pytestmark = pytest.mark.django_db
User = get_user_model()
API = '/api/v1/driver/admin/gig-worker-exports/'
ACCOUNT = '123456789012'
_seq = iter(range(1000))


@pytest.fixture
def geo(db, monkeypatch, tmp_path):
    monkeypatch.setattr(GigWorkerExport._meta.get_field('file'), 'storage',
                        FileSystemStorage(location=str(tmp_path)))
    seed_admin_access()
    return {n.code: n for n in GeoNode.objects.all()}


def current_period():
    today = timezone.localdate()
    return gig_export.parse_period(f'{today.year}-Q{(today.month - 1) // 3 + 1}')


def driver(phone=None, city=None, **extra):
    n = next(_seq)
    phone = phone or f'+9198480{n:05d}'
    user = User.objects.create_user(phone_number=phone, username=phone, role='driver',
                                    full_name=f'Worker {n}', email=f'w{n}@example.test',
                                    gender='female', dob=date(1990, 1, 2))
    return Driver.objects.create(user_id=user, home_city=city, aadhaar_last4='4321', **extra)


def admin(code, scope):
    n = next(_seq)
    u = User.objects.create_user(phone_number=f'+9197700{n:05d}', username=f'op{n}', role='admin',
                                 is_staff=True, email=f'op{n}@saaradhigo.test')
    AdminAssignment.objects.create(admin=u, role=AdminRole.objects.get(code=code), scope=scope)
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(u)}')
    return c


def rows(content):
    return list(csv.DictReader(io.StringIO(content.decode('utf-8-sig'))))


def stored(**kwargs):
    """Store the current quarter as if it had ended (drivers made in a test are created today)."""
    period = current_period()
    return gig_export.run(period, actor_label='test', today=period.end, **kwargs)


def test_only_telangana_drivers_are_written(geo):
    hyd = driver(city=geo['IN-TG-HYD'], approved=True)
    wgl = driver(city=geo['IN-TG-WGL'])
    driver()                                                    # no operating city, +91 phone
    driver(city=geo['IN-AP-VJA'])                               # India, another state
    driver('+12085550101', city=geo['US-ID-TV'])                # US by city
    driver('+12085550102')                                      # US phone, no city
    content, counts = gig_export.build(current_period())
    refs = {r['worker_ref'] for r in rows(content)}
    assert refs == {hyd.public_ref or f'D-{hyd.pk}', wgl.public_ref or f'D-{wgl.pk}'}
    assert b'+1208' not in content and b'Vijayawada' not in content
    assert counts['rows'] == 2 and counts['excluded_no_city'] == 2
    assert counts['excluded_other_state'] == 1 and counts['excluded_not_india'] == 1


def test_columns_present_and_well_formed(geo):
    d = driver(city=geo['IN-TG-HYD'], approved=True)
    DriverBankAccount.objects.create(driver=d, bank_name='SBI', account_number=ACCOUNT, ifsc_code='SBIN0000001')
    now = timezone.now()
    DriverSession.objects.create(driver=d, started_at=now - timedelta(hours=3), ended_at=now - timedelta(hours=1),
                                 duration_seconds=7200)
    content, _ = gig_export.build(current_period())
    assert content.startswith(b'\xef\xbb\xbf')
    assert content.decode('utf-8-sig').splitlines()[0] == ','.join(gig_export.COLUMNS)
    (row,) = rows(content)
    assert re.fullmatch(r"'\+91\d{10}", row['mobile_number'])
    assert row['full_name'].startswith('Worker ') and row['email'].endswith('@example.test')
    assert row['gender'] == 'female' and row['date_of_birth'] == '1990-01-02'
    assert row['aadhaar_last4'] == '4321' and row['bank_ifsc'] == 'SBIN0000001'
    assert row['bank_account_last4'] == '9012' and ACCOUNT.encode() not in content
    assert row['operating_city'] == 'Hyderabad' and row['operating_state'] == 'IN-TG'
    assert row['e_shram_uan'] == '' and row['education'] == ''
    assert row['active_days'] in ('1', '2') and row['active_hours'] == '2.0'
    assert date.fromisoformat(row['onboarded_on']) == timezone.localdate()
    assert row['engagement_status'] == 'active'


def test_anonymised_test_and_seed_accounts_are_left_out(geo):
    keep = driver(city=geo['IN-TG-HYD'])
    gone = driver(city=geo['IN-TG-HYD'])
    User.objects.filter(pk=gone.user_id_id).update(phone_number=f'deleted-{gone.user_id_id}', full_name='',
                                                   is_active=False)
    driver(city=geo['IN-TG-HYD'], is_seed=True)
    TestAccount.objects.create(user=driver(city=geo['IN-TG-HYD']).user_id)
    content, counts = gig_export.build(current_period())
    assert [r['worker_ref'] for r in rows(content)] == [keep.public_ref or f'D-{keep.pk}']
    assert b'deleted-' not in content
    assert (counts['excluded_anonymised'], counts['excluded_test']) == (1, 2)


def test_separations_are_marked(geo):
    closing = driver(city=geo['IN-TG-HYD'], approved=True)
    AccountClosure.objects.create(user=closing.user_id, status='waiting_payouts')
    left = driver(city=geo['IN-TG-HYD'])
    User.objects.filter(pk=left.user_id_id).update(is_active=False)
    driver(city=geo['IN-TG-HYD'], status='blocked')
    _, counts = gig_export.build(current_period())
    assert counts['by_status'] == {'active': 0, 'onboarding': 0, 'suspended': 1,
                                   'separating': 1, 'separated': 1}


def test_a_period_is_written_once_and_audited(geo):
    driver(city=geo['IN-TG-HYD'])
    first, written = stored()
    again, written_again = stored()
    assert written and not written_again and first.pk == again.pk
    assert GigWorkerExport.objects.count() == 1
    assert AdminAuditLog.objects.filter(action=gig_export.AUDIT_ACTION).count() == 1
    old_name = first.file.name
    rebuilt, _ = stored(rebuild=True)
    assert rebuilt.pk == first.pk and rebuilt.rebuilt_at is not None
    assert not rebuilt.file.storage.exists(old_name) and rebuilt.file.storage.exists(rebuilt.file.name)
    audit = AdminAuditLog.objects.filter(action=gig_export.AUDIT_ACTION).order_by('id')
    assert audit.count() == 2 and audit.last().after['counts']['rows'] == 1
    assert 'Worker' not in str(audit.last().after)


def test_beat_writes_last_week_and_quarter_once(geo):
    driver(city=geo['IN-TG-HYD'])
    today = timezone.localdate() + timedelta(days=200)
    written = export_gig_workers(today=today)
    assert [p.split('-')[1][0] for p in written] == ['W'] * gig_export.CATCH_UP_WEEKS + ['Q']
    assert export_gig_workers(today=today) == []
    assert GigWorkerExport.objects.count() == gig_export.CATCH_UP_WEEKS + 1


def test_file_field_uses_the_private_bucket_and_asks_for_encryption():
    from base.storage_backends import EncryptedPrivateDocumentStorage, PrivateDocumentStorage

    storage = GigWorkerExport._meta.get_field('file').storage
    assert isinstance(storage, EncryptedPrivateDocumentStorage) and isinstance(storage, PrivateDocumentStorage)
    assert storage.custom_domain is None
    assert storage.get_object_parameters('gig_worker_exports/x.csv')['ServerSideEncryption'] == 'AES256'
    gig_export.require_encrypted(storage, 'gig_worker_exports/x.csv')


def test_dry_run_prints_counts_and_columns_only(geo):
    d = driver(city=geo['IN-TG-HYD'])
    out = io.StringIO()
    call_command('export_gig_workers', '--dry-run', '--period', current_period().label, stdout=out)
    text = out.getvalue()
    assert 'rows=1' in text and 'columns=worker_ref,' in text
    assert d.user_id.phone_number not in text and 'Worker' not in text and '@' not in text
    assert GigWorkerExport.objects.count() == 0


@pytest.mark.parametrize('label,start,end', [
    ('2026-Q4', date(2026, 10, 1), date(2027, 1, 1)),
    ('2026-q1', date(2026, 1, 1), date(2026, 4, 1)),
    ('2026-12', date(2026, 12, 1), date(2027, 1, 1)),
    ('2026-W51', date(2026, 12, 14), date(2026, 12, 21)),
    ('2026-w53', date(2026, 12, 28), date(2027, 1, 4)),     # ISO year 2026 has 53 weeks
    ('2027-W01', date(2027, 1, 4), date(2027, 1, 11)),
    ('2026-W01', date(2025, 12, 29), date(2026, 1, 5)),     # week 1 starts in the year before
])
def test_periods(label, start, end):
    p = gig_export.parse_period(label)
    assert (p.start, p.end) == (start, end)
    assert gig_export.last_completed_quarter(date(2027, 1, 5)).label == '2026-Q4'
    assert gig_export.last_completed_month(date(2027, 1, 5)).label == '2026-12'
    with pytest.raises(ValueError):
        gig_export.parse_period('2026-Q5')


def test_download_needs_privacy_manage_for_india(geo):
    driver(city=geo['IN-TG-HYD'])
    row, _ = stored()
    assert admin('city_ops_manager', geo['IN-TG-HYD']).get(API).status_code == 403
    AdminRole.objects.create(code='us-privacy', name='US privacy', permissions=['privacy.manage'])
    us_privacy = admin('us-privacy', geo['US'])
    assert us_privacy.get(API).status_code == 403
    assert us_privacy.get(f'{API}{row.pk}/download/').status_code == 403
    owner = admin('super_admin', geo['GLOBAL'])
    listing = owner.get(API)
    assert listing.status_code == 200
    assert 'http' not in str(listing.json()) and listing.json()['data']['results'][0]['row_count'] == 1
    r = owner.get(f'{API}{row.pk}/download/')
    assert r.status_code == 200 and r['Cache-Control'] == 'no-store'
    assert b''.join(r.streaming_content).startswith(b'\xef\xbb\xbfworker_ref,')
    assert AdminAuditLog.objects.filter(action='gig_worker_export_downloaded').count() == 1


@pytest.mark.parametrize('label', ['2026-1', '2026-001', '2026-+1', '2026-Q04', '2026-Q0', '2026-13',
                                   '2026-00', ' 2026 -11', '26-11', '2026-11-01', '', '2026-W1', '2026-W00',
                                   '2026-W54', '2027-W53', '2026-W051'])
def test_one_spelling_per_period(label):
    with pytest.raises(ValueError):
        gig_export.parse_period(label)


def test_labels_are_rebuilt_from_numbers():
    assert gig_export.parse_period(' 2026-q4 ').label == '2026-Q4'
    assert gig_export.parse_period('2026-01').label == '2026-01'
    assert gig_export.parse_period('2026-w05').label == '2026-W05'


def test_a_period_that_has_not_ended_is_not_stored(geo):
    driver(city=geo['IN-TG-HYD'])
    with pytest.raises(ValueError):
        gig_export.run(current_period(), actor_label='test')
    month = gig_export.parse_period(timezone.localdate().strftime('%Y-%m'))
    with pytest.raises(ValueError):
        gig_export.run(month, actor_label='test', today=month.end - timedelta(days=1))
    with pytest.raises(CommandError):
        call_command('export_gig_workers', '--period', current_period().label, stdout=io.StringIO())
    assert GigWorkerExport.objects.count() == 0


def test_a_storage_failure_carries_no_rows_in_its_frames(geo, monkeypatch):
    driver(city=geo['IN-TG-HYD'])
    storage = GigWorkerExport._meta.get_field('file').storage

    def broken(name, content):
        raise OSError('bucket said no')

    monkeypatch.setattr(storage, '_save', broken)
    with pytest.raises(RuntimeError) as caught:
        stored()
    err = caught.value
    assert err.__suppress_context__ and err.__cause__ is None
    tb = err.__traceback__.tb_next          # skip this test's own frame
    while tb is not None:
        for value in tb.tb_frame.f_locals.values():
            assert not re.search(r'Worker \d|\+9198480', repr(value)), repr(value)[:80]
        tb = tb.tb_next
    assert GigWorkerExport.objects.count() == 0


def test_a_city_with_no_state_is_not_telangana(geo):
    driver(city=geo['GLOBAL'])
    driver(city=geo['IN'])
    content, counts = gig_export.build(current_period())
    assert rows(content) == [] and counts['excluded_no_city'] == 2


def test_an_open_session_counts_to_the_period_end(geo):
    d = driver(city=geo['IN-TG-HYD'])
    period = gig_export.parse_period('2026-11')
    start = timezone.make_aware(timezone.datetime(2026, 11, 30, 22, 0))
    DriverSession.objects.create(driver=d, started_at=start, ended_at=None)
    assert gig_export._activity([d.pk], period) == {d.pk: (1, 7200.0)}
