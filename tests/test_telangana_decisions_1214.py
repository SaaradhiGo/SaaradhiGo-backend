"""Owner decisions of 14 Dec on the Telangana gig-worker export (docs/telangana-gig-worker-export.md):
last four digits only, weekly files, Board upload records, the driver notice, retention."""

import csv
import io
import re
from datetime import date, datetime, timedelta

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from servers.admin_access.models import AdminRole
from servers.admin_audit.models import AdminAuditLog
from servers.auth_user.models import UserPreference
from servers.driver import gig_board_notice as gbn
from servers.driver import gig_export, requirements
from servers.driver.models import (DriverBankAccount, DriverSession, GigBoardNoticeAcceptance, GigWorkerExport,
                                   GigWorkerExportUpload)
from servers.driver.tasks import expire_gig_worker_exports
from test_gig_worker_export_1214 import admin, current_period, driver, geo, rows  # noqa: F401

pytestmark = pytest.mark.django_db
API = '/api/v1/driver/admin/gig-worker-exports/'
NOTICE = '/api/v1/driver/gig-board-notice/'


def past_export():
    """A week that has truly ended, so an upload time of now is after it."""
    return gig_export.run(gig_export.parse_period('2026-W50'), actor_label='test')[0]


def as_driver(d):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(d.user_id)}')
    return c


# -- 2. last four digits only ------------------------------------------------------------------------------

def test_identifiers_never_carry_more_than_four_digits(geo):
    d = driver(city=geo['IN-TG-HYD'])
    DriverBankAccount.objects.create(driver=d, bank_name='SBI', account_number='0012 3456 7890 1234',
                                     ifsc_code='SBIN0000001')
    content, _ = gig_export.build(current_period())
    (row,) = rows(content)
    assert row['bank_account_last4'] == '1234' and row['aadhaar_last4'] == '4321'
    for column in gig_export.LAST4_COLUMNS:
        assert re.fullmatch(r'\d{4}|', row[column])
    assert b'34567890' not in content


def test_full_identifiers_setting_is_refused(geo, settings):
    driver(city=geo['IN-TG-HYD'])
    settings.GIG_EXPORT_FULL_IDENTIFIERS = True
    with pytest.raises(ImproperlyConfigured):
        gig_export.build(current_period())


def test_the_row_guard_refuses_a_long_identifier():
    row = dict.fromkeys(gig_export.COLUMNS, '')
    row['aadhaar_last4'] = '123456789012'
    with pytest.raises(ValueError):
        gig_export._guard(row)
    assert gig_export._last4('123456789012') == '9012' and gig_export._last4('12') == ''


# -- 3. weekly files, IST, year boundaries ---------------------------------------------------------------

@pytest.mark.parametrize('today,week', [
    (date(2027, 1, 4), '2026-W53'),        # Monday after the 53-week year's last week
    (date(2027, 1, 3), '2026-W52'),        # Sunday: W53 has not ended
    (date(2026, 1, 5), '2026-W01'),        # W01 ran 29 Dec 2025 to 4 Jan 2026
    (date(2026, 1, 4), '2025-W52'),
    (date(2026, 12, 14), '2026-W50'),
])
def test_last_completed_week(today, week):
    assert gig_export.last_completed_week(today).label == week


def test_beat_periods_are_recent_weeks_and_the_quarter(settings):
    assert [p.label for p in gig_export.scheduled_periods(date(2027, 1, 4))] == [
        '2026-W49', '2026-W50', '2026-W51', '2026-W52', '2026-W53', '2026-Q4']
    settings.GIG_EXPORT_PERIODS = ['week']
    assert [p.label for p in gig_export.scheduled_periods(date(2027, 1, 11))][-2:] == ['2026-W53', '2027-W01']


def test_a_three_week_outage_loses_no_week(geo):
    from servers.driver.tasks import export_gig_workers

    driver(city=geo['IN-TG-HYD'])
    export_gig_workers(today=date(2027, 1, 4))                    # stores up to 2026-W53
    written = export_gig_workers(today=date(2027, 1, 25))         # beat down for three weeks
    assert written == ['2027-W01', '2027-W02', '2027-W03']
    weeks = set(GigWorkerExport.objects.filter(period__contains='-W').values_list('period', flat=True))
    assert {'2026-W53', '2027-W01', '2027-W02', '2027-W03'} <= weeks


def test_a_week_is_complete_only_after_its_sunday_ist():
    week = gig_export.parse_period('2026-W53')
    with pytest.raises(ValueError):
        gig_export.require_complete(week, today=date(2027, 1, 3))
    gig_export.require_complete(week, today=date(2027, 1, 4))


def test_week_activity_is_clipped_at_ist_midnight(geo):
    d = driver(city=geo['IN-TG-HYD'])
    start = timezone.make_aware(datetime(2027, 1, 3, 23, 30))          # Sunday 23:30 IST
    DriverSession.objects.create(driver=d, started_at=start, ended_at=start + timedelta(hours=1))
    assert gig_export._activity([d.pk], gig_export.parse_period('2026-W53')) == {d.pk: (1, 1800.0)}
    assert gig_export._activity([d.pk], gig_export.parse_period('2027-W01')) == {d.pk: (1, 1800.0)}


# -- 3. Board upload records -----------------------------------------------------------------------------

def test_upload_record_needs_privacy_manage_for_india_and_is_audited(geo):
    row = past_export()
    body = {'board_reference': 'TGWB-ACK-0001', 'note': 'portal upload'}
    url = f'{API}{row.pk}/uploads/'
    assert admin('city_ops_manager', geo['IN-TG-HYD']).post(url, body, format='json').status_code == 403
    AdminRole.objects.create(code='us-privacy', name='US privacy', permissions=['privacy.manage'])
    assert admin('us-privacy', geo['US']).post(url, body, format='json').status_code == 403
    assert GigWorkerExportUpload.objects.count() == 0
    owner = admin('super_admin', geo['GLOBAL'])
    r = owner.post(url, body, format='json')
    assert r.status_code == 201 and r.json()['data']['board_reference'] == 'TGWB-ACK-0001'
    upload = GigWorkerExportUpload.objects.get()
    assert upload.export_id == row.pk and upload.recorded_by is not None and upload.recorded_by_label
    audit = AdminAuditLog.objects.get(action='gig_worker_export_upload_recorded')
    assert audit.after['board_reference'] == 'TGWB-ACK-0001' and audit.after['period'] == row.period
    listed = owner.get(API).json()['data']['results'][0]
    assert listed['uploads'][0]['board_reference'] == 'TGWB-ACK-0001'
    assert listed['expires_on'] and listed['file_deleted_at'] is None


def test_upload_record_validation(geo):
    row = past_export()
    owner, url = admin('super_admin', geo['GLOBAL']), f'{API}{row.pk}/uploads/'
    future = (timezone.now() + timedelta(days=1)).isoformat()
    before_end = timezone.make_aware(datetime.combine(row.period_end, datetime.min.time())).isoformat()
    for body in ({}, {'board_reference': 'x' * 101}, {'board_reference': 'A1', 'note': 'n' * 501},
                 {'board_reference': 'A1', 'uploaded_at': future},
                 {'board_reference': 'A1', 'uploaded_at': before_end},
                 {'board_reference': 'A1', 'uploaded_at': 'yesterday'}):
        assert owner.post(url, body, format='json').status_code == 400, body
    assert owner.post(f'{API}999999/uploads/', {'board_reference': 'A1'}, format='json').status_code == 404
    assert GigWorkerExportUpload.objects.count() == 0


# -- 4. driver notice ------------------------------------------------------------------------------------

def test_notice_fetch_accept_and_version(geo, monkeypatch):
    d = driver(city=geo['IN-TG-HYD'])
    UserPreference.objects.create(user=d.user_id, preferred_language='te')
    c = as_driver(d)
    got = c.get(NOTICE).json()['data']
    assert got['required'] and got['pending'] and got['accepted'] is None
    assert got['version'] == gbn.VERSION and got['requested_language'] == 'te'
    assert got['language'] == 'en' and got['translation_pending']           # te is a draft until reviewed
    assert '24 months' in ' '.join(got['paragraphs']) and got['accept_label']
    assert c.post(NOTICE, {'version': gbn.VERSION, 'language': 'en'}, format='json').status_code == 400
    assert c.post(NOTICE, {'version': 'old', 'language': 'en', 'accept': True}, format='json').status_code == 409
    assert c.post(NOTICE, {'version': gbn.VERSION, 'language': 'te', 'accept': True},
                  format='json').status_code == 400
    r = c.post(NOTICE, {'version': gbn.VERSION, 'language': 'en', 'accept': True}, format='json',
               HTTP_X_APP_VERSION='3.4.0')
    assert r.status_code == 200 and not r.json()['data']['pending']
    assert r.json()['data']['accepted']['version'] == gbn.VERSION
    c.post(NOTICE, {'version': gbn.VERSION, 'language': 'en', 'accept': True}, format='json')
    (acc,) = GigBoardNoticeAcceptance.objects.all()
    assert (acc.language, acc.app_version, acc.ip_address) == ('en', '3.4.0', '127.0.0.1')
    monkeypatch.setattr(gbn, 'VERSION', 'tg-board-test-v2')
    assert c.get(NOTICE).json()['data']['pending']                        # a new version asks again


def test_reviewed_translation_is_served(geo, settings):
    settings.GIG_BOARD_NOTICE_REVIEWED_LANGUAGES = ['en', 'te']
    d = driver(city=geo['IN-TG-HYD'])
    got = as_driver(d).get(f'{NOTICE}?lang=te').json()['data']
    assert got['language'] == 'te' and not got['translation_pending'] and got['title'] == gbn.TEXTS['te']['title']
    assert as_driver(d).post(NOTICE, {'version': gbn.VERSION, 'language': 'te', 'accept': True},
                             format='json').status_code == 200


def test_one_rule_for_telangana_in_export_notice_and_onboarding(geo):
    from servers.admin_access.models import GeoNode

    us_phone = driver('+12085550199', city=geo['IN-TG-HYD'])          # US phone, homed in Hyderabad
    alt_state = GeoNode.objects.create(kind='state', code='TG', name='Telangana (alt code)', parent=geo['IN'])
    plain = driver(city=GeoNode.objects.create(kind='city', code='TGX', name='Alt city', parent=alt_state))
    content, _ = gig_export.build(current_period())
    exported = {r['worker_ref'] for r in rows(content)}
    for d in (us_phone, plain):
        assert (d.public_ref or f'D-{d.pk}') in exported
        assert gbn.required_for(d) and as_driver(d).get(NOTICE).json()['data']['pending']
        assert 'gig_board_notice' in [i['key'] for i in requirements.checklist(d)['items']]


def test_notice_is_not_required_outside_telangana(geo):
    for d in (driver(city=geo['IN-AP-VJA']), driver()):
        got = as_driver(d).get(NOTICE).json()['data']
        assert not got['required'] and not got['pending']
        assert 'gig_board_notice' not in [i['key'] for i in requirements.checklist(d)['items']]


def test_notice_is_an_onboarding_step_that_does_not_block(geo):
    d = driver(city=geo['IN-TG-HYD'])
    data = requirements.checklist(d)
    (item,) = [i for i in data['items'] if i['key'] == 'gig_board_notice']
    assert (item['status'], item['need'], item['step'], item['blocks_online']) == ('missing', 'required',
                                                                                    'personal', False)
    assert 'gig_board_notice' not in data['blocking']
    gbn.accept(d, language='en')
    (item,) = [i for i in requirements.checklist(d)['items'] if i['key'] == 'gig_board_notice']
    assert item['status'] == 'done'


def test_export_counts_notice_status_and_exports_regardless(geo, settings):
    accepted, pending = driver(city=geo['IN-TG-HYD']), driver(city=geo['IN-TG-HYD'])
    gbn.accept(accepted, language='en')
    content, counts = gig_export.build(current_period())
    assert len(rows(content)) == 2 and (counts['notice_accepted'], counts['notice_pending']) == (1, 1)
    settings.GIG_EXPORT_REQUIRE_NOTICE = True
    content, counts = gig_export.build(current_period())
    assert [r['worker_ref'] for r in rows(content)] == [accepted.public_ref or f'D-{accepted.pk}']
    assert counts['excluded_no_notice'] == 1 and pending.pk


def test_erasure_clears_the_acceptance_ip(geo):
    from servers.auth_user.erasure import anonymise_user

    d = driver(city=geo['IN-TG-HYD'])
    gbn.accept(d, language='en', ip_address='203.0.113.9')
    anonymise_user(d.user_id, reason='driver asked', reference='REQ-1', actor_label='test')
    (acc,) = GigBoardNoticeAcceptance.objects.all()
    assert acc.ip_address is None and acc.version == gbn.VERSION


# -- 5. retention and encryption --------------------------------------------------------------------------

def test_retention_deletes_the_file_on_its_day_and_keeps_the_record(geo):
    driver(city=geo['IN-TG-HYD'])
    week = gig_export.parse_period('2026-W53')
    row, _ = gig_export.run(week, actor_label='test', today=date(2027, 1, 4))
    GigWorkerExportUpload.objects.create(export=row, uploaded_at=timezone.now(), board_reference='ACK-9')
    name = row.file.name
    assert gig_export.expires_on(row) == date(2029, 1, 4)
    assert expire_gig_worker_exports(today=date(2029, 1, 3)) == []
    assert row.file.storage.exists(name)
    assert expire_gig_worker_exports(today=date(2029, 1, 4)) == ['2026-W53']
    row.refresh_from_db()
    assert row.file_deleted_at is not None and not row.file.name and not row.file.storage.exists(name)
    assert row.counts['rows'] == 1 and row.uploads.count() == 1
    assert AdminAuditLog.objects.filter(action=gig_export.EXPIRED_ACTION).count() == 1
    assert expire_gig_worker_exports(today=date(2029, 6, 1)) == []
    r = admin('super_admin', geo['GLOBAL']).get(f'{API}{row.pk}/download/')
    assert r.status_code == 410
    with pytest.raises(ValueError):
        gig_export.run(week, actor_label='test', rebuild=True, today=date(2029, 1, 4))


def test_retention_months_is_a_setting_and_month_ends_roll_over(geo, settings):
    driver(city=geo['IN-TG-HYD'])
    quarter = gig_export.parse_period('2026-Q4')
    row, _ = gig_export.run(quarter, actor_label='test', today=date(2027, 1, 1))
    assert gig_export.expires_on(row) == date(2029, 1, 1)
    settings.TELANGANA_EXPORT_RETENTION_MONTHS = '36'
    assert gig_export.expires_on(row) == date(2030, 1, 1)
    assert gig_export.expire(today=date(2029, 12, 31)) == []
    assert gig_export.expire(today=date(2030, 1, 1)) == ['2026-Q4']


@pytest.mark.parametrize('raw,months', [(0, 24), (-1, 24), ('abc', 24), ('', 24), (None, 24), ('36', 36), (36, 36)])
def test_retention_has_a_floor_and_survives_a_bad_value(settings, raw, months):
    settings.TELANGANA_EXPORT_RETENTION_MONTHS = raw
    assert gig_export.retention_months() == months


def test_a_zero_retention_deletes_nothing_early(geo, settings):
    driver(city=geo['IN-TG-HYD'])
    gig_export.run(gig_export.parse_period('2026-W53'), actor_label='test', today=date(2027, 1, 4))
    settings.TELANGANA_EXPORT_RETENTION_MONTHS = 0
    assert gig_export.expire(today=date(2027, 1, 5)) == []


def test_one_failing_delete_does_not_stop_the_others(geo, monkeypatch):
    driver(city=geo['IN-TG-HYD'])
    for label in ('2026-W52', '2026-W53'):
        gig_export.run(gig_export.parse_period(label), actor_label='test', today=date(2027, 1, 4))
    storage = GigWorkerExport._meta.get_field('file').storage
    first = GigWorkerExport.objects.get(period='2026-W52').file.name
    real = storage.delete
    monkeypatch.setattr(storage, 'delete', lambda name: (_ for _ in ()).throw(OSError('no')) if name == first
                        else real(name))
    assert gig_export.expire(today=date(2030, 1, 1)) == ['2026-W53']
    stuck = GigWorkerExport.objects.get(period='2026-W52')
    assert stuck.file_deleted_at is None and stuck.file.name == first
    monkeypatch.setattr(storage, 'delete', real)
    assert gig_export.expire(today=date(2030, 1, 1)) == ['2026-W52']


def test_a_submitted_file_is_not_rebuilt(geo):
    row = past_export()
    GigWorkerExportUpload.objects.create(export=row, uploaded_at=timezone.now(), board_reference='ACK-1')
    with pytest.raises(ValueError):
        gig_export.run(gig_export.parse_period(row.period), actor_label='test', rebuild=True)


def test_storage_without_encryption_is_refused(settings):
    from django.core.files.storage import FileSystemStorage
    from storages.backends.s3boto3 import S3Boto3Storage

    plain = S3Boto3Storage(bucket_name='b', access_key='k', secret_key='s')
    with pytest.raises(ImproperlyConfigured):
        gig_export.require_encrypted(plain, 'x.csv')
    settings.IS_PRODUCTION = True
    with pytest.raises(ImproperlyConfigured):
        gig_export.require_encrypted(FileSystemStorage(), 'x.csv')


def test_csv_reader_still_parses_the_file(geo):
    driver(city=geo['IN-TG-HYD'])
    content, _ = gig_export.build(current_period())
    assert list(csv.reader(io.StringIO(content.decode('utf-8-sig'))))[0] == list(gig_export.COLUMNS)


#: Each exported column -> the words the English notice must use for it; None = always empty, not collected.
NOTICE_WORDS = {
    'worker_ref': 'reference number', 'full_name': 'name', 'gender': 'gender', 'date_of_birth': 'date of birth',
    'mobile_number': 'mobile number', 'email': 'email', 'aadhaar_last4': 'last four digits of your aadhaar',
    'bank_ifsc': 'ifsc', 'bank_account_last4': 'bank account', 'operating_city': 'city',
    'operating_state': 'state', 'e_shram_uan': None, 'education': None, 'active_days': 'days',
    'active_hours': 'hours', 'onboarded_on': 'when you joined', 'engagement_status': 'status',
}


def test_the_english_notice_names_every_exported_column():
    assert set(NOTICE_WORDS) == set(gig_export.COLUMNS)
    text = ' '.join(gbn.notice('en')['paragraphs']).lower()
    for column, words in NOTICE_WORDS.items():
        if words is not None:
            assert words in text, column
    for words in ('platform-based gig workers', 'act, 2026', 'every week', 'every quarter', '24 months',
                  'not changed after it is sent'):
        assert words in text, words
    for lang in ('hi', 'te'):
        assert len(gbn.TEXTS[lang]['paragraphs']) == len(gbn.TEXTS['en']['paragraphs'])
        assert '{months}' in gbn.TEXTS[lang]['paragraphs'][3] and 'IFSC' in gbn.TEXTS[lang]['paragraphs'][1]
