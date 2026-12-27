"""The index of keys that RedisStorage uses to search by prefix."""
from unittest import TestCase
from unittest.mock import patch

from eric_redis_queues import PREFIX_STORAGE, RedisStorage
from tests.redis_fixture import REDIS_CLIENT, REDIS_CONNECTION, RedisFixture


def store_as_a_version_without_index(key: str, value) -> None:
    """Versions before 3.2 write only the value."""
    storage = RedisStorage(REDIS_CONNECTION, prefix='eric-redis-queues:other:')
    storage.upsert(key, value)
    REDIS_CLIENT.rename(f'eric-redis-queues:other:{key}', f'{PREFIX_STORAGE}{key}')


class IndexTestCase(RedisFixture, TestCase):

    def test_data_stored_by_previous_versions_is_found(self):
        store_as_a_version_without_index('a:1', 'old')
        storage = RedisStorage(REDIS_CONNECTION)
        storage.upsert('a:2', 'new')

        self.assertEqual(['old', 'new'], list(storage.fetch_by_prefix('a:')))

    def test_changes_made_after_building_the_index_are_seen(self):
        storage = RedisStorage(REDIS_CONNECTION)
        self.assertEqual([], list(storage.fetch_by_prefix('')))

        storage.upsert('a:1', 'first')
        storage.upsert('a:2', 'second')
        storage.delete('a:1')

        self.assertEqual(['second'], list(storage.fetch_by_prefix('')))
        self.assertEqual([b'a:2'], REDIS_CLIENT.zrange(f'eric-redis-queues:index:{PREFIX_STORAGE}', 0, -1))

    def test_rebuilding_finds_what_was_stored_after_going_back_to_a_previous_version(self):
        storage = RedisStorage(REDIS_CONNECTION)
        storage.upsert('a:1', 'first')
        storage.upsert('a:2', 'deleted')
        list(storage.fetch_by_prefix(''))
        store_as_a_version_without_index('a:3', 'missed')
        REDIS_CLIENT.delete(f'{PREFIX_STORAGE}a:2')
        self.assertEqual(['first'], list(storage.fetch_by_prefix('')))

        storage.rebuild_index()

        self.assertEqual(['first', 'missed'], list(storage.fetch_by_prefix('')))

    def test_searching_does_not_walk_the_other_keys_of_the_database(self):
        storage = RedisStorage(REDIS_CONNECTION)
        storage.upsert('a:1', 'value')
        list(storage.fetch_by_prefix(''))

        with patch('redis.Redis.scan_iter', side_effect=AssertionError('walks the database')):
            self.assertEqual(['value'], list(storage.fetch_by_prefix('a:')))

    def test_keys_with_any_character_are_found_by_their_prefix_only(self):
        storage = RedisStorage(REDIS_CONNECTION)
        for key in ('ñ:1', 'ñ:\U0010ffff', 'ñ;', 'n:1', 'ñ'):
            storage.upsert(key, key)

        self.assertCountEqual(['ñ:1', 'ñ:\U0010ffff'], storage.fetch_by_prefix('ñ:'))
        self.assertEqual(5, len(list(storage.fetch_by_prefix(''))))

    def test_many_keys_are_read_at_once(self):
        storage = RedisStorage(REDIS_CONNECTION)
        storage.upsert('a', 1)
        storage.upsert('b', 2)

        self.assertEqual({'a': 1, 'b': 2}, storage.fetch_many(iter(['a', 'missing', 'b'])))
        self.assertEqual({}, storage.fetch_many([]))
