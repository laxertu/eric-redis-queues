"""
Redis support for eric-sse: :class:`RedisStorage` persists channels, connections, listeners and queues,
:class:`RedisQueue` keeps messages. See :func:`eric_redis_queues.repository.redis_channel_repository_builder`.
"""
import asyncio
import threading
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from pickle import dumps, loads
from typing import Any, Callable, Iterable, Sequence

from redis import Redis
from redis.asyncio import BlockingConnectionPool as AsyncBlockingConnectionPool, Redis as AsyncRedis
from redis.asyncio.retry import Retry as AsyncRetry
from redis.backoff import ExponentialWithJitterBackoff, NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.retry import Retry

from eric_sse import generate_uuid, get_logger
from eric_sse.exception import ItemNotFound, NoMessagesException, RepositoryError
from eric_sse.message import MessageContract
from eric_sse.queues import Queue
from eric_sse.repository import KvStorage

logger = get_logger()

PREFIX = 'eric-redis-queues'
PREFIX_STORAGE = f'{PREFIX}:kv:'
"""Default key prefix of :class:`RedisStorage`."""
PREFIX_MESSAGES = f'{PREFIX}:m'
"""Key prefix of :class:`RedisQueue` message lists."""
PREFIX_INDEX = f'{PREFIX}:index:'
PREFIX_INDEX_BUILT = f'{PREFIX}:index-built:'

TIMEOUT_SECONDS = 5
"""How long to wait for an answer of Redis, except while waiting for a message."""
MAX_ASYNC_PUSHES = 50
"""Connections used by :meth:`RedisQueue.push_async`, per event loop. Further pushes wait for a free one."""


@dataclass(frozen=True)
class RedisConnection:
    host: str = '127.0.0.1'
    port: int = 6379
    db: int = 0

    def create_client(self) -> Redis:
        """A client without timeouts, as it can be used to wait for messages."""
        return Redis(host=self.host, port=self.port, db=self.db)

    def create_async_client(self) -> AsyncRedis:
        return AsyncRedis(host=self.host, port=self.port, db=self.db)


@contextmanager
def _repository_errors():
    try:
        yield
    except Exception as e:
        raise RepositoryError(e) from None


def _escape_glob(value: str) -> str:
    return ''.join(f'\\{c}' if c in '\\*?[]' else c for c in value)


def _general_client(connection: RedisConnection) -> Redis:
    return Redis(
        host=connection.host, port=connection.port, db=connection.db,
        socket_timeout=TIMEOUT_SECONDS, socket_connect_timeout=TIMEOUT_SECONDS,
        # As redis-py does by default, but timeouts are not retried: callers would wait several times as long
        retry=Retry(ExponentialWithJitterBackoff(base=1, cap=10), 3, supported_errors=(RedisConnectionError,)),
    )


def _push_client(connection: RedisConnection) -> Redis:
    # Without retries: when an answer is lost the message may have been delivered, and would be delivered twice
    return Redis(
        host=connection.host, port=connection.port, db=connection.db,
        socket_timeout=TIMEOUT_SECONDS, socket_connect_timeout=TIMEOUT_SECONDS, retry=Retry(NoBackoff(), 0),
    )


def _async_push_client(connection: RedisConnection) -> AsyncRedis:
    return AsyncRedis.from_pool(AsyncBlockingConnectionPool(
        host=connection.host, port=connection.port, db=connection.db,
        socket_timeout=TIMEOUT_SECONDS, socket_connect_timeout=TIMEOUT_SECONDS, retry=AsyncRetry(NoBackoff(), 0),
        max_connections=MAX_ASYNC_PUSHES, timeout=TIMEOUT_SECONDS,
    ))


_lock = threading.Lock()
_clients: dict[tuple, Redis] = {}
_async_clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # Async clients belong to one event loop


def _shared_client(redis_connection: RedisConnection, create: Callable[[RedisConnection], Redis] = _general_client) -> Redis:
    key = (redis_connection, create)
    with _lock:
        if key not in _clients:
            _clients[key] = create(redis_connection)
        return _clients[key]


def _shared_async_client(redis_connection: RedisConnection, create: Callable[[RedisConnection], AsyncRedis]) -> AsyncRedis:
    clients = _async_clients.setdefault(asyncio.get_running_loop(), {})
    key = (redis_connection, create)
    if key not in clients:
        clients[key] = create(redis_connection)
    return clients[key]


class RedisStorage(KvStorage):
    """
    :class:`~eric_sse.repository.KvStorage` backed by Redis. Values are pickled.

    Its keys are also kept in a sorted set, the index, so that searching by prefix doesn't walk the whole database. It is
    built the first time it is needed. Versions before 3.2 don't update it: don't use them at the same time on the
    same database, see :meth:`rebuild_index`.

    :param redis_connection: Defaults to a local Redis, database 0. Shares the client of queues with equal connection data.
    :param prefix: Prepended to every key. Prefixes of storages sharing a database must not be prefixes of each other.
    """

    def __init__(self, redis_connection: RedisConnection | None = None, prefix: str = PREFIX_STORAGE):
        self.__client = _shared_client(redis_connection or RedisConnection())
        self.__prefix = prefix
        self.__index = f'{PREFIX_INDEX}{prefix}'
        self.__index_built = f'{PREFIX_INDEX_BUILT}{prefix}'

    @property
    def prefix(self) -> str:
        return self.__prefix

    def fetch_by_prefix(self, prefix: str) -> Iterable[Any]:
        # Fetched before returning, so callers can delete keys while iterating
        with _repository_errors():
            keys = self.__find_keys(prefix)
            if keys is None:
                self.__build_index()
                keys = self.__find_keys(prefix) or []
            values = self.__client.mget([self.__prefix.encode() + key for key in keys]) if keys else []
        return [loads(value) for value in values if value is not None]  # None: deleted after reading the index

    def __find_keys(self, prefix: str) -> list[bytes] | None:
        """Keys starting with prefix, or None if the index is not built."""
        start = prefix.encode()
        with self.__client.pipeline(transaction=True) as pipeline:
            pipeline.exists(self.__index_built)
            pipeline.zrangebylex(self.__index, b'[' + start, b'(' + start + b'\xff')  # UTF-8 has no 0xff byte
            built, keys = pipeline.execute()
        return keys if built else None

    def __build_index(self) -> None:
        # Keys stored meanwhile are added by upsert. Those deleted meanwhile are left in the index: searches skip them
        logger.info(f'Building the index of {self.__prefix}')
        prefix = self.__prefix.encode()
        keys = [key[len(prefix):] for key in self.__client.scan_iter(match=f'{_escape_glob(self.__prefix)}*', count=1000)]
        # In one transaction, so that the index is never marked as built without its keys
        with self.__client.pipeline(transaction=True) as pipeline:
            for i in range(0, len(keys), 1000):
                pipeline.zadd(self.__index, dict.fromkeys(keys[i:i + 1000], 0))
            pipeline.set(self.__index_built, 1)
            pipeline.execute()

    def rebuild_index(self) -> None:
        """
        Builds the index again. Needed after going back to a version before 3.2, that doesn't update it, and then
        upgrading again.
        """
        with _repository_errors():
            self.__client.delete(self.__index, self.__index_built)
            self.__build_index()

    def upsert(self, key: str, value: Any):
        with _repository_errors(), self.__client.pipeline(transaction=True) as pipeline:
            pipeline.set(self.__prefix + key, dumps(value))
            pipeline.zadd(self.__index, {key: 0})
            pipeline.execute()

    def fetch_many(self, keys: Iterable[str]) -> dict[str, Any]:
        keys = list(keys)
        with _repository_errors():
            values = self.__client.mget([self.__prefix + key for key in keys]) if keys else []
        return {key: loads(value) for key, value in zip(keys, values) if value is not None}

    def fetch_one(self, key: str) -> Any:
        with _repository_errors():
            value = self.__client.get(self.__prefix + key)
        if value is None:
            raise ItemNotFound(key=key)
        return loads(value)

    def delete(self, key: str):
        with _repository_errors(), self.__client.pipeline(transaction=True) as pipeline:
            pipeline.delete(self.__prefix + key)
            pipeline.zrem(self.__index, key)
            pipeline.execute()


class RedisQueue(Queue):
    """
    Durable queue keeping pickled messages in a Redis list. Pickling it saves only its connection data and id.

    :meth:`pop` without timeout returns immediately, with a timeout it waits with
    `BLPOP <https://redis.io/docs/latest/commands/blpop/>`_. :meth:`wait_pop` runs BLPOP on an async client, so it
    holds no thread, but holds a Redis connection while waiting. Queues with equal connection data share their clients.

    When a push fails with a timeout or a lost connection, the message may have been delivered or not. It is never sent
    again automatically, because it could be delivered twice.

    A subclass that redefines :meth:`push` must redefine :meth:`push_async` and :meth:`push_to_many` too.

    :param redis_connection: Defaults to a local Redis, database 0.
    :param queue_id: Defaults to a new uuid.
    """

    def __init__(self, redis_connection: RedisConnection | None = None, queue_id: str | None = None):
        self.__redis_connection = redis_connection or RedisConnection()
        self.__queue_id = queue_id or generate_uuid()
        self.__client = _shared_client(self.__redis_connection)

    def __getstate__(self) -> dict:
        return {'redis_connection': self.__redis_connection, 'queue_id': self.__queue_id}

    def __setstate__(self, state: dict) -> None:
        self.__init__(**state)

    @property
    def queue_id(self) -> str:
        return self.__queue_id

    @property
    def redis_connection(self) -> RedisConnection:
        return self.__redis_connection

    @property
    def _key(self) -> str:
        return f'{PREFIX_MESSAGES}:{self.__queue_id}'

    def push(self, message: MessageContract) -> None:
        with _repository_errors():
            _shared_client(self.__redis_connection, _push_client).rpush(self._key, dumps(message))

    async def push_async(self, message: MessageContract) -> None:
        with _repository_errors():
            await _shared_async_client(self.__redis_connection, _async_push_client).rpush(self._key, dumps(message))

    @classmethod
    def push_to_many(cls, pushes: 'Sequence[tuple[RedisQueue, MessageContract]]') -> list[Exception | None]:
        """Pushes in one round trip per Redis. When its answer is lost, all the pushes to that Redis are reported as failed."""
        errors: list[Exception | None] = [None] * len(pushes)
        pickled: dict[int, bytes] = {}  # Usually all the queues get the same message
        by_connection: dict[RedisConnection, list[tuple[int, str, bytes]]] = {}
        for i, (queue, message) in enumerate(pushes):
            try:
                if id(message) not in pickled:
                    pickled[id(message)] = dumps(message)
                by_connection.setdefault(queue.redis_connection, []).append((i, queue._key, pickled[id(message)]))
            except Exception as e:
                errors[i] = RepositoryError(e)
        for redis_connection, group in by_connection.items():
            try:
                with _shared_client(redis_connection, _push_client).pipeline(transaction=False) as pipeline:
                    for _, key, value in group:
                        pipeline.rpush(key, value)
                    results = pipeline.execute(raise_on_error=False)
            except Exception as e:
                results = [e] * len(group)
            for (i, _, _), result in zip(group, results):
                if isinstance(result, Exception):
                    errors[i] = RepositoryError(result)
        return errors

    def pop(self, timeout: float = 0) -> Any:
        with _repository_errors():
            if timeout > 0:  # BLPOP waits forever with a 0 timeout
                popped = _shared_client(self.__redis_connection, RedisConnection.create_client).blpop([self._key], timeout=timeout)
            else:
                popped = self.__client.lpop(self._key)
        return self.__loads(popped)

    async def wait_pop(self, timeout: float) -> Any:
        if timeout <= 0:
            return self.pop()
        # A running BLPOP can't be interrupted without losing what it pops: on cancellation it ends by itself
        client = _shared_async_client(self.__redis_connection, RedisConnection.create_async_client)
        popping = asyncio.ensure_future(client.blpop([self._key], timeout=timeout))
        try:
            with _repository_errors():
                popped = await asyncio.shield(popping)
        except asyncio.CancelledError:
            popping.add_done_callback(self.__put_back)
            raise
        return self.__loads(popped)

    @staticmethod
    def __loads(popped: bytes | list | None) -> Any:
        if popped is None:
            raise NoMessagesException
        return loads(popped[1] if isinstance(popped, (list, tuple)) else popped)

    def __put_back(self, popping: asyncio.Future) -> None:
        if popping.cancelled() or popping.exception() or popping.result() is None:
            return
        try:
            self.__client.lpush(self._key, popping.result()[1])
        except Exception as e:
            logger.error(f'Message of queue {self.__queue_id} lost after a cancelled wait: {e!r}')

    def purge(self) -> None:
        """Deletes all its messages."""
        with _repository_errors():
            self.__client.delete(self._key)
