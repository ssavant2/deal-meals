"""Copy data in both directions between two connections."""

import asyncio

CHUNK_SIZE = 64 * 1024


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy until the sender is done, then tell the receiver that no more will come."""
    while data := await reader.read(CHUNK_SIZE):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


def close_quietly(writer: asyncio.StreamWriter) -> None:
    """Close a connection that may already be broken."""
    try:
        writer.close()
    except (OSError, RuntimeError):
        # RuntimeError: the event loop is already shutting down
        pass


async def relay(
    reader_a: asyncio.StreamReader,
    writer_a: asyncio.StreamWriter,
    reader_b: asyncio.StreamReader,
    writer_b: asyncio.StreamWriter,
) -> None:
    """Connect A and B until both are done or one of them breaks."""
    copies = [
        asyncio.ensure_future(_copy(reader_a, writer_b)),
        asyncio.ensure_future(_copy(reader_b, writer_a)),
    ]
    try:
        await asyncio.gather(*copies)
    except OSError:
        # Normal when a browser tab or website closes the connection abruptly
        pass
    finally:
        for copy in copies:
            copy.cancel()
        close_quietly(writer_a)
        close_quietly(writer_b)


def relay_to(open_target):
    """Return a connection handler that forwards each client to a new target connection.

    open_target is a function that opens the target and returns (reader, writer).
    """
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            target_reader, target_writer = await open_target()
        except OSError:
            close_quietly(writer)
            return
        await relay(reader, writer, target_reader, target_writer)

    return handle
