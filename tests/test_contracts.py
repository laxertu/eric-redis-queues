"""Redis implementations checked against eric-sse contracts."""
from unittest import IsolatedAsyncioTestCase, TestCase

from eric_sse.builder import ChannelRepositoryBuilder
from eric_sse.contracts.channel import ChannelContract
from eric_sse.contracts.error_handling import ChannelErrorHandlingContract
from eric_sse.contracts.queue import QueueContract
from eric_sse.contracts.repository import ChannelRepositoryContract
from eric_sse.prefabs import SSEChannel

from eric_redis_queues.repository import redis_channel_repository_builder
from tests.redis_fixture import REDIS_CONNECTION, RedisFixture


def redis_builder() -> ChannelRepositoryBuilder:
    return redis_channel_repository_builder(SSEChannel, REDIS_CONNECTION)


class RedisChannelRepositoryTestCase(RedisFixture, ChannelRepositoryContract, TestCase):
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
