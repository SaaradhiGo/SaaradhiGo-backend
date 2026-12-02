from celery import shared_task


@shared_task(name='platform_ops.integrity_scan', max_retries=0)
def integrity_scan():
    """Daily data integrity check (10 Nov); raises a console alert on findings, fixes nothing."""
    from .integrity import scan

    result = scan(fix=False)
    return {'found': result['total_found']}


@shared_task(name='platform_ops.scheduler_heartbeat', max_retries=0)
def scheduler_heartbeat():
    """Every five minutes: stamp that beat and a worker are alive, and clear a stale alert.
    Idempotent: it only overwrites one timestamp."""
    from . import scheduler_watch

    scheduler_watch.beat()
    return {'scheduler': scheduler_watch.check()}


@shared_task(name='platform_ops.db_connections_check', max_retries=0)
def db_connections_check():
    """Every minute (in the batch): alert at 80% of the Postgres connection cap."""
    from . import db_watch

    return db_watch.check()


@shared_task(name='platform_ops.minute_batch', max_retries=0)
def minute_batch():
    """Every minute: the routine per-minute tasks (settings.CELERY_MINUTE_BATCH) in one run.

    Each runs in this process, in order, and is guarded: one raising is logged and the rest still
    run. Every member is idempotent and a sweep that converges, so a missed minute is caught up
    by the next one."""
    import logging

    from celery import current_app
    from django.conf import settings

    log = logging.getLogger(__name__)
    out = {}
    for name in settings.CELERY_MINUTE_BATCH:
        try:
            current_app.tasks[name]()
            out[name] = 'ok'
        except Exception:  # noqa: BLE001
            log.exception('minute_batch: %s failed', name)
            out[name] = 'failed'
    return out
