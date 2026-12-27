Changelog
=========

3.2.0 (2026-12-27)
------------------

.. warning::
   **Stop all the servers that share a Redis, upgrade them, and start them again.** Listeners and channels created by an
   older version while a 3.2 server is running are not seen by the 3.2 one: their messages are lost without an error.

   If you go back to an older version, and later upgrade again, call
   :meth:`RedisStorage.rebuild_index() <eric_redis_queues.RedisStorage.rebuild_index>` once.

* Requires eric-sse 3.2
* Loading channels no longer walks the whole database, only its own keys: they are kept in an index, built the first
  time it is needed. Data stored by 3.1 is kept
* A broadcast makes one round trip, instead of one per listener. Loading a channel makes 5, whatever its listeners
* ``RedisQueue.push_async()``, used by ``dispatch_async()`` of channels, needs no threads
* Commands fail with a ``RepositoryError`` if Redis doesn't answer in 5 seconds. They waited forever before. Waiting for
  messages has no limit, as before
* Pushes are no longer retried. After a lost answer the message may have been delivered, and it was sent again
* Writing a channel, a connection, a listener or a queue takes about twice as long in Redis, as it updates the index too,
  but no more round trips. Messages are not affected

3.1.3 (2026-12-26)
------------------

* Python 3.12, 3.13 and 3.14 support, tested in CI
* Removed the ``asyncio`` dependency, an old copy of the standard library module, that was never the one used

3.1.2 (2026-12-13)
------------------

* Works with any eric-sse 3 release from 3.0.1, instead of 3.0.1 only

3.1.1 (2026-11-28)
------------------

* Requires eric-sse 3.0.1
* The error handling contract runs with everything in Redis, as eric-sse 3.0.1 fixes laxertu/eric#53

3.1.0 (2026-11-25)
------------------

* BREAKING: ``RedisStorage``, ``RedisQueue``, ``RedisQueueRepository`` and ``redis_channel_repository_builder`` take
  a ``RedisConnection`` (host, port, db) instead of a ``redis.Redis`` client, and default to a local Redis, database 0.
  Credentials and TLS are not supported. Storages and queues with equal connection data share one client, so one
  connection pool
* BREAKING: ``RedisQueueRepository`` stores queues pickled instead of their ids: queues persisted by 3.0.0 are not
  readable by 3.1.0
* ``RedisQueue`` can be pickled: only its identity (connection data and queue id) is saved, messages stay in Redis
* ``wait_pop()`` runs BLPOP on an async client instead of ``pop()`` in a worker thread: any number of streams can wait
  at once, each holding a Redis connection while waiting. A message popped by a cancelled ``wait_pop()`` is put back
  at the head of its queue

3.0.0 (2026-11-22)
------------------

* Requires eric-sse 3.0.0
* BREAKING: ``RedisConnectionRepository``, ``RedisSSEChannelRepository``, ``RedisListenerRepository``,
  ``RedisQueuesRepository`` and the connection factories are replaced by ``redis_channel_repository_builder``, that
  wires everything to Redis through eric-sse's ``ChannelRepositoryBuilder`` and can be further configured (listeners,
  error handlers) before ``build()``
* BREAKING: ``BlockingRedisQueue`` and ``RedisSSEChannelBlockingQueuesRepository`` removed, see
  `Blocking queues`_ below
* BREAKING: ``RedisConnection`` removed: ``RedisStorage``, ``RedisQueue``, ``RedisQueueRepository`` and
  ``redis_channel_repository_builder`` take a ``redis.Redis`` client, so connection details (credentials, TLS, pool,
  timeouts) are up to the application. The client must not decode responses
* BREAKING: keys layout changed: data persisted by 2.x is not readable by 3.x
* ``RedisStorage`` implements eric-sse 3 ``KvStorage``: prefix searches match ``*``, ``?``, ``[``, ``]`` literally and
  tolerate deletions while results are iterated
* ``RedisQueue`` implements eric-sse 3 ``Queue``: ``pop()`` returns immediately, ``pop(timeout)`` waits up to
  **timeout** seconds with BLPOP, without polling
* Added ``RedisQueueRepository``: it stores queue ids only, and gives loaded queues its client. Deleting a connection
  deletes its queued messages too, instead of leaving them in Redis
* Added integration tests running eric-sse contracts (channel repository, queue, channel, error handling) against a
  real Redis

Blocking queues
~~~~~~~~~~~~~~~

In 2.x, ``BlockingRedisQueue.pop()`` waited until a message was pushed, with no time limit.

**Why it was dropped.** eric-sse 3 requires every queue's ``pop()`` to return immediately, raising
``NoMessagesException`` when empty: waiting is now chosen by the caller, passing a timeout. eric-sse itself relies on
it, so a queue waiting forever on ``pop()``:

* hangs ``AbstractChannel.deliver_next()`` on an empty queue. Stopping the listener, removing the connection or deleting
  the channel can't interrupt it, and it holds a Redis connection meanwhile. Called from async code, it freezes the
  event loop;
* breaks ``DataProcessingChannel.process_queue()``, that pops until the queue is empty: after the last message it
  blocks the event loop forever, and messages already popped are never yielded.

**Same behaviour in 3.0.0.** Use ``RedisQueue``, and wait where you consume. Waits rely on BLPOP, so they
don't poll, and a message pushed while waiting is returned at once.

In async code, wait for the next message without blocking the event loop::

    connection.listener.start()
    while True:
        try:
            msg = await channel.wait_next(connection.id, timeout=5)
        except NoMessagesException:
            continue  # Nothing within 5 seconds: wait again, or check whether to stop
        handle(msg)

or stream messages: ``message_stream`` starts the listener, waits for messages and ends when the listener stops::

    async for event in channel.message_stream(connection.id):
        ...

In sync code, run the same wait, so that the listener and error handlers are notified as with ``deliver_next``::

    connection.listener.start()
    while True:
        try:
            msg = asyncio.run(channel.wait_next(connection.id, timeout=5))
        except NoMessagesException:
            continue
        handle(msg)

or pop from the queue directly, bypassing the channel (listener ``on_message`` and error handlers are not called)::

    msg = connection.queue.pop(timeout=5)

Timeouts replace "forever": a consumer loop that waits again after each timeout behaves as the 2.x blocking queue,
and still gets the chance to stop.

Repositories created with ``RedisSSEChannelBlockingQueuesRepository`` are created with
``redis_channel_repository_builder(SSEChannel, redis_connection).build()``.
