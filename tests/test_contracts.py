"""Redis implementations checked against eric-sse contracts."""
from unittest import IsolatedAsyncioTestCase

from eric_sse import generate_uuid
from eric_sse.builder import ChannelRepositoryBuilder
from eric_sse.contracts.channel import ChannelContract
from eric_sse.contracts.error_handling import ChannelErrorHandlingContract
from eric_sse.contracts.queue import QueueContract
from eric_sse.contracts.reliable_queue import ReliableQueueContract
from eric_sse.contracts.repository import ChannelRepositoryContract
from eric_sse.prefabs import SSEChannel
from eric_sse.queue_patterns import ReliableQueue
from eric_sse.repository import PrefixedStorage

from eric_redis_queues import RedisQueue, RedisStorage
from eric_redis_queues.repository import redis_channel_repository_builder
from tests.redis_fixture import REDIS_CONNECTION, RedisFixture


def redis_builder() -> ChannelRepositoryBuilder:
    return redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION)


class RedisChannelRepositoryTestCase(RedisFixture, ChannelRepositoryContract, IsolatedAsyncioTestCase):
    def create_builder(self) -> ChannelRepositoryBuilder:
        return redis_builder()

    def channel_data(self) -> dict:
        return {'retry_timeout_milliseconds': 10, 'stream_delay_seconds': 1}


class RedisQueueTestCase(RedisFixture, QueueContract, IsolatedAsyncioTestCase):
    def create_builder(self) -> ChannelRepositoryBuilder:
        return redis_builder()

    def channel_data(self) -> dict:
        return {}


class RedisChannelTestCase(RedisFixture, ChannelContract, IsolatedAsyncioTestCase):
    def create_builder(self) -> ChannelRepositoryBuilder:
        return redis_builder()

    def channel_data(self) -> dict:
        return {}


class RedisChannelErrorHandlingTestCase(RedisFixture, ChannelErrorHandlingContract, IsolatedAsyncioTestCase):
    def create_builder(self) -> ChannelRepositoryBuilder:
        return redis_builder()

    def channel_data(self) -> dict:
        return {}


class RedisReliableQueueTestCase(RedisFixture, ReliableQueueContract, IsolatedAsyncioTestCase):
    def create_builder(self, visibility_timeout: float | None) -> ChannelRepositoryBuilder:
        in_flight = RedisStorage(REDIS_CONNECTION, prefix='eric-redis-queues:in-flight:')
        return ChannelRepositoryBuilder(SSEChannel, RedisStorage(REDIS_CONNECTION)).queues(lambda: ReliableQueue(
            RedisQueue(REDIS_CONNECTION), visibility_timeout=visibility_timeout,
            # Each queue needs its own namespace: it reads everything in its storage
            in_flight=PrefixedStorage(in_flight, f'{generate_uuid()}:')
        ))

    def channel_data(self) -> dict:
        return {}
