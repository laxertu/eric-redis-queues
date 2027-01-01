"""
Integration tests need a running Redis. Configure it with the environment variables ``REDIS_HOST`` (default
127.0.0.1), ``REDIS_PORT`` (default 6379) and ``REDIS_DB`` (default 15).

Only keys of this library (``eric-redis-queues:*``) are deleted, before each test. Tests are skipped if Redis is
not reachable.
"""
import asyncio
import os
import socket
import threading
import time
from contextlib import contextmanager
from unittest import SkipTest
from unittest.mock import patch

from redis import Redis
from redis.asyncio import Connection
from redis.exceptions import ConnectionError as RedisConnectionError

from eric_redis_queues import PREFIX, RedisConnection, RedisQueue

REDIS_CONNECTION = RedisConnection(
    host=os.environ.get('REDIS_HOST', '127.0.0.1'),
    port=int(os.environ.get('REDIS_PORT', '6379')),
    db=int(os.environ.get('REDIS_DB', '15')),
)
# Blocking, and out of the library: to look at what it does from outside, also when no event loop is running
REDIS_CLIENT = Redis(host=REDIS_CONNECTION.host, port=REDIS_CONNECTION.port, db=REDIS_CONNECTION.db)


def clean_redis() -> None:
    try:
        keys = list(REDIS_CLIENT.scan_iter(match=f'{PREFIX}:*', count=1000))
    except RedisConnectionError as e:
        raise SkipTest(f'Redis not reachable: {e}') from None
    if keys:
        REDIS_CLIENT.delete(*keys)


def count_connections() -> int:
    """Connections to the database of the tests, as others may be using the same Redis."""
    return sum(client['db'] == str(REDIS_CONNECTION.db) for client in REDIS_CLIENT.client_list())


def count_messages(queue: RedisQueue) -> int:
    return REDIS_CLIENT.llen(queue._key)


async def pop_types(queue: RedisQueue) -> list[str]:
    """Pops all its messages, and returns their types."""
    return [(await queue.pop()).type for _ in range(count_messages(queue))]


def busy_redis() -> float:
    """
    Redis is busy for 0.2 seconds: it gets commands, and runs them later. Those sent by a connection that is closed
    meanwhile are run too. Returns the time before which it can't have run any.
    """
    free_at = time.monotonic() + 0.2
    script = 'local start = os.clock() while os.clock() - start < 0.2 do end'
    threading.Thread(target=REDIS_CLIENT.eval, args=(script, 0)).start()
    time.sleep(0.02)
    return free_at


@contextmanager
def round_trips():
    """Yields a list with an item for each request sent to Redis."""
    sent = []
    send = Connection.send_packed_command

    async def record(self, command, check_health=True):
        sent.append(command)
        await send(self, command, check_health)

    with patch.object(Connection, 'send_packed_command', record):
        yield sent


class ClosedClients:
    """Mixin closing the connections of async tests. Python does it from 3.11, as ``asyncio.run`` does in all versions."""

    async def asyncTearDown(self):
        await asyncio.get_running_loop().shutdown_asyncgens()


class RedisFixture(ClosedClients):
    """Mixin cleaning this library's keys before each test."""

    def setUp(self):
        clean_redis()
        super().setUp()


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
