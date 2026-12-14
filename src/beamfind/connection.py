"""The connection layer (Design 5.1): the service's Unix socket, one MCP session
per connection, and the bridge's hello and goodbye.

``serve`` accepts each connection on the listening socket it is given (systemd's, or
the daemon's own, Task 22) and serves it in a task of its own until ``serve`` is
cancelled. The listener stays open: its owner closes it.

**Stopping** (ruling R50): the daemon keeps ``serve`` running while
``app.stop(drain_s)`` drains, so a call made meanwhile still reaches the server and
is refused as the service restarting, and ``bench_safe`` still reaches the workers
(ruling R36); it cancels ``serve`` only after. Cancelling it closes every connection,
each recorded as closed with the lease manager (so each holder's grace starts then).

**The first line** (Global Constraints: connection framing):
- **A hello**, ``{"beamfind_hello": {"session_token": <uuid4>, "label": <text>}}``,
  names the session: a reconnecting bridge presents its token again and keeps its
  leases and grant. The token must be a UUID4 in canonical form and the label 1 to
  ``LABEL_MAX`` characters with no control characters, text that can be written as
  UTF-8. A hello that isn't so is answered with a JSON-RPC error (``-32600``, id
  null) and the connection closes; so is a first line naming ``beamfind_hello`` that
  doesn't parse.
- **A control request**, ``{"beamfind_control": {...}}``, goes to ``control``; its
  answer goes back as one line and the connection closes (Task 22's operations). It
  opens no session.
- **Anything else** is MCP, for a session of its own with a fresh token.

Only the first line opens a connection (ruling R49): its session never changes
after that. A later hello or control request is answered as any line that isn't
JSON-RPC (a parse error) and logged, without its token.

The service's own lines are parsed with the JSON grammar the MCP lines are
(``pydantic_core.from_json``, as ``jsonrpc_message_adapter`` parses): it refuses text
that can't be written out again, such as a lone surrogate, which would otherwise
reach other sessions' replies in a label (review round 1).

**A session's connection** is recorded with the lease manager (``connection_opened``,
awaited, before its first line goes to the server, ruling R42), and
``current_session`` is set in its task before the framing tasks and ``Server.run``
start, so every task the SDK starts has it.

**Framing.** Newline-delimited JSON-RPC, at most ``MAX_LINE`` bytes a line before its
newline, enforced while reading (the reader's limit is ``MAX_LINE + 1``):
- Each line is parsed with ``jsonrpc_message_adapter``. One that doesn't parse is
  answered by the connection itself, through its one writer, with a parse error
  (``-32700``, id null), and nothing goes to the server: the SDK only logs an
  exception it finds on its stream. Blank lines are skipped.
- One writer task writes the server's messages, waiting while the peer's socket is
  full, so a client that doesn't read holds up only its own replies. A message it
  can't serialize fails alone: it is logged, a response's request gets an internal
  error (``-32603``) instead, and the connection goes on.
- A line over ``MAX_LINE`` either way, EOF, or a broken pipe on either side ends
  both framing tasks of that connection and closes it, and nothing else. A last line
  without its newline is dropped. When the server stops, the writer has
  ``FLUSH_S`` to send what it holds.

**A goodbye**, ``{"beamfind_bye": {"session_token": <uuid4>}}``, counts only on a
connection that sent a hello, and only with that hello's token: it ends the
session's grant and leases at once (``arming.revoke_session``,
``leases.session_ended``), the App forgets its stimulus stamps (``forget_writes``),
and it is the last line read. A request that came just before it may still be
running then, so once every handler of the connection has ended the grant is
revoked again: a ``bench_arm`` that came with the goodbye leaves no grant (review
round 1). The lease manager refuses such a request's leases itself. Any other
goodbye is ignored and logged.

**On a close without a goodbye** the lease manager records it (``connection_closed``,
whose grace ends the session's leases), and the session's grace timer starts: after
``GRACE_S`` it ends the session's grant, and the App forgets its stimulus stamps,
unless the lease manager says a connection of the session is open by then. The
lease manager is the one record of a session's connections: the timer asks it when
it fires and keeps no count of its own. A session has at most one timer: a
reconnection cancels it, and a later close replaces it; a timer that was replaced
while it asked does nothing. A timer that fails is logged and ends the session's
grant (failing closed), and nothing else.

**Tokens are never logged, shown or answered.** Sessions appear in the log by
``public_id``, and connections by their own IDs.
"""

import asyncio
import errno
import hmac
import json
import logging
import re
import socket
import struct
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field

import anyio
import anyio.abc
import anyio.to_thread
from mcp.server.lowlevel import Server
from mcp.shared.message import SessionMessage
from mcp_types import (
    INTERNAL_ERROR,
    INVALID_REQUEST,
    PARSE_ERROR,
    ErrorData,
    JSONRPCError,
    JSONRPCResponse,
    jsonrpc_message_adapter,
)
from pydantic_core import from_json

from beamfind import leases
from beamfind.app import App, SessionInfo
from beamfind.bench_tools import LABEL_MAX
from beamfind.server import current_session

log = logging.getLogger(__name__)

HELLO_KEY = "beamfind_hello"
BYE_KEY = "beamfind_bye"
CONTROL_KEY = "beamfind_control"
MAX_LINE = 16 * 1024 * 1024

# Builder's numbers. The grant's grace after a session's last connection closes, as
# the lease manager's (Global Constraints: 300 s); read when each timer starts, so a
# test can shorten it. How long the writer may go on sending once the server has
# stopped, and how long closing a socket may take, before it is cut off. How long to
# wait before accepting again after the process ran out of descriptors or memory, and
# the least time between two warnings about it.
GRACE_S = leases.GRACE_S
FLUSH_S = 5.0
CLOSE_S = 1.0
ACCEPT_RETRY_S = 0.1
ACCEPT_WARN_S = 10.0

# The label of a session whose connection sent no hello.
UNNAMED = "unnamed"
NO_CONTROL = {"error": "no control"}
CONTROL_FAILED = {"error": "internal error (see the service log)"}
BAD_CONTROL = {
    "error": 'a control request is {"beamfind_control": {"op": "<op>"}}, on one line'
}
HELLO_SHAPE = (
    'a hello is {"beamfind_hello": {"session_token": "<uuid4>", "label": "<text>"}}'
)

_PARSE_ERROR = JSONRPCError(
    jsonrpc="2.0", id=None, error=ErrorData(code=PARSE_ERROR, message="Parse error")
)
_LABEL = re.compile(r"[^\x00-\x1f\x7f]+")
# accept() failures that pass: the process or system is short of descriptors or
# memory, or the peer left before it was accepted.
_ACCEPT_AGAIN = frozenset(
    {
        errno.EMFILE,
        errno.ENFILE,
        errno.ENOBUFS,
        errno.ENOMEM,
        errno.ECONNABORTED,
        errno.EPROTO,
        errno.EINTR,
        errno.EAGAIN,
    }
)


class LineTooLong(Exception):
    """A line longer than ``MAX_LINE`` bytes before its newline."""


async def read_line(reader: asyncio.StreamReader) -> bytes | None:
    """The next line without its newline, or None at EOF (a last line without its
    newline is dropped). Raises ``LineTooLong`` past ``MAX_LINE`` bytes: give the
    reader a limit of ``MAX_LINE + 1``, so it holds at most that much of a line."""
    try:
        line = await reader.readuntil(b"\n")
    except asyncio.IncompleteReadError:
        return None
    except asyncio.LimitOverrunError:
        raise LineTooLong() from None
    if len(line) - 1 > MAX_LINE:
        raise LineTooLong()
    return line[:-1]


async def serve(
    listener: socket.socket,
    app: App,
    server: Server,
    control: Callable[[dict], Awaitable[dict]] | None = None,
) -> None:
    """Accept connections on ``listener`` and serve each until this is cancelled (see
    the module docstring). Cancelling it closes every connection, each recorded as
    closed with the lease manager, so cancel it only after ``app.stop`` has drained
    (ruling R50). ``app`` must have started."""
    if app.leases is None:
        raise RuntimeError("start the App before serving connections")
    listener.setblocking(False)
    loop = asyncio.get_running_loop()
    # Accepted sockets whose task hasn't taken them yet: a task cancelled before its
    # first step never runs, so serve closes what it left.
    accepted: set[socket.socket] = set()
    failures = _AcceptFailures()
    try:
        async with anyio.create_task_group() as tg:
            service = _Service(app, server, control, _Graces(app, tg), accepted)
            while True:
                try:
                    sock, _ = await loop.sock_accept(listener)
                except OSError as e:
                    if e.errno not in _ACCEPT_AGAIN:
                        raise
                    failures.failed(e)
                    await anyio.sleep(ACCEPT_RETRY_S)
                    continue
                failures.accepted()
                accepted.add(sock)
                tg.start_soon(service.connection, sock)
    finally:
        for sock in accepted:
            sock.close()


class _AcceptFailures:
    """Accept failures that pass (out of descriptors, say) come in floods: the first
    is a warning, then at most one each ``ACCEPT_WARN_S`` with the count so far, and
    a note when accepting works again."""

    def __init__(self) -> None:
        self._count = 0  # since the last accept that worked
        self._warned_at: float | None = None

    def failed(self, error: OSError) -> None:
        self._count += 1
        now = time.monotonic()
        if self._warned_at is None or now - self._warned_at >= ACCEPT_WARN_S:
            self._warned_at = now
            log.warning(
                "couldn't accept a connection: %s; trying again every %g s (%d failed"
                " attempts so far)",
                error,
                ACCEPT_RETRY_S,
                self._count,
            )

    def accepted(self) -> None:
        if self._count:
            log.warning(
                "accepting connections again after %d failed attempts", self._count
            )
            self._count = 0
            self._warned_at = None


@dataclass(frozen=True)
class _Hello:
    token: str = field(repr=False)
    label: str


@dataclass(frozen=True)
class _BadHello:
    reason: str


@dataclass(frozen=True)
class _Control:
    request: dict | None  # None: not a control request's shape


def _opening(line: bytes) -> _Hello | _BadHello | _Control | None:
    """What a connection's first line opens: a session named by its hello, a refused
    hello, a control request, or (None) MCP. Only a line mentioning ``beamfind_`` is
    parsed here; the MCP framing parses the rest. One naming a hello or a control
    request that doesn't parse is refused as one."""
    if b"beamfind_" not in line:
        return None
    try:
        message = from_json(line)
    except ValueError:
        if f'"{HELLO_KEY}"'.encode() in line:
            return _BadHello("its line isn't valid JSON")
        if f'"{CONTROL_KEY}"'.encode() in line:
            return _Control(None)
        return None
    if not isinstance(message, dict):
        return None
    if HELLO_KEY in message:
        return _hello(message)
    if CONTROL_KEY in message:
        body = message[CONTROL_KEY]
        shaped = len(message) == 1 and isinstance(body, dict)
        return _Control(body if shaped else None)
    return None


def _hello(message: dict) -> _Hello | _BadHello:
    """The hello's token and label, or why it's refused. The reason never repeats
    what was sent: the token is a secret."""
    body = message[HELLO_KEY]
    if (
        len(message) != 1
        or not isinstance(body, dict)
        or set(body) != {"session_token", "label"}
    ):
        return _BadHello(HELLO_SHAPE)
    token, label = body["session_token"], body["label"]
    if not _is_uuid4(token):
        return _BadHello("its session_token must be a UUID4 in canonical form")
    if (
        not isinstance(label, str)
        or len(label) > LABEL_MAX
        or not _LABEL.fullmatch(label)
        or not _writable(label)
    ):
        return _BadHello(
            f"its label must be 1 to {LABEL_MAX} characters, with no control"
            " characters, that can be written as UTF-8"
        )
    return _Hello(token, label)


def _writable(text: str) -> bool:
    """Whether ``text`` can be written as UTF-8 (a lone surrogate can't): a label
    goes into other sessions' replies."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_uuid4(token: object) -> bool:
    if not isinstance(token, str):
        return False
    try:
        parsed = uuid.UUID(token)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == token


def _service_line(line: bytes) -> tuple[str | None, dict | None]:
    """For a line that isn't JSON-RPC: the service's key it carries (a goodbye's, or a
    hello's or control request's out of place), and the line parsed; (None, None) for
    anything else."""
    if b"beamfind_" not in line:
        return None, None
    try:
        message = from_json(line)
    except ValueError:
        return None, None
    if not isinstance(message, dict):
        return None, None
    for key in (BYE_KEY, HELLO_KEY, CONTROL_KEY):
        if key in message:
            return key, message
    return None, None


def _bye_token(message: dict) -> str | None:
    """The token a goodbye names, or None if it isn't a goodbye's shape."""
    body = message[BYE_KEY]
    if (
        len(message) == 1
        and isinstance(body, dict)
        and set(body) == {"session_token"}
        and isinstance(body["session_token"], str)
    ):
        return body["session_token"]
    return None


def _same_token(given: str, token: str) -> bool:
    return hmac.compare_digest(given.encode(), token.encode())


def _peer_uid(sock: socket.socket) -> int | None:
    """The connecting process's uid, from ``SO_PEERCRED``; None on a platform without
    it (macOS) or if it can't be read."""
    option = getattr(socket, "SO_PEERCRED", None)
    if not sys.platform.startswith("linux") or option is None:
        return None
    size = struct.calcsize("3i")
    try:
        credentials = sock.getsockopt(socket.SOL_SOCKET, option, size)
    except OSError:
        return None
    _pid, uid, _gid = struct.unpack("3i", credentials)
    return uid


def _line(message: JSONRPCError | dict) -> bytes:
    if isinstance(message, JSONRPCError):
        text = message.model_dump_json(by_alias=True, exclude_unset=True)
    else:
        text = json.dumps(message, allow_nan=False)
    return text.encode() + b"\n"


async def _close(writer: asyncio.StreamWriter) -> None:
    """Close the connection: at once if anything is still unsent (a peer that doesn't
    read would hold a gentle close open), and waiting at most ``CLOSE_S``."""
    transport = writer.transport
    if transport.get_write_buffer_size():
        transport.abort()
    else:
        writer.close()
    # It is closed either way; wait_closed only reports how.
    with anyio.move_on_after(CLOSE_S, shield=True), suppress(Exception):
        await writer.wait_closed()


class _Graces:
    """Each session's grant grace (module docstring): at most one timer per session,
    in ``serve``'s task group."""

    def __init__(self, app: App, tg: anyio.abc.TaskGroup) -> None:
        self._app = app
        self._tg = tg
        self._timers: dict[str, anyio.CancelScope] = {}  # token -> its timer

    def cancel(self, token: str) -> None:
        """The session connected again, or said goodbye: no grace runs."""
        timer = self._timers.pop(token, None)
        if timer is not None:
            timer.cancel()

    def start(self, info: SessionInfo) -> None:
        """A connection of the session closed: the grace starts again from now."""
        self.cancel(info.token)
        timer = anyio.CancelScope()
        self._timers[info.token] = timer
        try:
            self._tg.start_soon(self._run, info.token, info.public_id, timer)
        except RuntimeError:  # serve has stopped: the service is stopping
            self._timers.pop(info.token, None)

    async def _run(self, token: str, session_id: str, timer: anyio.CancelScope) -> None:
        with timer:
            try:
                await anyio.sleep(GRACE_S)
                await self._grace_over(token, session_id, timer)
            except Exception:
                # Nothing a timer raises reaches serve's task group, which would end
                # every connection; it fails closed for its own session.
                log.exception(
                    "session %s: its grace timer failed; its grant ends", session_id
                )
                if self._timers.get(token) is timer:
                    del self._timers[token]
                try:
                    self._app.arming.revoke_session(token)
                except Exception:
                    log.exception("session %s: couldn't end its grant", session_id)

    async def _grace_over(
        self, token: str, session_id: str, timer: anyio.CancelScope
    ) -> None:
        """The grace has passed: end the grant unless the lease manager says the
        session has a connection open, and unless this timer was replaced meanwhile."""
        try:
            connected = await anyio.to_thread.run_sync(
                self._app.leases.has_open_connection, token
            )
        except Exception:
            log.exception(
                "session %s: couldn't ask whether it has a connection open; its"
                " grant ends",
                session_id,
            )
            connected = False
        if self._timers.get(token) is not timer:
            return  # replaced or cancelled while it asked
        del self._timers[token]
        if connected:
            log.debug("session %s: a connection is open; its grant stays", session_id)
            return
        self._app.arming.revoke_session(token)
        self._app.forget_writes(token)
        log.debug("session %s: its grace ended; its grant (if any) ended", session_id)


class _Service:
    """What every connection shares: the App, the server, the control operations and
    the grace timers."""

    def __init__(
        self,
        app: App,
        server: Server,
        control: Callable[[dict], Awaitable[dict]] | None,
        graces: _Graces,
        accepted: set[socket.socket],
    ) -> None:
        self.app = app
        self.server = server
        self.control = control
        self.graces = graces
        self._accepted = accepted

    async def connection(self, sock: socket.socket) -> None:
        """Serve one accepted socket. Whatever goes wrong ends this connection only."""
        self._accepted.discard(sock)  # this task closes it from here on
        connection_id = uuid.uuid4().hex
        try:
            peer_uid = _peer_uid(sock)
            try:
                reader, writer = await asyncio.open_unix_connection(
                    sock=sock, limit=MAX_LINE + 1
                )
            except BaseException:
                sock.close()
                raise
            try:
                await self._opened(reader, writer, connection_id, peer_uid)
            finally:
                await _close(writer)
        except Exception:
            log.exception("connection %s failed", connection_id)

    async def _opened(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        connection_id: str,
        peer_uid: int | None,
    ) -> None:
        try:
            first = await read_line(reader)
        except LineTooLong:
            log.warning(
                "connection %s: its first line is over %d bytes; closing it",
                connection_id,
                MAX_LINE,
            )
            return
        except OSError as e:
            log.debug(
                "connection %s: closed before its first line: %s", connection_id, e
            )
            return
        if first is None:
            return
        opening = _opening(first)
        if isinstance(opening, _Control):
            await self._control(writer, opening, connection_id)
            return
        if isinstance(opening, _BadHello):
            log.warning(
                "connection %s: refused its hello: %s", connection_id, opening.reason
            )
            refusal = JSONRPCError(
                jsonrpc="2.0",
                id=None,
                error=ErrorData(
                    code=INVALID_REQUEST, message=f"Invalid hello: {opening.reason}"
                ),
            )
            await _write(writer, _line(refusal), connection_id)
            return
        if isinstance(opening, _Hello):
            info = SessionInfo(opening.token, opening.label, connection_id, peer_uid)
            await self._session(reader, writer, info, hello=True, pending=None)
        else:  # MCP from its first line, for a session of its own
            info = SessionInfo(str(uuid.uuid4()), UNNAMED, connection_id, peer_uid)
            await self._session(reader, writer, info, hello=False, pending=first)

    async def _control(
        self, writer: asyncio.StreamWriter, opening: _Control, connection_id: str
    ) -> None:
        if opening.request is None:
            answer = BAD_CONTROL
        elif self.control is None:
            answer = NO_CONTROL
        else:
            try:
                answer = await self.control(opening.request)
                if not isinstance(answer, dict):
                    raise TypeError(f"a control answer is a dict, not {type(answer)}")
                line = _line(answer)
            except Exception:
                log.exception(
                    "connection %s: the control request failed", connection_id
                )
                answer = CONTROL_FAILED
            else:
                await _write(writer, line, connection_id)
                return
        await _write(writer, _line(answer), connection_id)

    async def _session(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        info: SessionInfo,
        hello: bool,
        pending: bytes | None,
    ) -> None:
        """Record the connection, serve it, and record its close: unless it said
        goodbye, when the lease manager and arming have already ended the session."""
        app = self.app
        self.graces.cancel(info.token)
        framing = _Framing(self, reader, writer, info, hello)
        try:
            await anyio.to_thread.run_sync(
                app.leases.connection_opened, info.token, info.connection_id
            )
            log.info(
                "connection %s opened: session %s, %r, peer uid %s",
                info.connection_id,
                info.public_id,
                info.label,
                info.peer_uid,
            )
            await self._serve(framing, info, pending)
        finally:
            if framing.said_bye:
                # Every handler of the connection has ended by now. One that came
                # with the goodbye may have run bench_arm after it: no grant outlives
                # the goodbye (review round 1). It already ended the leases, and the
                # lease manager gives an ended session none.
                app.arming.revoke_session(info.token)
            else:
                with anyio.CancelScope(shield=True):
                    try:
                        await anyio.to_thread.run_sync(
                            app.leases.connection_closed, info.token, info.connection_id
                        )
                    except Exception:
                        log.exception(
                            "connection %s: couldn't record its close",
                            info.connection_id,
                        )
                self.graces.start(info)
                log.info(
                    "connection %s closed: session %s",
                    info.connection_id,
                    info.public_id,
                )

    async def _serve(
        self, framing: _Framing, info: SessionInfo, pending: bytes | None
    ) -> None:
        """Run the server over the connection's framing."""
        reset = current_session.set(info)  # before any task starts: they inherit it
        read_send, read_recv = anyio.create_memory_object_stream[
            SessionMessage | Exception
        ](0)
        write_send, write_recv = anyio.create_memory_object_stream[SessionMessage](0)
        reply_send = write_send.clone()
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(framing.read, read_send, reply_send, pending)
                tg.start_soon(framing.write, write_recv)
                try:
                    await self.server.run(
                        read_recv,
                        write_send,
                        self.server.create_initialization_options(),
                    )
                finally:
                    framing.stop_reading()
                    try:
                        with anyio.move_on_after(FLUSH_S):
                            await framing.written.wait()
                    finally:
                        tg.cancel_scope.cancel()
        finally:
            # A task cancelled before it ran never closed its ends.
            for stream in (read_send, read_recv, write_send, reply_send, write_recv):
                stream.close()
            current_session.reset(reset)


def _serialized(message: object, connection_id: str) -> bytes | None:
    """A message as its line's bytes, without the newline. One that can't be
    serialized fails alone: it is logged, and if it answers a request, that request
    gets an internal error instead; None if there is nothing to send."""
    try:
        return message.model_dump_json(by_alias=True, exclude_unset=True).encode()
    except Exception:
        log.exception(
            "connection %s: couldn't write a message (%s); only it fails",
            connection_id,
            type(message).__name__,
        )
    if not isinstance(message, JSONRPCResponse | JSONRPCError) or message.id is None:
        return None
    error = JSONRPCError(
        jsonrpc="2.0",
        id=message.id,
        error=ErrorData(code=INTERNAL_ERROR, message="Internal error"),
    )
    try:
        return error.model_dump_json(by_alias=True, exclude_unset=True).encode()
    except Exception:
        log.exception("connection %s: couldn't write its error either", connection_id)
        return None


async def _write(writer: asyncio.StreamWriter, line: bytes, connection_id: str) -> None:
    """Write one line before closing; a peer that has gone is no failure."""
    try:
        writer.write(line)
        await writer.drain()
    except OSError as e:
        log.debug("connection %s: couldn't write its last line: %s", connection_id, e)


class _Framing:
    """One connection's lines: the reader passes messages to the server and answers
    lines that don't parse; the writer writes what the server sends."""

    def __init__(
        self,
        service: _Service,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        info: SessionInfo,
        hello: bool,
    ) -> None:
        self._service = service
        self._reader = reader
        self._writer = writer
        self._info = info
        self._hello = hello
        self._reading = anyio.CancelScope()
        self.written = anyio.Event()
        self.said_bye = False

    def stop_reading(self) -> None:
        self._reading.cancel()

    def _cut(self) -> None:
        """End the connection now, both ways."""
        self._writer.transport.abort()
        self._reading.cancel()

    async def read(
        self,
        read_send: anyio.abc.ObjectSendStream[SessionMessage | Exception],
        reply_send: anyio.abc.ObjectSendStream[SessionMessage],
        pending: bytes | None,
    ) -> None:
        cid = self._info.connection_id
        try:
            with self._reading:
                async with read_send, reply_send:
                    line = pending
                    while True:
                        if line is not None and not await self._handle(
                            line, read_send, reply_send
                        ):
                            return
                        line = await read_line(self._reader)
                        if line is None:
                            return
        except LineTooLong:
            log.warning(
                "connection %s: a line over %d bytes; closing it", cid, MAX_LINE
            )
            self._cut()
        except anyio.BrokenResourceError, anyio.ClosedResourceError:
            pass  # the server has stopped reading
        except OSError as e:
            log.debug("connection %s: reading failed: %s", cid, e)
            self._cut()

    async def _handle(
        self,
        line: bytes,
        read_send: anyio.abc.ObjectSendStream[SessionMessage | Exception],
        reply_send: anyio.abc.ObjectSendStream[SessionMessage],
    ) -> bool:
        """Pass one line on, or answer it; False once nothing more is to be read."""
        if not line.strip():
            return True
        try:
            parsed = jsonrpc_message_adapter.validate_json(line, by_name=False)
        except Exception:  # noqa: BLE001 - anything that doesn't parse is answered
            parsed = None
        if parsed is not None:
            await read_send.send(SessionMessage(parsed))
            return True
        key, message = _service_line(line)
        if key == BYE_KEY:
            return not await self._bye(_bye_token(message))
        if key is not None:
            # Only a connection's first line opens it (ruling R49): a later hello
            # never changes its session, and a later control request isn't run.
            log.warning(
                "connection %s (session %s): a %s after the first line is answered as"
                " a line that isn't JSON-RPC; the session stays as it was",
                self._info.connection_id,
                self._info.public_id,
                "hello" if key == HELLO_KEY else "control request",
            )
        else:
            log.debug(
                "connection %s: answered a line that isn't JSON-RPC with a parse error",
                self._info.connection_id,
            )
        await reply_send.send(SessionMessage(_PARSE_ERROR))
        return True

    async def _bye(self, token: str | None) -> bool:
        """A goodbye: True if it ended this connection's session."""
        info = self._info
        if not self._hello:
            why = "on a connection that sent no hello"
        elif token is None:
            why = "that isn't a goodbye's shape"
        elif not _same_token(token, info.token):
            why = "naming another session"
        else:
            await self._end_session()
            return True
        log.warning(
            "connection %s (session %s): ignored a goodbye %s",
            info.connection_id,
            info.public_id,
            why,
        )
        return False

    async def _end_session(self) -> None:
        """The bridge said goodbye: its grant and leases end at once."""
        app = self._service.app
        info = self._info
        self._service.graces.cancel(info.token)
        app.arming.revoke_session(info.token)
        try:
            await anyio.to_thread.run_sync(app.leases.session_ended, info.token)
        except Exception:
            # Its close is then recorded as any other's, and its grace ends the rest.
            log.exception("session %s: couldn't end its leases", info.public_id)
            return
        app.forget_writes(info.token)
        self.said_bye = True
        log.info(
            "session %s said goodbye on connection %s: its leases and grant ended",
            info.public_id,
            info.connection_id,
        )

    async def write(
        self, write_recv: anyio.abc.ObjectReceiveStream[SessionMessage]
    ) -> None:
        cid = self._info.connection_id
        try:
            async with write_recv:
                async for item in write_recv:
                    data = _serialized(item.message, cid)
                    if data is None:
                        continue
                    if len(data) > MAX_LINE:
                        log.warning(
                            "connection %s: a reply of %d bytes is over the %d-byte"
                            " line limit; closing the connection",
                            cid,
                            len(data),
                            MAX_LINE,
                        )
                        self._cut()
                        return
                    self._writer.write(data + b"\n")
                    await self._writer.drain()
        except OSError as e:
            log.debug("connection %s: writing failed: %s", cid, e)
            self._cut()
        finally:
            self.written.set()
