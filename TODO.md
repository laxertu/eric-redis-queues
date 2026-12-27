# TODO

## Connections per waiting stream

Each waiting `wait_pop()` holds a Redis connection (BLPOP). If that becomes a limit (`maxclients`, 10000 by default),
consider Pub/Sub wake-ups (one connection per process, tried on branch history of #12). Measure first with the
planned eric-api Locust scenarios.

## Redis with credentials or TLS

`RedisConnection` only carries host, port and db: queues and storages can't use
a Redis requiring a password or TLS. Add fields (e.g. username, password, ssl) if needed. Keep in mind that queues are
pickled with their `RedisConnection`, so a password would be stored in Redis.

## Found while making it async (3.2.0)

Bugs and risks:

- **Versions before 3.2 on the same database go unnoticed**: they don't update the index of keys, so the listeners they add
  are not seen, without an error. Only the docs warn about it.
- **Messages pushed to a deleted queue stay in Redis forever**, in a list that nobody reads or deletes. It happens when a
  process dispatches to a connection that another one deleted. An expiry time on the lists would limit it.
- **Waiting for messages has no timeout**: if Redis hangs without closing the connection, `wait_pop()` waits until it is
  back, whatever its own timeout. *(read only)*

Performance:

- **`push_async` costs more CPU than `push`**: with a local Redis, eric-api dispatches are about 8% slower than when it called
  `push` on the event loop. Profile the async client and its connection pool first.
- **Deleting a queue takes 3 round trips**, as `RedisQueueRepository.delete` loads it to know the key of its messages. With
  them, deleting a connection takes 5. See `persist()` and `delete()` in eric's `TODO.md`.

Pending:

- `TIMEOUT_SECONDS` and `MAX_ASYNC_PUSHES` are constants: make them configurable if somebody needs it.
