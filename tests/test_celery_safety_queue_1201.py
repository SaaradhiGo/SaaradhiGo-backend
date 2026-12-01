"""1 Dec (owner): SOS and safety escalation on their own queue, read before routine work; the
routine per-minute tasks in one run. base/settings.py explains the priority choice."""
from unittest import mock

import pytest
from celery import current_app
from django.conf import settings


def _route(name):
    return current_app.amqp.router.route({}, name)


@pytest.mark.parametrize('name', ['sos.dispatch_sos', 'safety.escalation_sweep'])
def test_safety_tasks_go_to_the_safety_queue_at_top_priority(name):
    route = _route(name)
    assert route['queue'].name == 'safety'
    assert route['priority'] == 0


def test_routine_tasks_stay_on_the_default_queue_below_safety():
    route = _route('notifications.dispatch_queued')
    assert route['queue'].name == 'celery'
    assert settings.CELERY_TASK_DEFAULT_PRIORITY > settings.SAFETY_TASK_OPTIONS['priority']


def test_the_worker_consumes_both_queues_without_a_q_flag():
    assert {q.name for q in settings.CELERY_TASK_QUEUES} == {'safety', 'celery'}


def test_redis_reads_every_priority_0_list_before_any_routine_list():
    """The ordering the safety guarantee rests on (kombu Redis _brpop_start): keys are built
    priority level by priority level, so priority 0 of every queue comes first."""
    from kombu.transport.redis import Channel

    ch = Channel.__new__(Channel)
    ch.priority_steps = [0, 3, 6, 9]
    ch.sep = '\x06\x16'
    keys = [ch._q_for_pri(q, pri) for pri in ch.priority_steps for q in ['celery', 'safety']]
    routine = ch._q_for_pri('celery', settings.CELERY_TASK_DEFAULT_PRIORITY)
    assert keys.index('safety') < keys.index(routine)


def test_the_minute_batch_is_on_beat_and_replaces_its_members():
    current_app.loader.import_default_modules()   # as the worker does at start
    beat = {e['task']: e for e in settings.CELERY_BEAT_SCHEDULE.values()}
    assert beat['platform_ops.minute_batch']['schedule'] == 60.0
    for name in settings.CELERY_MINUTE_BATCH:
        assert name in current_app.tasks
        assert name not in beat, f'{name} would run twice a minute'
    assert 'safety.escalation_sweep' in beat and 'safety.escalation_sweep' not in settings.CELERY_MINUTE_BATCH


def test_one_member_failing_does_not_skip_the_rest():
    from servers.platform_ops.tasks import minute_batch

    ran = []
    first, *rest = settings.CELERY_MINUTE_BATCH

    def fake(name):
        def run():
            ran.append(name)
            if name == first:
                raise RuntimeError('boom')
        return run

    fakes = {n: fake(n) for n in settings.CELERY_MINUTE_BATCH}
    with mock.patch.dict(current_app.tasks, fakes):
        out = minute_batch()
    assert ran == list(settings.CELERY_MINUTE_BATCH)
    assert out[first] == 'failed' and all(out[n] == 'ok' for n in rest)


def test_each_queue_has_its_own_routing_key():
    """A bare Queue('safety') binds with the default key 'celery': every routine message is then
    delivered to both queues and runs twice (QA 1 Dec)."""
    keys = [q.routing_key for q in settings.CELERY_TASK_QUEUES]
    assert keys == [q.name for q in settings.CELERY_TASK_QUEUES]
    for name in ('sos.dispatch_sos', 'notifications.dispatch_queued'):
        route = _route(name)
        assert route['queue'].routing_key == route['queue'].name
