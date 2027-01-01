"""Pops that wait for a message."""
import asyncio
import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from eric_sse.exception import NoMessagesException
from eric_sse.message import Message

from eric_redis_queues import RedisQueue, RedisStorage
from tests.redis_fixture import REDIS_CONNECTION, RedisFixture


class WaitsTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_many_queues_wait_at_once_while_others_push_and_store(self):
        queues = [RedisQueue(REDIS_CONNECTION) for _ in range(200)]
        waits = [asyncio.create_task(queue.pop(20)) for queue in queues]
        await asyncio.sleep(0.5)  # All of them are waiting, with more connections than other calls can use

        start = time.monotonic()
        await queues[-1].push(Message(msg_type=queues[-1].queue_id))
        await waits[-1]
        self.assertLess(time.monotonic() - start, 0.5)  # Waits don't take turns

        await asyncio.gather(
            *[queue.push(Message(msg_type=queue.queue_id)) for queue in queues[:-1]],
            *[RedisStorage(REDIS_CONNECTION).upsert(queue.queue_id, 'value') for queue in queues],
        )
        received = await asyncio.gather(*waits)
        self.assertEqual([queue.queue_id for queue in queues], [message.type for message in received])

    async def test_waits_on_the_same_queue_share_its_messages(self):
        queue = RedisQueue(REDIS_CONNECTION)
        other = RedisQueue(REDIS_CONNECTION, queue_id=queue.queue_id)
        waits = [asyncio.create_task(queue.pop(2)), asyncio.create_task(other.pop(2))]
        await asyncio.sleep(0.05)

        await queue.push(Message(msg_type='first'))
        await queue.push(Message(msg_type='second'))

        self.assertCountEqual(['first', 'second'], [message.type for message in await asyncio.gather(*waits)])

    async def test_waits_end_at_their_timeout(self):
        for timeout in (0.0001, 0.1, 1.2):  # The last one takes more than one call to Redis
            with self.subTest(timeout):
                start = time.monotonic()

                with self.assertRaises(NoMessagesException):
                    await RedisQueue(REDIS_CONNECTION).pop(timeout)

                self.assertGreaterEqual(time.monotonic() - start, timeout)
                self.assertLess(time.monotonic() - start, timeout + 0.5)

    @patch('eric_redis_queues.TIMEOUT_SECONDS', 0.3)
    @patch('eric_redis_queues.WAIT_SLICE_SECONDS', 0.5)
    async def test_waits_can_last_longer_than_the_time_given_to_redis_to_answer(self):
        queue = RedisQueue(REDIS_CONNECTION)
        waiting = asyncio.create_task(queue.pop(10))
        await asyncio.sleep(1.2)

        await queue.push(Message(msg_type='late'))

        self.assertEqual('late', (await waiting).type)
