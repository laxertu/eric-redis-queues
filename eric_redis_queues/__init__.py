"""
Redis support for eric-sse: :class:`RedisStorage` persists channels, connections, listeners and queues,
:class:`RedisQueue` keeps messages. See :func:`eric_redis_queues.repository.redis_channel_repository_builder`.
"""
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from pickle import dumps, loads
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence, TypeVar

from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialWithJitterBackoff, NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError

from eric_sse import generate_uuid, get_logger
from eric_sse.cancellation import finish
from eric_sse.exception import ItemNotFound, NoMessagesException, RepositoryError
from eric_sse.message import MessageContract
from eric_sse.queues import Queue
from eric_sse.repository import KvStorage

logger = get_logger()

T = TypeVar('T')

PREFIX = 'eric-redis-queues'
PREFIX_STORAGE = f'{PREFIX}:kv:'
"""Default key prefix of :class:`RedisStorage`."""
PREFIX_MESSAGES = f'{PREFIX}:m'
"""Key prefix of :class:`RedisQueue` message lists."""
PREFIX_INDEX = f'{PREFIX}:index:'
PREFIX_INDEX_BUILT = f'{PREFIX}:index-built:'

TIMEOUT_SECONDS = 5
"""How long to wait for an answer of Redis, and for a free connection."""
WAIT_SLICE_SECONDS = 1
"""
A pop waits for messages in calls of at most this time. It is how long a cancelled one can take to end,
or some seconds more if Redis is down.
"""
MAX_CONNECTIONS = 50
"""
Connections used by pushes, per event loop and Redis, and as many by the other calls. Further calls wait for a free one.
Pops waiting for a message are not limited: each one holds its own connection.
"""


@dataclass(frozen=True)
class RedisConnection:
    host: str = '127.0.0.1'
    port: int = 6379
    db: int = 0

    def create_client(self) -> Redis:
        """A new client, for the application: queues and storages have their own. Close it with its ``aclose()``."""
        return Redis(host=self.host, port=self.port, db=self.db)


@contextmanager
def _repository_errors():
    try:
        yield
    except Exception as e:
        raise RepositoryError(e) from None


def _escape_glob(value: str) -> str:
    return ''.join(f'\\{c}' if c in '\\*?[]' else c for c in value)


def _create_client(
        connection: RedisConnection, retry: Retry, max_connections: int = MAX_CONNECTIONS, longest_call: float = 0
) -> Redis:
    # Blocking, also where connections are not limited: the other pool of redis-py opens them one at a time
    return Redis.from_pool(BlockingConnectionPool(
        host=connection.host, port=connection.port, db=connection.db, retry=retry, max_connections=max_connections,
        socket_timeout=longest_call + TIMEOUT_SECONDS, socket_connect_timeout=TIMEOUT_SECONDS, timeout=TIMEOUT_SECONDS,
    ))


def _retry_lost_connections() -> Retry:
    # As redis-py does by default, but timeouts are not retried: callers would wait several times as long
    return Retry(ExponentialWithJitterBackoff(base=1, cap=10), 3, supported_errors=(RedisConnectionError,))


def _general_client(connection: RedisConnection) -> Redis:
    return _create_client(connection, _retry_lost_connections())


def _push_client(connection: RedisConnection) -> Redis:
    # Without retries: when an answer is lost the message may have been delivered, and would be delivered twice
    return _create_client(connection, Retry(NoBackoff(), 0))


def _waiting_client(connection: RedisConnection) -> Redis:
    return _create_client(
        connection, _retry_lost_connections(), max_connections=2 ** 31, longest_call=WAIT_SLICE_SECONDS
    )


_loops: dict[asyncio.AbstractEventLoop, tuple[AsyncIterator[dict], dict[tuple, Redis]]] = {}
"""Clients of each event loop, as they can't be shared, with the generator that closes them."""


async def _clients_until_shutdown(loop: asyncio.AbstractEventLoop) -> AsyncIterator[dict]:
    """A generator because event loops close them when they shut down, e.g. at the end of ``asyncio.run``."""
    clients: dict[tuple, Redis] = {}
    try:
        yield clients
    finally:
        _loops.pop(loop, None)
        for client in clients.values():
            await client.aclose()


async def _shared_client(connection: RedisConnection, create: Callable[[RedisConnection], Redis] = _general_client) -> Redis:
    """The client that **create** made for this event loop and connection data."""
    loop = asyncio.get_running_loop()
    if loop not in _loops:
        for other in list(_loops):  # Loops closed without a shutdown. Clients reference them, so weak keys don't work
            if other.is_closed():
                _loops.pop(other, None)
        generator = _clients_until_shutdown(loop)
        _loops[loop] = generator, await anext(generator)
    _, clients = _loops[loop]
    key = (connection, create)
    if key not in clients:
        clients[key] = create(connection)
    return clients[key]


def _once(call: Callable[[], Awaitable[T]], warning: str | None = None) -> Callable[[], Awaitable[T | None]]:
    """
    For calls that :func:`~eric_sse.cancellation.finish` must not repeat when the event loop shuts down. The second time it
    only logs **warning**. Nobody gets that None as a result, because then ``finish`` raises the cancellation.
    """
    started = False

    async def work() -> T | None:
        nonlocal started
        if started:
            if warning is not None:
                logger.warning(warning)
            return None
        started = True
        return await call()

    return work


class RedisStorage(KvStorage):
    """
    :class:`~eric_sse.repository.KvStorage` backed by Redis. Values are pickled. Pickling the storage itself saves only its
    connection data and prefix.

    Its keys are also kept in a sorted set, the index, so that searching by prefix doesn't walk the whole database. It is
    built the first time it is needed. Versions before 3.2 don't update it: don't use them at the same time on the
    same database, see :meth:`rebuild_index`.

    A cancelled write ends before the cancellation goes on, so nothing is written later.

    A subclass that redefines :meth:`upsert`, :meth:`delete` or :meth:`fetch_one` must redefine :meth:`upsert_many`,
    :meth:`delete_many` or :meth:`fetch_many` too.

    :param redis_connection: Defaults to a local Redis, database 0. Shares the client of queues with equal connection data.
    :param prefix: Prepended to every key. Prefixes of storages sharing a database must not be prefixes of each other.
    """

    def __init__(self, redis_connection: RedisConnection | None = None, prefix: str = PREFIX_STORAGE):
        self.__redis_connection = redis_connection or RedisConnection()
        self.__prefix = prefix
        self.__index = f'{PREFIX_INDEX}{prefix}'
        self.__index_built = f'{PREFIX_INDEX_BUILT}{prefix}'

    def __getstate__(self) -> dict:
        return {'redis_connection': self.__redis_connection, 'prefix': self.__prefix}

    def __setstate__(self, state: dict) -> None:
        self.__init__(**state)

    @property
    def prefix(self) -> str:
        return self.__prefix

    async def fetch_by_prefix(self, prefix: str) -> list[Any]:
        with _repository_errors():
            keys = await self.__find_keys(prefix)
            if keys is None:
                await self.__build_index()
                keys = await self.__find_keys(prefix) or []
            values = await self.__get([self.__prefix.encode() + key for key in keys])
        return [loads(value) for value in values if value is not None]  # None: deleted after reading the index

    async def __get(self, keys: list) -> list[bytes | None]:
        return await (await _shared_client(self.__redis_connection)).mget(keys) if keys else []

    async def __find_keys(self, prefix: str) -> list[bytes] | None:
        """Keys starting with prefix, or None if the index is not built."""
        start = prefix.encode()
        pipeline = (await _shared_client(self.__redis_connection)).pipeline(transaction=True)
        pipeline.exists(self.__index_built)
        pipeline.zrangebylex(self.__index, b'[' + start, b'(' + start + b'\xff')  # UTF-8 has no 0xff byte
        built, keys = await pipeline.execute()
        return keys if built else None

    async def __write(self, *commands: tuple) -> None:
        """Runs them in one transaction. It may run twice, see :func:`~eric_sse.cancellation.finish`."""
        async def execute():
            pipeline = (await _shared_client(self.__redis_connection)).pipeline(transaction=True)
            for command in commands:
                pipeline.execute_command(*command)
            await pipeline.execute()

        await finish(execute)

    async def __build_index(self) -> None:
        # Keys stored meanwhile are added by upsert. Those deleted meanwhile are left in the index: searches skip them
        logger.info(f'Building the index of {self.__prefix}')
        prefix = self.__prefix.encode()
        client = await _shared_client(self.__redis_connection)
        found = client.scan_iter(match=f'{_escape_glob(self.__prefix)}*', count=1000)
        keys = [key[len(prefix):] async for key in found]
        # In one transaction, so that the index is never marked as built without its keys
        await self.__write(
            *[self.__add_to_index(keys[i:i + 1000]) for i in range(0, len(keys), 1000)], ('SET', self.__index_built, 1)
        )

    def __add_to_index(self, keys: Iterable[str | bytes]) -> tuple:
        return 'ZADD', self.__index, *[part for key in keys for part in (0, key)]

    async def rebuild_index(self) -> None:
        """
        Builds the index again. Needed after going back to a version before 3.2, that doesn't update it, and then
        upgrading again.
        """
        with _repository_errors():
            await self.__write(('DEL', self.__index, self.__index_built))
            await self.__build_index()

    async def upsert(self, key: str, value: Any):
        await RedisStorage.upsert_many(self, {key: value})

    async def upsert_many(self, items: Mapping[str, Any]):
        """All of them in one transaction."""
        if not items:
            return
        with _repository_errors():
            values = [part for key, value in items.items() for part in (self.__prefix + key, dumps(value))]
            await self.__write(('MSET', *values), self.__add_to_index(items))

    async def fetch_many(self, keys: Iterable[str]) -> dict[str, Any]:
        keys = list(keys)
        with _repository_errors():
            values = await self.__get([self.__prefix + key for key in keys])
        return {key: loads(value) for key, value in zip(keys, values) if value is not None}

    async def fetch_one(self, key: str) -> Any:
        with _repository_errors():
            value, = await self.__get([self.__prefix + key])
        if value is None:
            raise ItemNotFound(key=key)
        return loads(value)

    async def delete(self, key: str):
        await RedisStorage.delete_many(self, [key])

    async def delete_many(self, keys: Iterable[str]):
        """All of them in one transaction."""
        keys = list(keys)
        if not keys:
            return
        with _repository_errors():
            await self.__write(('DEL', *[self.__prefix + key for key in keys]), ('ZREM', self.__index, *keys))


class RedisQueue(Queue):
    """
    Durable queue keeping pickled messages in a Redis list. Pickling it saves only its connection data and id.

    Queues with equal connection data share their connections, except that each :meth:`pop` waiting for a message holds one.

    When a push fails with a timeout or a lost connection, the message may have been delivered or not. It is never sent
    again automatically, because it could be delivered twice. The same happens if the event loop shuts down during a push.

    A cancelled :meth:`pop` puts back the message it took. A message is lost if the connection is cut, or the event loop
    shuts down, after Redis has removed it from the list and before it is received. Wrapping the queue in a
    :class:`~eric_sse.queue_patterns.ReliableQueue` doesn't avoid it, but covers what happens later.

    A subclass that redefines :meth:`push` must redefine :meth:`push_to_many` too.

    :param redis_connection: Defaults to a local Redis, database 0.
    :param queue_id: Defaults to a new uuid.
    """

    def __init__(self, redis_connection: RedisConnection | None = None, queue_id: str | None = None):
        self.__redis_connection = redis_connection or RedisConnection()
        self.__queue_id = queue_id or generate_uuid()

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

    async def push(self, message: MessageContract) -> None:
        error, = await RedisQueue.push_to_many([(self, message)])
        if error is not None:
            raise error

    @classmethod
    async def push_to_many(cls, pushes: 'Sequence[tuple[RedisQueue, MessageContract]]') -> list[Exception | None]:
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
            async def send() -> list:
                pipeline = (await _shared_client(redis_connection, _push_client)).pipeline(transaction=False)
                for _, key, value in group:
                    pipeline.rpush(key, value)
                return await pipeline.execute(raise_on_error=False)

            try:
                results = await finish(_once(
                    send, warning=f'Shutdown during a push: {len(group)} message(s) may have been delivered or not'
                ))
            except Exception as e:
                results = [e] * len(group)
            for (i, _, _), result in zip(group, results):
                if isinstance(result, Exception):
                    errors[i] = RepositoryError(result)
        return errors

    async def pop(self, timeout: float = 0) -> Any:
        """
        With a **timeout** it waits with `BLPOP <https://redis.io/docs/latest/commands/blpop/>`_, in calls of at most
        :data:`WAIT_SLICE_SECONDS`. A cancellation waits for the running one, as it may be taking a message.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        with _repository_errors():
            popped = await finish(_once(lambda: self.__take(timeout)), undo=self.__put_back)
            while popped is None and (remaining := deadline - loop.time()) > 0:
                popped = await finish(_once(lambda: self.__take(remaining)), undo=self.__put_back)
        if popped is None:
            raise NoMessagesException
        return loads(popped)

    async def __take(self, timeout: float) -> bytes | None:
        if timeout <= 0:
            return await (await _shared_client(self.__redis_connection)).lpop(self._key)
        client = await _shared_client(self.__redis_connection, _waiting_client)
        # Not less than 10 ms: some versions of Redis round shorter times to 0, that means forever
        popped = await client.blpop([self._key], timeout=min(max(timeout, 0.01), WAIT_SLICE_SECONDS))
        return None if popped is None else popped[1]

    async def __put_back(self, popped: bytes | None) -> None:
        """It may run twice, see :func:`~eric_sse.cancellation.finish`: a repeated message is better than a lost one."""
        if popped is None:
            return
        try:
            await (await _shared_client(self.__redis_connection)).lpush(self._key, popped)
        except Exception as e:
            logger.error(f'Message of queue {self.__queue_id} lost after a cancelled pop: {e!r}')

    async def purge(self) -> None:
        """Deletes all its messages."""
        await _purge([self])


async def _purge(queues: Iterable[RedisQueue]) -> None:
    """Deletes all the messages of these queues, in one call per Redis."""
    keys: dict[RedisConnection, list[str]] = {}
    for queue in queues:
        keys.setdefault(queue.redis_connection, []).append(queue._key)
    for redis_connection, group in keys.items():
        async def delete():
            await (await _shared_client(redis_connection)).delete(*group)

        with _repository_errors():
            await finish(delete)
