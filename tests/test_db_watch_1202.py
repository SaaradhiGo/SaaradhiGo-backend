"""2 Dec review: an alert at 80% of the Postgres connection cap, naming who holds them, that clears
itself; connections are not kept between requests by default; each process names itself."""
import pytest
from django.conf import settings

from servers.command_centre.models import DB_CONNECTIONS_HIGH, PLATFORM_ALERT_KINDS, OperatorAlert
from servers.platform_ops import db_watch

pytestmark = pytest.mark.django_db


def _open():
    return OperatorAlert.objects.filter(kind=DB_CONNECTIONS_HIGH, acknowledged_at__isnull=True)


def test_alert_at_80_percent_escalates_and_clears():
    assert db_watch.check(lambda: (39, 50, {'backend:web': 37, 'celery:worker+beat': 2}))['alert'] is False
    assert not _open().exists()

    assert db_watch.check(lambda: (40, 50, {'backend:web': 38, 'celery:worker+beat': 2}))['alert'] is True
    alert = _open().get()
    assert alert.severity == 'warning'
    assert alert.title.startswith('Database connections at 40 of 50 (80%): backend:web 38')
    assert alert.payload['holders']['backend:web'] == 38
    assert DB_CONNECTIONS_HIGH in PLATFORM_ALERT_KINDS  # Engineering (Super Admin) and Sentry

    db_watch.check(lambda: (48, 50, {'backend:web': 46, 'other': 2}))
    assert _open().get().severity == 'critical'  # the same row, worse

    db_watch.check(lambda: (3, 50, {'backend:web': 1}))
    assert not _open().exists()


def test_the_real_count_reads_postgres_or_is_skipped():
    from django.db import connection

    if connection.vendor != 'postgresql':
        pytest.skip('pg_stat_activity is Postgres only')
    used, cap, holders = db_watch.usage()
    assert cap > 0 and used >= 1 and sum(holders.values()) == used


def test_the_minute_batch_runs_the_check():
    assert 'platform_ops.db_connections_check' in settings.CELERY_MINUTE_BATCH


def test_client_names(monkeypatch):
    from base import settings as s

    monkeypatch.setenv('RAILWAY_SERVICE_NAME', 'backend')
    monkeypatch.setattr(s.sys, 'argv', ['uvicorn', 'base.asgi:application'])
    assert s._db_client_name() == 'backend:web'
    monkeypatch.setenv('RAILWAY_SERVICE_NAME', 'celery')
    monkeypatch.setattr(s.sys, 'argv', ['celery', '-A', 'base', 'worker', '-B'])
    assert s._db_client_name() == 'celery:worker+beat'


def test_connections_are_not_kept_by_default():
    import re
    from pathlib import Path

    src = Path(settings.BASE_DIR, 'base', 'settings.py').read_text(encoding='utf-8')
    assert re.search(r"'CONN_MAX_AGE': int\(os.environ.get\('DB_CONN_MAX_AGE', '0'\)\)", src)
    assert "'CONN_HEALTH_CHECKS': True" in src
