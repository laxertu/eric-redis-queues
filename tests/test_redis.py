"""Redis specific behaviours, not covered by eric-sse contracts."""
import pickle
from unittest import IsolatedAsyncioTestCase

from eric_sse.exception import ItemNotFound, NoMessagesException
from eric_sse.message import Message
from eric_sse.prefabs import SSEChannel

from eric_redis_queues import RedisQueue, RedisStorage
from eric_redis_queues.repository import RedisQueueRepository, redis_channel_repository_builder
from tests.redis_fixture import REDIS_CLIENT, REDIS_CONNECTION, RedisFixture, count_connections, count_messages, round_trips


class RedisQueueTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_queues_with_the_same_id_share_messages(self):
        producer = RedisQueue(REDIS_CONNECTION)
        consumer = RedisQueue(REDIS_CONNECTION, queue_id=producer.queue_id)

        await producer.push(Message(msg_type='test'))

        self.assertEqual('test', (await consumer.pop()).type)

    async def test_unpickled_queue_keeps_its_identity_and_messages(self):
        queue = RedisQueue(REDIS_CONNECTION)
        await queue.push(Message(msg_type='test'))

        unpickled = pickle.loads(pickle.dumps(queue))

        self.assertEqual((queue.queue_id, queue.redis_connection), (unpickled.queue_id, unpickled.redis_connection))
        self.assertEqual('test', (await unpickled.pop()).type)

    async def test_queues_with_the_same_connection_share_connections(self):
        before = count_connections()

        for _ in range(20):
            await RedisQueue(REDIS_CONNECTION).push(Message(msg_type='test'))

        self.assertEqual(1, count_connections() - before)

    async def test_purge_deletes_messages(self):
        queue = RedisQueue(REDIS_CONNECTION)
        await queue.push(Message(msg_type='test'))

        await queue.purge()

        with self.assertRaises(NoMessagesException):
            await queue.pop()


class RedisStorageTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_prefix_glob_characters_are_matched_literally(self):
        storage = RedisStorage(REDIS_CONNECTION)
        await storage.upsert('a*:1', 'star')
        await storage.upsert('ab:1', 'other')
        await storage.upsert('a?[]\\:1', 'specials')

        self.assertEqual(['star'], await storage.fetch_by_prefix('a*'))
        self.assertEqual(['specials'], await storage.fetch_by_prefix('a?[]\\'))

    async def test_missing_key_is_not_found_and_deletion_is_idempotent(self):
        storage = RedisStorage(REDIS_CONNECTION)

        with self.assertRaises(ItemNotFound):
            await storage.fetch_one('missing')
        await storage.delete('missing')

    async def test_storages_with_different_prefixes_do_not_mix(self):
        first = RedisStorage(REDIS_CONNECTION, prefix='eric-redis-queues:test-1:')
        second = RedisStorage(REDIS_CONNECTION, prefix='eric-redis-queues:test-2:')
        await first.upsert('key', 'first')

        self.assertEqual(['first'], await first.fetch_by_prefix(''))
        self.assertEqual([], await second.fetch_by_prefix(''))

    async def test_an_unpickled_storage_finds_its_values(self):
        # A ReliableQueue is stored with the storage of its messages in flight
        storage = RedisStorage(REDIS_CONNECTION, prefix='eric-redis-queues:test:')
        await storage.upsert('key', 'value')

        unpickled = pickle.loads(pickle.dumps(storage))

        self.assertEqual('value', await unpickled.fetch_one('key'))


class RedisQueueRepositoryTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_loaded_queues_keep_their_identity_and_messages(self):
        repository = RedisQueueRepository(REDIS_CONNECTION, RedisStorage(REDIS_CONNECTION))
        queue = repository.create()
        await queue.push(Message(msg_type='test'))

        await repository.persist('connection', queue)

        loaded = await repository.load('connection')
        self.assertEqual((queue.queue_id, REDIS_CONNECTION), (loaded.queue_id, loaded.redis_connection))
        self.assertEqual('test', (await loaded.pop()).type)

    async def test_deleting_queues_deletes_their_messages_and_ignores_missing_ones(self):
        repository = RedisQueueRepository(REDIS_CONNECTION, RedisStorage(REDIS_CONNECTION))
        queues = {name: repository.create() for name in ('one', 'two', 'three', 'kept')}
        await repository.persist_many(queues)
        for queue in queues.values():
            await queue.push(Message(msg_type='test'))

        await repository.delete('one')
        await repository.delete('missing')
        await repository.delete_many(iter(['two', 'missing', 'three']))

        self.assertEqual([0, 0, 0, 1], [count_messages(queue) for queue in queues.values()])
        self.assertEqual(['kept'], list(await repository.load_many(queues)))

    async def test_subclasses_that_only_redefine_delete_are_called_for_each_queue(self):
        deleted = []

        class Recording(RedisQueueRepository):
            async def delete(self, connection_id: str):
                deleted.append(connection_id)
                await super().delete(connection_id)

        repository = Recording(REDIS_CONNECTION, RedisStorage(REDIS_CONNECTION))
        await repository.persist_many({'one': repository.create(), 'two': repository.create()})

        await repository.delete_many(['one', 'two'])

        self.assertEqual(['one', 'two'], deleted)
        self.assertEqual({}, await repository.load_many(['one', 'two']))


class RedisRepositoryTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_messages_dispatched_after_persist_are_seen_by_another_repository(self):
        # As if producer and consumer were different processes: no persist is needed after dispatching
        producer = redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION).build()
        consumer = redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION).build()
        channel = producer.create({})
        connection = channel.add_connection()
        await producer.persist(channel)

        await channel.dispatch(connection.id, Message(msg_type='test', msg_payload='hello'))

        loaded = await consumer.load_one(channel.id)
        loaded.get_connection(connection.id).listener.start()
        self.assertEqual('hello', (await loaded.wait_next(connection.id, 0)).payload)

    async def test_deleting_a_channel_deletes_its_queued_messages(self):
        repository = redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION).build()
        channel = repository.create({})
        for _ in range(3):
            channel.add_connection()
        await channel.broadcast(Message(msg_type='test'))
        await repository.persist(channel)

        await repository.delete(channel.id)

        # Only the mark that the index is complete is left
        self.assertEqual(
            [b'eric-redis-queues:index-built:eric-redis-queues:kv:'],
            list(REDIS_CLIENT.scan_iter(match='eric-redis-queues:*'))
        )

    async def test_calls_to_redis_do_not_grow_with_the_connections_of_a_channel(self):
        repository = redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION).build()
        await repository.load_ids()  # Builds the index
        calls = []
        for size in (2, 50):
            channel = repository.create({})
            for _ in range(size):
                channel.add_connection()
            counts = []
            for operation in (
                    lambda: repository.persist(channel),
                    lambda: repository.load_one(channel.id),
                    lambda: repository.delete(channel.id),
            ):
                with round_trips() as sent:
                    await operation()
                counts.append(len(sent))
            calls.append(counts)

        self.assertEqual(calls[0], calls[1])
