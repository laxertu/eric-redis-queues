# TODO

## Connections per waiting stream

Each waiting `wait_pop()` holds a Redis connection (BLPOP). If that becomes a limit (`maxclients`, 10000 by default),
consider Pub/Sub wake-ups (one connection per process, tried on branch history of #12). Measure first with the
planned eric-api Locust scenarios.

## Redis with credentials or TLS

`RedisConnection` only carries host, port and db: queues and storages can't use
a Redis requiring a password or TLS. Add fields (e.g. username, password, ssl) if needed. Keep in mind that queues are
pickled with their `RedisConnection`, so a password would be stored in Redis.

## Python 3.12 to 3.14 support (3.1.3)

Nothing in the code requires `<3.12`: on 2026-12-13 the test suite passed on 3.12, 3.13 and 3.14, with the limit and the
`asyncio` dependency removed.

- `pyproject.toml`: `requires-python = ">=3.10"`.
- `pyproject.toml`: drop the `asyncio` dependency, a deprecated backport: the standard library module is the one used.
- Update `poetry.lock`.
- Add 3.12, 3.13 and 3.14 to `.github/workflows/tests.yml`.
- Changelog, version (also in `docs/source/conf.py`) and generated docs.

Release it as 3.1.3, not 3.2.0: eric-api 2.2.1 requires `<3.2`. Then eric-api can follow, see its `TODO.md`.
