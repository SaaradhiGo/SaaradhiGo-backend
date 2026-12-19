"""The location pump stops on every consumer exit, not only via disconnect()."""
import asyncio

import pytest

from servers.consumers import LocationBroadcastMixin


class _Base:
    """Stands in for AsyncConsumer.__call__: runs until cancelled or it raises."""

    def __init__(self, fail=False):
        self.fail = fail
        self.started = asyncio.Event()

    async def __call__(self, scope, receive, send):
        await self._start_location_pump()
        self.started.set()
        if self.fail:
            raise RuntimeError('dispatch blew up')
        await asyncio.Event().wait()

    async def send(self, text_data=None):
        pass


class _Consumer(LocationBroadcastMixin, _Base):
    pass


def _pending_pumps():
    return [t for t in asyncio.all_tasks()
            if not t.done() and '_location_pump' in repr(t.get_coro())]


def test_a_cancelled_application_task_stops_the_pump():
    async def run():
        consumer = _Consumer()
        app = asyncio.create_task(consumer({}, None, None))
        await consumer.started.wait()
        pump = consumer._location_pump_task
        assert pump is not None and not pump.done()
        app.cancel()
        with pytest.raises(asyncio.CancelledError):
            await app
        assert consumer._location_pump_task is None
        assert pump.done()
        assert _pending_pumps() == []

    asyncio.run(run())


def test_a_dispatch_error_stops_the_pump():
    async def run():
        consumer = _Consumer(fail=True)
        with pytest.raises(RuntimeError):
            await consumer({}, None, None)
        assert consumer._location_pump_task is None
        assert _pending_pumps() == []

    asyncio.run(run())


def test_stopping_twice_is_a_no_op():
    async def run():
        consumer = _Consumer()
        app = asyncio.create_task(consumer({}, None, None))
        await consumer.started.wait()
        await consumer._stop_location_pump()
        await consumer._stop_location_pump()
        app.cancel()
        with pytest.raises(asyncio.CancelledError):
            await app
        assert consumer._location_pump_task is None

    asyncio.run(run())
