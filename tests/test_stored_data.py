"""Data stored by 3.2.0, copied from Redis as it was."""
from unittest import IsolatedAsyncioTestCase

from eric_sse.listener import MessageQueueListener
from eric_sse.prefabs import SSEChannel

from eric_redis_queues import RedisConnection, RedisQueue
from eric_redis_queues.repository import redis_channel_repository_builder
from tests.redis_fixture import REDIS_CLIENT, REDIS_CONNECTION, RedisFixture

CONNECTION_ID = '104bca60-4d97-4638-ac9c-e3ad826e24f5'
QUEUE_ID = 'a0cea24e-b85f-44f5-894c-dc315775a911'
VALUES = {
    'channel:stored': b'\x80\x04\x95S\x00\x00\x00\x00\x00\x00\x00}\x94(\x8c\nchannel_id\x94\x8c\x06stored\x94\x8c\x14stream_delay_seconds\x94K\x00\x8c\x1aretry_timeout_milliseconds\x94K\nu.',
    f'connection:stored:{CONNECTION_ID}': b'\x80\x04\x950\x00\x00\x00\x00\x00\x00\x00}\x94\x8c\x02id\x94\x8c$104bca60-4d97-4638-ac9c-e3ad826e24f5\x94s.',
    f'listener:{CONNECTION_ID}': b'\x80\x04\x95Z\x00\x00\x00\x00\x00\x00\x00\x8c\x11eric_sse.listener\x94\x8c\x14MessageQueueListener\x94\x93\x94)\x81\x94}\x94\x8c!_MessageQueueListener__is_running\x94\x89sb.',
    f'queue:{CONNECTION_ID}': b'\x80\x04\x95\xb3\x00\x00\x00\x00\x00\x00\x00\x8c\x11eric_redis_queues\x94\x8c\nRedisQueue\x94\x93\x94)\x81\x94}\x94(\x8c\x10redis_connection\x94h\x00\x8c\x0fRedisConnection\x94\x93\x94)\x81\x94}\x94(\x8c\x04host\x94\x8c\t127.0.0.1\x94\x8c\x04port\x94M\x04\x80\x8c\x02db\x94K\x03ub\x8c\x08queue_id\x94\x8c$a0cea24e-b85f-44f5-894c-dc315775a911\x94ub.',
}
MESSAGE = b'\x80\x04\x95P\x00\x00\x00\x00\x00\x00\x00\x8c\x10eric_sse.message\x94\x8c\x07Message\x94\x93\x94)\x81\x94}\x94(\x8c\x05_type\x94\x8c\x03old\x94\x8c\x08_payload\x94\x8c\x05hello\x94\x8c\x03_id\x94Nub.'


class StoredDataTestCase(RedisFixture, IsolatedAsyncioTestCase):

    async def test_channels_and_messages_stored_by_3_2_are_loaded(self):
        for key, value in VALUES.items():
            REDIS_CLIENT.set(f'eric-redis-queues:kv:{key}', value)
            REDIS_CLIENT.zadd('eric-redis-queues:index:eric-redis-queues:kv:', {key: 0})
        REDIS_CLIENT.set('eric-redis-queues:index-built:eric-redis-queues:kv:', 1)
        REDIS_CLIENT.rpush(f'eric-redis-queues:m:{QUEUE_ID}', MESSAGE)

        channel, = await redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION).build().load_all()

        self.assertEqual(('stored', 10), (channel.id, channel.retry_timeout_milliseconds))
        connection = channel.get_connection(CONNECTION_ID)
        self.assertIs(MessageQueueListener, type(connection.listener))
        # The Redis where it was stored, that is not the one of this test
        self.assertEqual((QUEUE_ID, RedisConnection(port=32772, db=3)), (connection.queue.queue_id, connection.queue.redis_connection))
        self.assertEqual('hello', (await RedisQueue(REDIS_CONNECTION, QUEUE_ID).pop()).payload)
