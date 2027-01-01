# TODO

## Connections per waiting stream

Each pop that waits for messages holds a Redis connection (BLPOP). If that becomes a limit (`maxclients`, 10000 by default),
consider Pub/Sub wake-ups (one connection per process, tried on branch history of #12). Measure first with the
planned eric-api Locust scenarios.

## Redis with credentials or TLS

`RedisConnection` only carries host, port and db: queues and storages can't use
a Redis requiring a password or TLS. Add fields (e.g. username, password, ssl) if needed. Keep in mind that queues are
pickled with their `RedisConnection`, so a password would be stored in Redis.

## Found while making it async (3.2.0 and 4.0.0)

Bugs and risks:

- **Versions before 3.2 on the same database go unnoticed**: they don't update the index of keys, so the listeners they add
  are not seen, without an error. Only the docs warn about it.
- **Messages pushed to a deleted queue stay in Redis forever**, in a list that nobody reads or deletes. It happens when a
  process dispatches to a connection that another one deleted. An expiry time on the lists would limit it.
- **Deleting a channel whose queues are `ReliableQueue` leaves messages in Redis**, both the waiting ones and those in
  flight: `RedisQueueRepository` only creates and deletes plain `RedisQueue`.
- **A message is lost if the connection is cut, or the event loop shuts down, between BLPOP and its answer.** Moving it to
  another list in the same command (LMOVE, BLMOVE) would avoid it, if something puts back the messages left there.
- **Cancelled calls take longer to end if Redis is down**, as their retries go on: up to 14 seconds, in theory.

Performance:

- **A cancelled pop takes up to a second to end**, as it waits for the running BLPOP. `CLIENT UNBLOCK`, from another
  connection, would end it at once.
- **A new `RedisStorage` prefix walks the whole database once**, to build its index. Don't use a prefix per queue, e.g. for
  the messages in flight of a `ReliableQueue`: share a `RedisStorage`, with a `PrefixedStorage` for each queue.

Pending:

- `TIMEOUT_SECONDS`, `WAIT_SLICE_SECONDS` and `MAX_CONNECTIONS` are constants: make them configurable if somebody needs it.
