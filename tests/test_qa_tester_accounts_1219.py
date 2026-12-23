"""qa_tester_accounts: QA-only, create-only Play tester accounts; drivers ready to go online; nothing sensitive printed."""
from io import StringIO
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import FileField
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from conftest import seed_admin_access
from servers.auth_user.models import TestAccount
from servers.driver import requirements
from servers.driver.models import Driver, DriverDocumentReview, Vehicle
from servers.rider.models import Rider
from test_seed_never_modifies_accounts import violations

User = get_user_model()
pytestmark = pytest.mark.django_db
ROWS = [('rider', 'IN', '+919999000091', '100091'), ('driver', 'IN', '+919999000092', '100092'),
        ('rider', 'US', '+12085550191', '100191'), ('driver', 'US', '+12085550192', '100192')]
LOGINS = ','.join(f'{r}:{c}:{p}' for r, c, p, _ in ROWS)


@pytest.fixture
def qa(settings, monkeypatch, tmp_path):
    settings.IS_PRODUCTION = False
    settings.ENVIRONMENT = 'qa'
    settings.TEST_PHONE_NUMBERS = {p: code for _, _, p, code in ROWS}
    settings.QA_TESTER_LOGINS = LOGINS
    for model in (User, Driver, Vehicle):
        for field in model._meta.fields:
            if isinstance(field, FileField):
                monkeypatch.setattr(field, 'storage', FileSystemStorage(location=str(tmp_path)))
    seed_admin_access()


def run():
    out = StringIO()
    call_command('qa_tester_accounts', stdout=out)
    return out.getvalue()


def snapshot():
    return (list(User.objects.order_by('id').values()), list(Driver.objects.order_by('id').values()),
            list(Vehicle.objects.order_by('id').values()), DriverDocumentReview.objects.count(),
            Rider.objects.count(), TestAccount.objects.count())


@pytest.mark.parametrize('env,prod', [('development', False), ('production', True), ('qa', True)])
def test_refuses_outside_qa(qa, settings, env, prod):
    settings.ENVIRONMENT, settings.IS_PRODUCTION = env, prod
    with pytest.raises(CommandError):
        run()
    assert not User.objects.filter(email__startswith='tester.').exists()


def test_refuses_a_phone_not_in_test_phone_numbers(qa, settings):
    settings.TEST_PHONE_NUMBERS = {p: code for _, _, p, code in ROWS[:3]}
    with pytest.raises(CommandError) as err:
        run()
    assert '[4]' in str(err.value) and ROWS[3][2] not in str(err.value)
    assert not User.objects.filter(email__startswith='tester.').exists()


def test_creates_four_then_a_second_run_changes_nothing(qa):
    out = run()
    assert 'qa_tester_accounts: created=4 exists=0 refused=0' in out
    riders = Rider.objects.filter(user_id__email__startswith='tester.rider').select_related('home_city', 'user_id')
    assert {r.home_city.code for r in riders} == {'IN-TG-HYD', 'US-ID-TV'}
    assert all(not r.user_id.has_usable_password() for r in riders)
    assert TestAccount.objects.count() == 4
    before = snapshot()
    out = run()
    assert 'qa_tester_accounts: created=0 exists=4 refused=0' in out
    assert snapshot() == before


@pytest.mark.parametrize('country,vtype,city', [('IN', 'hatchback', 'IN-TG-HYD'), ('US', 'standard', 'US-ID-TV')])
def test_drivers_have_no_blocking_requirements(qa, country, vtype, city):
    out = run()
    phone = next(p for r, c, p, _ in ROWS if r == 'driver' and c == country)
    driver = Driver.objects.select_related('active_vehicle__vehicle_type_id', 'home_city').get(
        user_id__phone_number=phone)
    assert driver.approved and driver.doc_status == 'approved' and driver.home_city.code == city
    v = driver.active_vehicle
    assert (v.status, v.approval_status, v.vehicle_type_id.type) == ('active', 'approved', vtype)
    assert requirements.checklist(driver)['blocking'] == []
    assert f'account {driver.user_id_id} role=driver country={country} created approved=true blocking=0' in out
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(driver.user_id)}')
    res = client.get('/api/v1/driver/requirements/')
    assert res.status_code == 200, res.content
    assert res.json()['data']['checklist']['blocking'] == []
    from servers.driver.qa_eligibility import requirements_unmet
    assert requirements_unmet(driver) == []


def test_output_holds_no_phone_code_email_or_name(qa):
    out = run() + run()
    for _, _, phone, code in ROWS:
        assert phone not in out and phone[1:] not in out and code not in out
    assert '@' not in out and 'saaradhigo.test' not in out
    for user in User.objects.filter(email__startswith='tester.'):
        assert user.full_name not in out


def test_a_phone_owned_by_someone_else_is_refused_and_left_alone(qa):
    stranger = User.objects.create_user(phone_number=ROWS[0][2], username='stranger', role='rider',
                                        email='someone@example.test', full_name='Real Person')
    before = list(User.objects.filter(pk=stranger.pk).values())
    with pytest.raises(CommandError):
        out = StringIO()
        call_command('qa_tester_accounts', stdout=out)
    assert f'account {stranger.id} role=rider country=IN refused' in out.getvalue()
    assert 'created=3 exists=0 refused=1' in out.getvalue()
    assert list(User.objects.filter(pk=stranger.pk).values()) == before


def test_writes_accounts_only_through_the_create_only_helper():
    path = Path(__file__).resolve().parent.parent / 'servers/auth_user/management/commands/qa_tester_accounts.py'
    assert violations(path.read_text(encoding='utf-8'), str(path)) == []


def test_qa_drivers_nearby_never_uses_a_tester_driver(qa):
    from servers.redis_client import redis_client

    assert redis_client is not None and redis_client.ping()
    redis_client.delete('qa:drivers_nearby:placed')
    run()
    testers = set(Driver.objects.filter(user_id__email__startswith='tester.').values_list('id', flat=True))
    out = StringIO()
    call_command('qa_drivers_nearby', lat=17.4435, lng=78.3772, minutes=1, stdout=out)
    assert 'placed auto=0, mini=0, sedan=0' in out.getvalue()
    assert not testers & {int(i) for i in redis_client.smembers('qa:drivers_nearby:placed') or []}
    call_command('qa_drivers_nearby', clear=True, stdout=StringIO())


def _check():
    out = StringIO()
    call_command('qa_tester_accounts', check=True, stdout=out)
    return out.getvalue()


def test_check_writes_nothing_and_needs_no_fixed_codes_yet(qa, settings):
    # The script runs --check BEFORE the codes are in TEST_PHONE_NUMBERS: it must not require them.
    settings.TEST_PHONE_NUMBERS = {'+919999000001': '100001'}
    before = snapshot()
    assert 'qa_tester_accounts: check entries=4 taken=0' in _check()
    assert snapshot() == before


def test_check_refuses_a_phone_owned_by_someone_else(qa):
    stranger = User.objects.create_user(phone_number=ROWS[2][2], username='stranger', role='rider',
                                        email='someone@example.test', full_name='Real Person')
    out = StringIO()
    with pytest.raises(CommandError):
        call_command('qa_tester_accounts', check=True, stdout=out)
    text = out.getvalue()
    assert f'account {stranger.id} role=rider country=US refused' in text and 'taken=1' in text
    assert ROWS[2][2] not in text and 'example.test' not in text
    assert not User.objects.filter(email__startswith='tester.').exists()


def test_check_passes_for_our_own_existing_accounts(qa):
    run()
    assert 'taken=0' in _check()


def test_entries_split_by_line_breaks_are_all_read(qa, settings):
    settings.QA_TESTER_LOGINS = LOGINS.replace(',', ',\n')
    assert 'qa_tester_accounts: created=4 exists=0 refused=0' in run()
