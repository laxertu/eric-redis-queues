"""Pushes: many at once, and what happens when Redis fails or stops answering."""
import asyncio
import socket
import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from eric_sse.exception import RepositoryError
from eric_sse.message import Message
from eric_sse.prefabs import SSEChannel

from eric_redis_queues import RedisConnection, RedisQueue, RedisStorage
from eric_redis_queues.repository import redis_channel_repository_builder
from tests.redis_fixture import ClosedClients, HungRedis, REDIS_CLIENT, REDIS_CONNECTION, RedisFixture, count_connections, \
    pop_types, round_trips


class PushToManyTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_a_broadcast_is_one_round_trip(self):
        channel = redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION).build().create({})
        connections = [channel.add_connection() for _ in range(20)]
        await channel.broadcast(Message(msg_type='first'))  # Opens the connection

        with round_trips() as sent:
            await channel.broadcast(Message(msg_type='second'))

        self.assertEqual(1, len(sent))
        self.assertEqual([['first', 'second']] * 20, [await pop_types(connection.queue) for connection in connections])

    async def test_a_push_that_fails_does_not_stop_the_others(self):
        broken, unpicklable, healthy = [RedisQueue(REDIS_CONNECTION) for _ in range(3)]
        REDIS_CLIENT.set(broken._key, 'not a list')
        with socket.create_server(('127.0.0.1', 0)) as closed:
            port = closed.getsockname()[1]
        unreachable = RedisQueue(RedisConnection(port=port))
        message = Message(msg_type='test')

        errors = await RedisQueue.push_to_many([
            (broken, message), (unreachable, message),
            (unpicklable, Message(msg_type='test', msg_payload=lambda: None)), (healthy, message)
        ])

        self.assertEqual([RepositoryError] * 3 + [type(None)], [type(error) for error in errors])
        self.assertEqual(['test'], await pop_types(healthy))


class ConcurrentPushesTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_more_pushes_than_connections_are_all_delivered(self):
        queues = [RedisQueue(REDIS_CONNECTION) for _ in range(300)]
        before = count_connections()

        await asyncio.gather(*[queue.push(Message(msg_type='test')) for queue in queues])

        self.assertLessEqual(count_connections() - before, 50)
        self.assertEqual([['test']] * 300, [await pop_types(queue) for queue in queues])


@patch('eric_redis_queues.TIMEOUT_SECONDS', 0.3)
@patch('eric_redis_queues.WAIT_SLICE_SECONDS', 0.3)
class HungRedisTestCase(ClosedClients, IsolatedAsyncioTestCase):

    async def test_pushes_fail_after_the_timeout_and_are_sent_only_once(self):
        # A push without answer may have been delivered: sending it again could deliver it twice
        message = Message(msg_type='test')
        for name, push in {
            'push': lambda queue: queue.push(message),
            'push_to_many': lambda queue: RedisQueue.push_to_many([(queue, message)]),
        }.items():
            with self.subTest(name), HungRedis() as redis:
                start = time.monotonic()

                result, = await asyncio.gather(push(RedisQueue(redis.connection)), return_exceptions=True)

                self.assertIsInstance(result[0] if isinstance(result, list) else result, RepositoryError)
                self.assertLess(time.monotonic() - start, 1.5)
                self.assertEqual(1, redis.received.count(b'RPUSH'))

    async def test_storages_and_pops_fail_after_the_timeout(self):
        for name, call in {
            'fetch_one': lambda connection: RedisStorage(connection).fetch_one('key'),
            'upsert': lambda connection: RedisStorage(connection).upsert('key', 'value'),
            'fetch_by_prefix': lambda connection: RedisStorage(connection).fetch_by_prefix(''),
            'pop': lambda connection: RedisQueue(connection).pop(),
            'pop that waits': lambda connection: RedisQueue(connection).pop(60),
        }.items():
            with self.subTest(name), HungRedis() as redis:
                start = time.monotonic()

                with self.assertRaises(RepositoryError):
                    await call(redis.connection)

                self.assertLess(time.monotonic() - start, 1.5)
