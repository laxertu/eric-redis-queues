"""The index of keys that RedisStorage uses to search by prefix."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from eric_redis_queues import PREFIX_STORAGE, RedisStorage
from tests.redis_fixture import REDIS_CLIENT, REDIS_CONNECTION, RedisFixture, round_trips


async def store_as_a_version_without_index(key: str, value) -> None:
    """Versions before 3.2 write only the value."""
    storage = RedisStorage(REDIS_CONNECTION, prefix='eric-redis-queues:other:')
    await storage.upsert(key, value)
    REDIS_CLIENT.rename(f'eric-redis-queues:other:{key}', f'{PREFIX_STORAGE}{key}')


class IndexTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_data_stored_by_previous_versions_is_found(self):
        await store_as_a_version_without_index('a:1', 'old')
        storage = RedisStorage(REDIS_CONNECTION)
        await storage.upsert('a:2', 'new')

        self.assertEqual(['old', 'new'], await storage.fetch_by_prefix('a:'))

    async def test_changes_made_after_building_the_index_are_seen(self):
        storage = RedisStorage(REDIS_CONNECTION)
        self.assertEqual([], await storage.fetch_by_prefix(''))

        await storage.upsert('a:1', 'first')
        await storage.upsert('a:2', 'second')
        await storage.delete('a:1')

        self.assertEqual(['second'], await storage.fetch_by_prefix(''))
        self.assertEqual([b'a:2'], REDIS_CLIENT.zrange(f'eric-redis-queues:index:{PREFIX_STORAGE}', 0, -1))

    async def test_rebuilding_finds_what_was_stored_after_going_back_to_a_previous_version(self):
        storage = RedisStorage(REDIS_CONNECTION)
        await storage.upsert('a:1', 'first')
        await storage.upsert('a:2', 'deleted')
        await storage.fetch_by_prefix('')
        await store_as_a_version_without_index('a:3', 'missed')
        REDIS_CLIENT.delete(f'{PREFIX_STORAGE}a:2')
        self.assertEqual(['first'], await storage.fetch_by_prefix(''))

        await storage.rebuild_index()

        self.assertEqual(['first', 'missed'], await storage.fetch_by_prefix(''))

    async def test_searching_does_not_walk_the_other_keys_of_the_database(self):
        storage = RedisStorage(REDIS_CONNECTION)
        await storage.upsert('a:1', 'value')
        await storage.fetch_by_prefix('')

        with patch('redis.asyncio.Redis.scan_iter', side_effect=AssertionError('walks the database')):
            self.assertEqual(['value'], await storage.fetch_by_prefix('a:'))

    async def test_keys_with_any_character_are_found_by_their_prefix_only(self):
        storage = RedisStorage(REDIS_CONNECTION)
        for key in ('ñ:1', 'ñ:\U0010ffff', 'ñ;', 'n:1', 'ñ'):
            await storage.upsert(key, key)

        self.assertCountEqual(['ñ:1', 'ñ:\U0010ffff'], await storage.fetch_by_prefix('ñ:'))
        self.assertEqual(5, len(await storage.fetch_by_prefix('')))

    async def test_many_keys_are_read_at_once(self):
        storage = RedisStorage(REDIS_CONNECTION)
        await storage.upsert('a', 1)
        await storage.upsert('b', 2)

        self.assertEqual({'a': 1, 'b': 2}, await storage.fetch_many(iter(['a', 'missing', 'b'])))
        self.assertEqual({}, await storage.fetch_many([]))

    async def test_many_keys_are_written_and_deleted_at_once(self):
        storage = RedisStorage(REDIS_CONNECTION)
        await storage.fetch_by_prefix('')

        with round_trips() as sent:
            await storage.upsert_many({'a:1': 1, 'a:2': 2, 'b:1': 3})
        self.assertEqual(1, len(sent))
        self.assertEqual([1, 2], await storage.fetch_by_prefix('a:'))

        with round_trips() as sent:
            await storage.delete_many(iter(['a:1', 'missing', 'b:1']))
        self.assertEqual(1, len(sent))
        self.assertEqual([2], await storage.fetch_by_prefix(''))
        self.assertEqual({'a:2': 2}, await storage.fetch_many(['a:1', 'a:2', 'b:1']))

    async def test_without_keys_redis_is_not_called(self):
        storage = RedisStorage(REDIS_CONNECTION)

        with round_trips() as sent:
            await storage.upsert_many({})
            await storage.delete_many([])
            await storage.fetch_many([])

        self.assertEqual([], sent)
