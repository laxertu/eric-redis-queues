"""Calls cancelled half way, e.g. because a client left or the application is shutting down."""
import asyncio
import time
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from eric_sse.message import Message

from eric_redis_queues import RedisQueue, RedisStorage, logger
from tests.redis_fixture import HungRedis, REDIS_CONNECTION, RedisFixture, busy_redis, count_messages, pop_types


async def cancel(task: asyncio.Task, times: int = 1) -> None:
    """Returns when the task has ended."""
    for _ in range(times):
        task.cancel()
        await asyncio.sleep(0.02)
    await asyncio.wait([task])


class CancelledPopTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_the_message_it_was_taking_goes_back_to_its_place(self):
        for timeout in (0, 5):
            for times in (1, 2):
                with self.subTest(timeout=timeout, times=times):
                    queue = RedisQueue(REDIS_CONNECTION)
                    await queue.push(Message(msg_type='first'))
                    await queue.push(Message(msg_type='second'))
                    busy_redis()
                    popping = asyncio.create_task(queue.pop(timeout))
                    await asyncio.sleep(0.1)

                    await cancel(popping, times)

                    self.assertTrue(popping.cancelled())
                    self.assertEqual(['first', 'second'], await pop_types(queue))

    async def test_a_message_that_arrives_with_the_cancellation_is_delivered_once(self):
        queue = RedisQueue(REDIS_CONNECTION)
        for i in range(40):
            popping = asyncio.create_task(queue.pop(1))
            await asyncio.sleep(0.005)
            pushing = asyncio.create_task(queue.push(Message(msg_type='kept')))
            await asyncio.sleep(i * 0.00005)
            await cancel(popping)
            await pushing

            received = [] if popping.cancelled() else [popping.result().type]
            self.assertEqual(['kept'], received + await pop_types(queue))

    async def test_it_ends_soon_and_takes_no_later_message(self):
        queue = RedisQueue(REDIS_CONNECTION)
        popping = asyncio.create_task(queue.pop(60))
        await asyncio.sleep(0.1)
        start = time.monotonic()

        await cancel(popping)

        self.assertLess(time.monotonic() - start, 1.5)
        await queue.push(Message(msg_type='later'))
        await asyncio.sleep(0.1)
        self.assertEqual(1, count_messages(queue))

    async def test_a_message_that_can_not_be_put_back_is_logged(self):
        queue = RedisQueue(REDIS_CONNECTION)
        await queue.push(Message(msg_type='lost'))
        busy_redis()
        popping = asyncio.create_task(queue.pop())
        await asyncio.sleep(0.1)

        with patch('redis.asyncio.Redis.lpush', side_effect=OSError('broken')), self.assertLogs(logger, 'ERROR') as logs:
            await cancel(popping)

        self.assertIn(f'Message of queue {queue.queue_id} lost', logs.output[0])


class CancelledWriteTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_nothing_is_pushed_after_it_has_ended(self):
        queue = RedisQueue(REDIS_CONNECTION)
        message = Message(msg_type='test')
        for push in (lambda: queue.push(message), lambda: RedisQueue.push_to_many([(queue, message)])):
            free_at = busy_redis()
            pushing = asyncio.create_task(push())
            await asyncio.sleep(0.1)

            await cancel(pushing)

            self.assertTrue(pushing.cancelled())
            self.assertGreaterEqual(time.monotonic(), free_at)  # It has waited for Redis
            self.assertEqual(['test'], await pop_types(queue))

    async def test_nothing_is_stored_after_it_has_ended(self):
        storage = RedisStorage(REDIS_CONNECTION)
        await storage.fetch_by_prefix('')
        for write in (lambda: storage.upsert('key', 'late'), lambda: storage.upsert_many({'key': 'late'})):
            free_at = busy_redis()
            writing = asyncio.create_task(write())
            await asyncio.sleep(0.1)

            await cancel(writing)

            self.assertTrue(writing.cancelled())
            self.assertGreaterEqual(time.monotonic(), free_at)  # It has waited for Redis
            self.assertEqual(['late'], await storage.fetch_by_prefix(''))
            await storage.delete('key')

    async def test_later_pushes_are_not_affected(self):
        for i in range(30):
            pushing = asyncio.create_task(RedisQueue(REDIS_CONNECTION).push(Message(msg_type='cancelled')))
            await asyncio.sleep(i * 0.00005)
            await cancel(pushing)
        queue = RedisQueue(REDIS_CONNECTION)

        await asyncio.gather(*[queue.push(Message(msg_type='test')) for _ in range(60)])

        self.assertEqual(['test'] * 60, await pop_types(queue))


class ShutdownTestCase(RedisFixture, TestCase):
    """asyncio.run cancels all the tasks when it ends, also those that finish() waits for."""

    def test_a_waiting_pop_takes_no_later_message(self):
        queue = RedisQueue(REDIS_CONNECTION)

        async def leave_a_pop_waiting(cancelled: bool):
            popping = asyncio.create_task(queue.pop(60))
            await asyncio.sleep(0.1)
            if cancelled:  # Already ending when the application shuts down
                popping.cancel()
                await asyncio.sleep(0.01)

        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                start = time.monotonic()
                asyncio.run(leave_a_pop_waiting(cancelled))
                self.assertLess(time.monotonic() - start, 0.9)  # It doesn't start to wait again

                asyncio.run(queue.push(Message(msg_type='later')))

                self.assertEqual(['later'], asyncio.run(pop_types(queue)))

    def test_a_message_being_put_back_is_not_lost(self):
        queue = RedisQueue(REDIS_CONNECTION)
        put_back = RedisQueue._RedisQueue__put_back

        async def shut_down_while_putting_back():
            putting_back = asyncio.Event()

            async def slow_put_back(self, popped):
                putting_back.set()
                await asyncio.sleep(0.1)
                await put_back(self, popped)

            with patch.object(RedisQueue, '_RedisQueue__put_back', slow_put_back):
                await queue.push(Message(msg_type='kept'))
                busy_redis()
                popping = asyncio.create_task(queue.pop(5))
                await asyncio.sleep(0.05)
                popping.cancel()
                await asyncio.wait_for(putting_back.wait(), 2)

        asyncio.run(shut_down_while_putting_back())

        self.assertEqual(['kept'], asyncio.run(pop_types(queue)))

    def test_a_push_is_sent_only_once(self):
        message = Message(msg_type='test')
        for push in (lambda queue: queue.push(message), lambda queue: RedisQueue.push_to_many([(queue, message)])):
            with HungRedis() as redis:
                async def leave_a_push_running():
                    asyncio.create_task(push(RedisQueue(redis.connection)))
                    await asyncio.sleep(0.2)

                with self.assertLogs(logger, 'WARNING') as logs:
                    asyncio.run(leave_a_push_running())

                self.assertEqual(1, redis.received.count(b'RPUSH'))
                self.assertIn('may have been delivered or not', logs.output[0])
