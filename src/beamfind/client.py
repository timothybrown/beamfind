"""A client transport for the service's Unix socket (Task 21), for the SDK's
``Client``: ``Client(UnixSocketTransport(path, hello), mode=...)``. Tests and the
``beamfind`` CLI use it; Claude Code reaches the service through the bridge.

It frames lines as the service does (``connection``): newline-delimited JSON-RPC, at
most ``MAX_LINE`` bytes a line. ``hello`` is the body of the hello line,
``{"session_token": <uuid4>, "label": <text>}``, sent before anything else so the
connection belongs to that session; with None the service gives the connection a
session of its own. With ``goodbye`` (which needs a hello), the last line before the
connection closes is the goodbye, ``{"beamfind_bye": {"session_token": <the
hello's>}}``, so the session's leases and grant end at once rather than after the
service's grace (Task 21); the ``beamfind`` CLI's sessions say it (Task 24). A
connection that has already failed gets none. The token is never shown: the
transport's repr leaves the hello out.

Each line from the service is parsed into a ``SessionMessage``; one that doesn't
parse is passed on as its exception, as the SDK's own transports do. A line from the
service over ``MAX_LINE``, EOF, or a failed write ends the connection, and the
session sees its read stream end.
"""

import asyncio
import json
import logging
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from pathlib import Path

import anyio
import anyio.abc
from mcp.client._transport import TransportStreams
from mcp.shared.message import SessionMessage
from mcp_types import jsonrpc_message_adapter

from beamfind.connection import BYE_KEY, HELLO_KEY, MAX_LINE, LineTooLong, read_line

log = logging.getLogger(__name__)

# How long closing the socket may take before it is cut off.
CLOSE_S = 1.0


class UnixSocketTransport:
    """See the module docstring. An instance connects once."""

    def __init__(
        self, path: Path, hello: dict | None = None, *, goodbye: bool = False
    ) -> None:
        if goodbye and hello is None:
            raise ValueError("a goodbye names the hello's session: give a hello")
        self.path = Path(path)
        self._hello = None if hello is None else dict(hello)
        self._goodbye = goodbye
        self._connection: AbstractAsyncContextManager[TransportStreams] | None = None

    def __repr__(self) -> str:
        return f"UnixSocketTransport({str(self.path)!r})"

    async def __aenter__(self) -> TransportStreams:
        if self._connection is not None:
            raise RuntimeError("a UnixSocketTransport connects once; make another")
        self._connection = self._connect()
        return await self._connection.__aenter__()

    async def __aexit__(self, *exc_info) -> bool | None:
        assert self._connection is not None
        return await self._connection.__aexit__(*exc_info)

    @asynccontextmanager
    async def _connect(self):
        reader, writer = await asyncio.open_unix_connection(
            str(self.path), limit=MAX_LINE + 1
        )
        read_send, read_recv = anyio.create_memory_object_stream[
            SessionMessage | Exception
        ](0)
        write_send, write_recv = anyio.create_memory_object_stream[SessionMessage](0)
        try:
            if self._hello is not None:
                writer.write(json.dumps({HELLO_KEY: self._hello}).encode() + b"\n")
                await writer.drain()
            async with anyio.create_task_group() as tg:
                tg.start_soon(_receive, reader, writer, read_send)
                tg.start_soon(_send, writer, write_recv)
                try:
                    yield read_recv, write_send
                finally:
                    tg.cancel_scope.cancel()
        finally:
            for stream in (read_send, read_recv, write_send, write_recv):
                stream.close()
            if self._goodbye:
                await _say_goodbye(writer, self._hello["session_token"])
            await _close(writer)


async def _receive(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    read_send: anyio.abc.ObjectSendStream[SessionMessage | Exception],
) -> None:
    try:
        async with read_send:
            while True:
                line = await read_line(reader)
                if line is None:
                    return
                if not line.strip():
                    continue
                try:
                    message = jsonrpc_message_adapter.validate_json(line, by_name=False)
                except Exception as e:  # noqa: BLE001 - the session sees it
                    await read_send.send(e)
                    continue
                await read_send.send(SessionMessage(message))
    except LineTooLong:
        log.warning("the service sent a line over %d bytes; closing", MAX_LINE)
        writer.transport.abort()
    except anyio.BrokenResourceError, anyio.ClosedResourceError:
        pass  # the session has stopped reading
    except OSError as e:
        log.debug("reading from the service failed: %s", e)
        writer.transport.abort()


async def _send(
    writer: asyncio.StreamWriter,
    write_recv: anyio.abc.ObjectReceiveStream[SessionMessage],
) -> None:
    try:
        async with write_recv:
            async for item in write_recv:
                data = item.message.model_dump_json(by_alias=True, exclude_unset=True)
                writer.write(data.encode() + b"\n")
                await writer.drain()
    except OSError as e:
        # The reader then sees the connection end, and so does the session.
        log.debug("writing to the service failed: %s", e)
        writer.transport.abort()


async def _say_goodbye(writer: asyncio.StreamWriter, token: str) -> None:
    """The goodbye, after everything the session sent, unless the connection has
    already failed (the service's grace then ends the session). Bounded by
    ``CLOSE_S``, and done even if the caller is cancelled."""
    if writer.transport.is_closing():
        return
    line = json.dumps({BYE_KEY: {"session_token": token}}).encode() + b"\n"
    with anyio.move_on_after(CLOSE_S, shield=True), suppress(OSError):
        writer.write(line)
        await writer.drain()


async def _close(writer: asyncio.StreamWriter) -> None:
    transport = writer.transport
    if transport.get_write_buffer_size():
        transport.abort()
    else:
        writer.close()
    # It is closed either way; wait_closed only reports how.
    with anyio.move_on_after(CLOSE_S, shield=True), suppress(Exception):
        await writer.wait_closed()
