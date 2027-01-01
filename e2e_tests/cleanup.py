"""Deletes every channel persisted by e2e_tests.load, with its connections and messages."""
import asyncio

from e2e_tests.load import build_repository


async def cleanup() -> None:
    repository = build_repository()
    for channel_id in await repository.load_ids():
        await repository.delete(channel_id)


if __name__ == '__main__':
    asyncio.run(cleanup())
