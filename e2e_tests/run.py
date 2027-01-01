"""
Consumer side of a two-process check: loads a channel persisted by e2e_tests.load and delivers its messages.

Usage: python -m e2e_tests.run <channel id> <connection id>
"""
import asyncio
import sys

from eric_sse.exception import InvalidConnectionException, ItemNotFound, NoMessagesException

from e2e_tests.load import build_repository


async def run(channel_id: str, connection_id: str) -> int:
    """Returns the exit status."""
    try:
        channel = await build_repository().load_one(channel_id)
        connection = channel.get_connection(connection_id)
    except ItemNotFound:
        print('Invalid channel id')
        return 1
    except InvalidConnectionException:
        print('Invalid connection id')
        return 1

    connection.listener.start()
    while True:
        try:
            msg = await channel.wait_next(connection_id, 1)  # Waits up to 1 second for each message
        except NoMessagesException:
            print('done')
            return 0
        print('DELIVERED', msg.type, msg.payload)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(1)
    sys.exit(asyncio.run(run(*sys.argv[1:])))
