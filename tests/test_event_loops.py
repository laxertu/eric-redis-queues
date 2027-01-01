"""Clients belong to one event loop: each one needs its own, closed with it."""
import asyncio
import gc
import warnings
import weakref
from unittest import TestCase

from eric_sse.message import Message

from eric_redis_queues import RedisQueue, RedisStorage, _shared_client
from tests.redis_fixture import REDIS_CONNECTION, RedisFixture, count_connections


class EventLoopsTestCase(RedisFixture, TestCase):

    def test_the_same_objects_work_in_several_event_loops_and_leave_no_connections(self):
        queue, storage = RedisQueue(REDIS_CONNECTION), RedisStorage(REDIS_CONNECTION)
        before = count_connections()

        async def use(i: int):
            await storage.upsert(f'key {i}', i)
            await queue.push(Message(msg_type='test', msg_payload=i))
            self.assertEqual(i, (await queue.pop(1)).payload)
            self.assertGreater(count_connections(), before)

        with warnings.catch_warnings(record=True) as unclosed:
            warnings.simplefilter('always', ResourceWarning)
            for i in range(3):
                asyncio.run(use(i))
                gc.collect()
                self.assertEqual(before, count_connections())

        self.assertEqual([], [str(warning.message) for warning in unclosed])
        self.assertEqual([0, 1, 2], asyncio.run(storage.fetch_by_prefix('')))

    def test_event_loops_closed_without_a_shutdown_are_forgotten(self):
        async def get_client():
            await _shared_client(REDIS_CONNECTION)

        loop = asyncio.new_event_loop()
        loop.run_until_complete(get_client())
        loop.close()
        closed = weakref.ref(loop)
        del loop

        asyncio.run(get_client())

        gc.collect()
        self.assertIsNone(closed())
