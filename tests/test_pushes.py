"""Pushes: many at once, async, and what happens when Redis fails or stops answering."""
import asyncio
import socket
import threading
import time
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from eric_sse.exception import RepositoryError
from eric_sse.message import Message
from eric_sse.prefabs import SSEChannel

from eric_redis_queues import RedisConnection, RedisQueue, RedisStorage
from eric_redis_queues.repository import redis_channel_repository_builder
from tests.redis_fixture import REDIS_CLIENT, REDIS_CONNECTION, RedisFixture, count_connections


class HungRedis:
    """Accepts connections and reads commands, but only answers the ones that redis-py sends to connect."""

    def __enter__(self):
        self.received = b''
        self.__sockets = []
        self.__server = socket.create_server(('127.0.0.1', 0))
        threading.Thread(target=self.__accept, daemon=True).start()
        self.connection = RedisConnection(port=self.__server.getsockname()[1])
        return self

    def __accept(self):
        while True:
            try:
                client, _ = self.__server.accept()
            except OSError:
                return
            self.__sockets.append(client)
            threading.Thread(target=self.__read, args=(client,), daemon=True).start()

    def __read(self, client):
        try:
            while data := client.recv(65536):
                self.received += data
                client.sendall(b'+OK\r\n' * data.count(b'SETINFO'))
        except OSError:
            pass

    def __exit__(self, *_):
        for s in (self.__server, *self.__sockets):
            s.close()


def types(queue: RedisQueue) -> list[str]:
    return [queue.pop().type for _ in range(REDIS_CLIENT.llen(queue._key))]


class PushToManyTestCase(RedisFixture, TestCase):

    def test_a_broadcast_is_one_round_trip(self):
        channel = redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION).build().create({})
        connections = [channel.add_connection() for _ in range(20)]

        with patch('redis.client.Pipeline.execute', autospec=True, return_value=[1] * 20) as execute:
            channel.broadcast(Message(msg_type='test'))
        channel.broadcast(Message(msg_type='test'))

        self.assertEqual(1, execute.call_count)
        self.assertEqual([['test']] * 20, [types(connection.queue) for connection in connections])

    def test_a_push_that_fails_does_not_stop_the_others(self):
        broken, unreachable, unpicklable, healthy = [RedisQueue(REDIS_CONNECTION) for _ in range(4)]
        REDIS_CLIENT.set(broken._key, 'not a list')
        with socket.create_server(('127.0.0.1', 0)) as closed:
            port = closed.getsockname()[1]
        unreachable = RedisQueue(RedisConnection(port=port))
        message = Message(msg_type='test')

        errors = RedisQueue.push_to_many([
            (broken, message), (unreachable, message),
            (unpicklable, Message(msg_type='test', msg_payload=lambda: None)), (healthy, message)
        ])

        self.assertEqual([RepositoryError] * 3 + [type(None)], [type(error) for error in errors])
        self.assertEqual(['test'], types(healthy))


class PushAsyncTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_more_pushes_than_connections_are_all_delivered(self):
        queues = [RedisQueue(REDIS_CONNECTION) for _ in range(300)]
        before = count_connections()

        await asyncio.gather(*[queue.push_async(Message(msg_type='test')) for queue in queues])

        self.assertLessEqual(count_connections() - before, 50)
        self.assertEqual([['test']] * 300, [types(queue) for queue in queues])

    async def test_cancelled_pushes_do_not_break_the_next_ones(self):
        for i in range(30):
            pushing = asyncio.create_task(RedisQueue(REDIS_CONNECTION).push_async(Message(msg_type='cancelled')))
            await asyncio.sleep(i * 0.00005)
            pushing.cancel()
            await asyncio.gather(pushing, return_exceptions=True)
        queue = RedisQueue(REDIS_CONNECTION)

        await asyncio.gather(*[queue.push_async(Message(msg_type='test')) for _ in range(60)])

        self.assertEqual(['test'] * 60, types(queue))


@patch('eric_redis_queues.TIMEOUT_SECONDS', 0.3)
class HungRedisTestCase(IsolatedAsyncioTestCase):

    async def test_pushes_fail_after_the_timeout_and_are_sent_only_once(self):
        # A push without answer may have been delivered: sending it again could deliver it twice
        message = Message(msg_type='test')
        for name, push in {
            'push': lambda queue: asyncio.to_thread(queue.push, message),
            'push_async': lambda queue: queue.push_async(message),
            'push_to_many': lambda queue: asyncio.to_thread(RedisQueue.push_to_many, [(queue, message)]),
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
        }.items():
            with self.subTest(name), HungRedis() as redis:
                start = time.monotonic()

                with self.assertRaises(RepositoryError):
                    await asyncio.to_thread(call, redis.connection)

                self.assertLess(time.monotonic() - start, 1.5)


@patch('eric_redis_queues.TIMEOUT_SECONDS', 0.3)
class LongWaitsTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_waiting_for_messages_can_last_longer_than_the_timeout(self):
        # Equal to the usual connection, but not to its shared clients
        queue = RedisQueue(RedisConnection('localhost', REDIS_CONNECTION.port, REDIS_CONNECTION.db))
        for wait in (lambda: asyncio.to_thread(queue.pop, 2), lambda: queue.wait_pop(2)):
            waiting = asyncio.ensure_future(wait())
            await asyncio.sleep(0.8)
            RedisQueue(REDIS_CONNECTION, queue_id=queue.queue_id).push(Message(msg_type='late'))

            self.assertEqual('late', (await waiting).type)
