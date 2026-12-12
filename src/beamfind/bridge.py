"""beamfind-bridge (Design 5.1): Claude Code's stdio MCP server, run over SSH as
``ssh -T <host> '~/.local/bin/beamfind-bridge'`` (the shim install.sh writes). It
relays newline-delimited JSON-RPC between its stdin and stdout and the service's Unix
socket, and hides the service's restarts.

**Standard library only** (Global Constraints): it runs as ``python -I -m
beamfind.bridge`` without the service's dependencies, so it keeps its own copies
of the values it shares with the connection layer (``MAX_LINE`` and the keys).

**Options.** The socket is ``--socket``, else ``$BEAMFIND_SOCKET``, else
``$XDG_RUNTIME_DIR/beamfind/mcp.sock``. ``--reconnect-limit SECONDS`` (default
``RECONNECT_LIMIT_S``) bounds each outage.

**Threads.** One owner thread (the caller of ``main``) holds the socket and its
generation, the requests in flight, the synthetic replies and the order of lines to
stdout. A stdin reader hands it lines one at a time (a queue of size 1), so a slow or
absent service holds stdin back instead of the bridge buffering it. A socket reader
per connection feeds it the service's lines, tagged with the connection's generation,
so nothing from an older connection is ever forwarded. The reader closes its socket
when it ends; the owner only shuts it down.

**Start.** The first line on every connection is the hello, ``{"beamfind_hello":
{"session_token": <uuid4>, "label": "bridge"}}``, with a token made at start and
kept for the bridge's life, so a reconnection keeps the session's leases and grant.
Then lines pass both ways, each written whole (stdout with ``os.write``, so there is
no buffer to flush).

**Client lines** are read with ``readline(MAX_LINE + 1)``: a longer line is an error
(exit 1); a last line without its newline is dropped, as the service drops one. A
JSON object with a ``beamfind_hello``, ``beamfind_bye`` or ``beamfind_control`` key
is dropped: only the bridge speaks for the session.

**Tracking.** Each client request (a JSON-RPC request the service would read as one)
is ``unsent`` until its write starts, ``possibly sent`` from then, and ``answered``
(no longer tracked) when the service's response passes. The client's ``initialize``
requests and ``notifications/initialized`` line are recorded, and the last
``initialize`` that got a result, with its protocol version, is the one replayed.
The session is in the handshake era once the client has sent ``initialize``,
otherwise in the 2026-07-28 era.

**When the connection closes or fails:**
1. Nothing more is forwarded. The client line waiting in the queue stays there.
   (A write that fails leaves the socket shut down; lines the service sent before
   its end still pass, and its end is the reader's EOF.)
2. Each ``possibly sent`` request gets exactly one response and is never forwarded
   again: a ``tools/call`` a tool error saying the call may or may not have run
   (with ``"resultType": "complete"`` on the 2026-07-28 era), anything else an
   internal error. A later cancellation of one of them is dropped.
3. The old connection's lines are ignored from then on.
4. The bridge reconnects, waiting ``BACKOFF_FIRST_S`` and doubling to
   ``BACKOFF_MAX_S`` between attempts. The limit covers the connect, the hello and
   the replay.
5. The hello again, with the same token.
6. If an ``initialize`` succeeded, it is sent again as
   ``beamfind-bridge-replay-<n>``; every other line from the service is dropped
   until its response, which must be a result naming the same protocol version
   (else exit 1) and is dropped too. Then ``notifications/initialized``.
7. Forwarding resumes, the waiting line first.
8. Past the limit: exit 1.

**Exit.** On stdin EOF (or a client that stops reading stdout) the bridge says
goodbye, ``{"beamfind_bye": {"session_token": <uuid4>}}``, if it has a working
connection, and exits 0; without one it exits 0 at once and the service's grace
ends the session. Every other exit with a working connection (a client line over the
limit, a failed replay, the limit passing during a replay) says goodbye too before
exiting 1: the client's session can't come back after the bridge exits, since
Claude Code starts a new bridge, with a new token. The goodbye is never sent on a
reconnect.

**The token is a secret** (ruling R43): it goes only into the hello and the goodbye,
and nothing the bridge prints names it.
"""

import argparse
import json
import math
import os
import select
import socket
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass

# Shared with the connection layer (beamfind.connection), which the bridge can't
# import.
HELLO_KEY = "beamfind_hello"
BYE_KEY = "beamfind_bye"
CONTROL_KEY = "beamfind_control"
SERVICE_KEYS = (HELLO_KEY, BYE_KEY, CONTROL_KEY)
MAX_LINE = 16 * 1024 * 1024

LABEL = "bridge"
REPLAY_PREFIX = "beamfind-bridge-replay-"
RESTARTED_CALL = (
    "Beamfind restarted; this call may or may not have run: check bench_status"
)
RESTARTED = "Beamfind restarted"
INTERNAL_ERROR = -32603
INITIALIZED = b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'

# Builder's numbers (Global Constraints): how long an outage may last, covering a
# 60 s drain, systemd's 90 s stop timeout and a restart; the reconnect backoff; the
# longest one connect may take (a full backlog makes it wait); and how much is read
# at a time.
RECONNECT_LIMIT_S = 150.0
BACKOFF_FIRST_S = 0.2
BACKOFF_MAX_S = 2.0
CONNECT_S = 5.0
READ_CHUNK = 64 * 1024

# A request's states (module docstring: tracking).
UNSENT = "unsent"
POSSIBLY_SENT = "possibly sent"
ANSWERED = "answered"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="beamfind-bridge",
        description=(
            "Relay MCP between stdin/stdout and the Beamfind service's socket,"
            " reconnecting when the service restarts."
        ),
    )
    parser.add_argument(
        "--socket",
        metavar="PATH",
        help=(
            "the service's socket (default: $BEAMFIND_SOCKET, else"
            " $XDG_RUNTIME_DIR/beamfind/mcp.sock)"
        ),
    )
    parser.add_argument(
        "--reconnect-limit",
        type=_seconds,
        default=RECONNECT_LIMIT_S,
        metavar="SECONDS",
        help=(
            "how long an outage may last (reconnecting, saying hello and replaying"
            f" the handshake) before the bridge exits 1 (default {RECONNECT_LIMIT_S:g})"
        ),
    )
    args = parser.parse_args(argv)
    path = socket_path(args.socket, os.environ)
    if path is None:
        parser.error(
            "no socket: give --socket, or set BEAMFIND_SOCKET or XDG_RUNTIME_DIR"
        )
    return _Bridge(path, args.reconnect_limit).run()


def socket_path(option: str | None, environ: Mapping[str, str]) -> str | None:
    """The socket to use: the option, else ``$BEAMFIND_SOCKET``, else
    ``$XDG_RUNTIME_DIR/beamfind/mcp.sock``; an empty value counts as unset."""
    if option:
        return option
    if environ.get("BEAMFIND_SOCKET"):
        return environ["BEAMFIND_SOCKET"]
    if environ.get("XDG_RUNTIME_DIR"):
        return os.path.join(environ["XDG_RUNTIME_DIR"], "beamfind", "mcp.sock")
    return None


def _seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {text!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(
            f"must be a positive number of seconds: {text!r}"
        )
    return value


def _say(text: str) -> None:
    """A note on stderr (Claude Code keeps it in its MCP log). Never the token."""
    if sys.stderr is None:  # print would fall back to stdout, the client's stream
        return
    with suppress(OSError, ValueError):
        print(f"beamfind-bridge: {text}", file=sys.stderr, flush=True)


class _LineReader:
    """Lines from ``read(n)`` (which returns b"" at EOF), as ``io``'s
    ``readline(limit)``: at most ``limit`` bytes, up to and including the first
    newline; shorter without a newline only at EOF; b"" once nothing is left."""

    def __init__(self, read: Callable[[int], bytes]) -> None:
        self._read = read
        self._buffer = bytearray()
        self._eof = False

    def readline(self, limit: int) -> bytes:
        searched = 0
        while True:
            end = self._buffer.find(b"\n", searched, limit)
            if end >= 0:
                return self._take(end + 1)
            if len(self._buffer) >= limit:
                return self._take(limit)
            if self._eof:
                return self._take(len(self._buffer))
            searched = len(self._buffer)
            data = self._read(READ_CHUNK)
            if data:
                self._buffer += data
            else:
                self._eof = True

    def _take(self, count: int) -> bytes:
        line = bytes(self._buffer[:count])
        del self._buffer[:count]
        return line


# What the owner waits for (``_Inbox.next``).
@dataclass(frozen=True)
class _ClientLine:
    line: bytes


@dataclass(frozen=True)
class _ClientEnd:
    error: str | None  # None: stdin ended; else why the bridge must exit 1


@dataclass(frozen=True)
class _ServerLine:
    generation: int
    line: bytes | None  # None: that connection has ended


class _Inbox:
    """Where the readers leave lines for the owner. The client's side holds one line
    (a queue of size 1): the stdin reader waits while it's full. The service's side
    is a queue in order; it holds only what the service sent, which is bounded by what
    the client asked."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._line: bytes | None = None
        self._end: _ClientEnd | None = None
        self._server: deque[_ServerLine] = deque()

    def put_client(self, line: bytes) -> None:
        with self._condition:
            while self._line is not None:
                self._condition.wait()
            self._line = line
            self._condition.notify_all()

    def end_client(self, error: str | None) -> None:
        with self._condition:
            self._end = _ClientEnd(error)
            self._condition.notify_all()

    def put_server(self, generation: int, line: bytes | None) -> None:
        with self._condition:
            self._server.append(_ServerLine(generation, line))
            self._condition.notify_all()

    def next(
        self, until: float | None, take_client: bool
    ) -> _ServerLine | _ClientLine | _ClientEnd | None:
        """The next thing for the owner, or None at ``until`` (monotonic; None: no
        limit). The service's lines come first. A client line is taken only with
        ``take_client``; the end of stdin comes after the waiting line when taking
        them, and at once otherwise."""
        with self._condition:
            while True:
                if self._server:
                    return self._server.popleft()
                if take_client and self._line is not None:
                    line, self._line = self._line, None
                    self._condition.notify_all()
                    return _ClientLine(line)
                if self._end is not None and (self._line is None or not take_client):
                    return self._end
                if until is None:
                    self._condition.wait()
                else:
                    remaining = until - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._condition.wait(remaining)


@dataclass
class _Request:
    """A client request the bridge has taken from stdin."""

    id: int | str
    method: str
    state: str = UNSENT


class _ClientGone(Exception):
    """Stdout can't be written: the client has gone."""


_RETRY = object()  # the new connection ended before forwarding could resume


class _Bridge:
    """The owner (module docstring). ``run`` returns the exit status."""

    def __init__(
        self, path: str, limit: float, stdin: int = 0, stdout: int = 1
    ) -> None:
        self._path = path
        self._limit = limit
        self._stdin = stdin
        self._stdout = stdout
        token = str(uuid.uuid4())
        # The only places the token goes.
        self._hello = _hello(token)
        self._bye = json.dumps({BYE_KEY: {"session_token": token}}).encode() + b"\n"
        self._inbox = _Inbox()
        # The connection: the socket the hello went on, while it's usable.
        self._sock: socket.socket | None = None
        self._generation = 0
        self._broken = False  # a write failed: waiting for the reader's end
        # Tracking (module docstring).
        self._requests: dict[tuple[str, int | str], _Request] = {}
        self._resolved: set[tuple[str, int | str]] = set()  # given a synthetic reply
        self._handshake = False  # the client sent initialize
        self._initializing: dict[tuple[str, int | str], dict] = {}
        self._replay: dict | None = None  # the initialize that got a result
        self._replay_version: object = None
        self._initialized: bytes | None = None
        self._replays = 0

    def run(self) -> int:
        threading.Thread(target=self._read_stdin, name="stdin", daemon=True).start()
        try:
            deadline = time.monotonic() + self._limit
            after_loss = False
            while True:
                outcome = self._connect(deadline, after_loss)
                if outcome is not None:
                    return outcome
                outcome = self._forward()
                if outcome is not None:
                    return outcome
                deadline = time.monotonic() + self._limit
                after_loss = True
        except _ClientGone:
            return self._leave(0)

    # --- Connecting ---------------------------------------------------------------

    def _connect(self, deadline: float, after_loss: bool) -> int | None:
        """Connect, say hello and replay the handshake; None once forwarding can
        resume, else the exit status."""
        delays = _backoff()
        if after_loss:
            outcome = self._idle(min(time.monotonic() + next(delays), deadline))
            if outcome is not None:
                return outcome
        reported = False
        while True:
            if time.monotonic() >= deadline:
                _say(
                    f"gave up: no working connection to {self._path} within"
                    f" {self._limit:g} s"
                )
                return self._leave(1)
            sock, error = self._open(deadline)
            if sock is not None:
                outcome = self._start(sock, deadline)
                if outcome is not _RETRY:
                    if outcome is None and (after_loss or reported):
                        _say("connected to the service again")
                    return outcome
            elif not reported:
                _say(
                    f"can't connect to {self._path} ({error}); trying again for up to"
                    f" {self._limit:g} s"
                )
                reported = True
            outcome = self._idle(min(time.monotonic() + next(delays), deadline))
            if outcome is not None:
                return outcome

    def _open(self, deadline: float) -> tuple[socket.socket | None, OSError | None]:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(max(min(deadline - time.monotonic(), CONNECT_S), 0.01))
            sock.connect(self._path)
            sock.settimeout(None)
        except OSError as e:
            sock.close()
            return None, e
        return sock, None

    def _start(self, sock: socket.socket, deadline: float) -> object:
        """A new connection: the hello, and the replay if the session had a
        handshake. None once forwarding can resume, ``_RETRY`` if the connection
        ended first, else the exit status."""
        self._generation += 1
        self._sock = sock
        self._broken = False
        threading.Thread(
            target=self._read_socket,
            args=(sock, self._generation),
            name=f"socket-{self._generation}",
            daemon=True,
        ).start()
        if not self._write(self._hello):
            self._drop()
            return _RETRY
        if self._replay is None:
            return None
        self._replays += 1
        replay_id = f"{REPLAY_PREFIX}{self._replays}"
        if not self._write(_json_line(self._replay | {"id": replay_id})):
            self._drop()
            return _RETRY
        outcome = self._await_replay(replay_id, deadline)
        if outcome is not None:
            return outcome
        if not self._write(self._initialized or INITIALIZED):
            self._drop()
            return _RETRY
        return None

    def _await_replay(self, replay_id: str, deadline: float) -> object:
        """Wait for the replayed initialize's response, dropping every other line
        from the service; None if it matches the first one."""
        generation = self._generation
        while True:
            event = self._inbox.next(until=deadline, take_client=False)
            if event is None:
                _say(
                    "gave up: the service didn't answer the replayed initialize within"
                    f" {self._limit:g} s"
                )
                return self._leave(1)
            if isinstance(event, _ClientEnd):
                return self._end(event)
            if isinstance(event, _ClientLine) or event.generation != generation:
                continue
            if event.line is None:
                self._drop()
                return _RETRY
            message = _parse(event.line)
            if not _is_response(message) or message["id"] != replay_id:
                continue
            answer = message.get("result")
            if "error" in message or not isinstance(answer, dict):
                _say("the service refused the replayed initialize; exiting")
                return self._leave(1)
            version = answer.get("protocolVersion")
            if version != self._replay_version:
                _say(
                    "the replayed initialize negotiated another protocol version"
                    f" ({_show(version)}, not {_show(self._replay_version)}); exiting"
                )
                return self._leave(1)
            return None

    def _idle(self, until: float) -> int | None:
        """Wait until ``until`` with no connection, watching for the end of stdin;
        the client's line waits. None at ``until``, else the exit status."""
        while True:
            event = self._inbox.next(until=until, take_client=False)
            if event is None:
                return None
            if isinstance(event, _ClientEnd):
                return self._end(event)
            # A line from a connection that has ended: ignored.

    # --- Forwarding ---------------------------------------------------------------

    def _forward(self) -> int | None:
        """Relay lines until the connection ends (None) or the bridge must exit."""
        generation = self._generation
        while True:
            event = self._inbox.next(until=None, take_client=not self._broken)
            if isinstance(event, _ClientEnd):
                return self._end(event)
            if isinstance(event, _ClientLine):
                self._from_client(event.line)
            elif event.generation != generation:
                continue
            elif event.line is None:
                self._lost()
                return None
            else:
                self._from_service(event.line)

    def _from_client(self, line: bytes) -> None:
        message = _parse(line)
        if isinstance(message, dict):
            if any(key in message for key in SERVICE_KEYS):
                _say(
                    "dropped a beamfind_ record from the client: only the bridge"
                    " speaks for the session"
                )
                return
            if self._cancels_resolved(message):
                return
        request = _request(message)
        if request is not None:
            key = _key(request.id)
            self._resolved.discard(key)
            self._requests[key] = request
            self._initializing.pop(key, None)  # the ID now names this request
            if request.method == "initialize":
                self._handshake = True
                self._initializing[key] = message
            request.state = POSSIBLY_SENT  # from the moment its write starts
        elif _is_notification(message, "notifications/initialized"):
            self._initialized = line
        if not self._write(line):
            # Lines the service sent before the end still pass; the reader's end
            # (its EOF, since the socket is shut down) resolves what was in flight.
            self._broken = True
            self._shutdown(self._sock)

    def _cancels_resolved(self, message: dict) -> bool:
        """A cancellation of a request that already got its synthetic response."""
        if message.get("method") != "notifications/cancelled" or "id" in message:
            return False
        params = message.get("params")
        if not isinstance(params, dict):
            return False
        key = _key(params.get("requestId"))
        return key is not None and key in self._resolved

    def _from_service(self, line: bytes) -> None:
        message = _parse(line)
        if _is_response(message):
            key = _key(message["id"])
            if key is not None:
                request = self._requests.pop(key, None)
                if request is None and (
                    key in self._resolved or _is_replay_id(message["id"])
                ):
                    # Answered already (never a second response), or a replay's
                    # (never the client's).
                    return
                if request is not None:
                    request.state = ANSWERED
                initialize = self._initializing.pop(key, None)
                answer = message.get("result")
                if (
                    initialize is not None
                    and "error" not in message
                    and isinstance(answer, dict)
                ):
                    self._replay = initialize
                    self._replay_version = answer.get("protocolVersion")
        self._emit(line)

    def _lost(self) -> None:
        """The connection has ended: answer what may have reached it, once each."""
        self._drop()
        in_flight = [
            (key, request)
            for key, request in self._requests.items()
            if request.state == POSSIBLY_SENT
        ]
        self._requests.clear()
        self._initializing.clear()
        for key, request in in_flight:
            request.state = ANSWERED
            self._resolved.add(key)
        _say(
            "lost the connection to the service; reconnecting"
            + (
                f" ({len(in_flight)} request(s) in flight answered)"
                if in_flight
                else ""
            )
        )
        for _, request in in_flight:
            self._emit(_restarted(request, self._handshake))

    # --- Ending -------------------------------------------------------------------

    def _end(self, event: _ClientEnd) -> int:
        if event.error is not None:
            _say(f"{event.error}; exiting")
            return self._leave(1)
        return self._leave(0)

    def _leave(self, status: int) -> int:
        """Exit with ``status``, saying goodbye first if the connection works."""
        if self._sock is not None and not self._broken:
            self._write(self._bye)
            self._shutdown(self._sock)
        return status

    # --- I/O ----------------------------------------------------------------------

    def _write(self, data: bytes) -> bool:
        """Send ``data`` to the service; False if the connection failed."""
        try:
            self._sock.sendall(data)
        except OSError:
            return False
        return True

    def _emit(self, line: bytes) -> None:
        """Write one whole line to stdout."""
        view = memoryview(line)
        while view:
            try:
                written = os.write(self._stdout, view)
            except BlockingIOError:
                select.select([], [self._stdout], [])
                continue
            except OSError as e:
                raise _ClientGone() from e
            view = view[written:]

    def _drop(self) -> None:
        """Stop using the connection; its reader ends and closes it."""
        sock, self._sock = self._sock, None
        self._broken = False
        self._shutdown(sock)

    @staticmethod
    def _shutdown(sock: socket.socket | None) -> None:
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def _read_stdin(self) -> None:
        reader = _LineReader(self._read_fd)
        while True:
            try:
                line = reader.readline(MAX_LINE + 1)
            except OSError:
                line = b""
            if line.endswith(b"\n"):
                self._inbox.put_client(line)
            elif len(line) > MAX_LINE:
                self._inbox.end_client(
                    f"a line from the client is over {MAX_LINE} bytes"
                )
                return
            else:  # EOF; a last line without its newline is dropped
                self._inbox.end_client(None)
                return

    def _read_fd(self, size: int) -> bytes:
        while True:
            try:
                return os.read(self._stdin, size)
            except BlockingIOError:
                select.select([self._stdin], [], [])

    def _read_socket(self, sock: socket.socket, generation: int) -> None:
        reader = _LineReader(sock.recv)
        try:
            while True:
                line = reader.readline(MAX_LINE + 1)
                if not line.endswith(b"\n"):
                    if len(line) > MAX_LINE:
                        _say(f"a line from the service is over {MAX_LINE} bytes")
                    return
                self._inbox.put_server(generation, line)
        except OSError:
            return
        finally:
            self._inbox.put_server(generation, None)
            sock.close()


def _hello(token: str) -> bytes:
    hello = {HELLO_KEY: {"session_token": token, "label": LABEL}}
    return json.dumps(hello).encode() + b"\n"


def _backoff() -> Iterator[float]:
    delay = BACKOFF_FIRST_S
    while True:
        yield delay
        delay = min(delay * 2, BACKOFF_MAX_S)


def _parse(line: bytes) -> object:
    """The line's JSON value, or None if it isn't JSON in UTF-8."""
    try:
        return json.loads(line.decode("utf-8"))
    except UnicodeDecodeError, ValueError, RecursionError:
        return None


def _key(request_id: object) -> tuple[str, int | str] | None:
    """A request ID as a dict key (1 and "1" differ), or None if it isn't one:
    JSON-RPC IDs here are integers or strings."""
    if type(request_id) is int:
        return ("int", request_id)
    if type(request_id) is str:
        return ("str", request_id)
    return None


def _request(message: object) -> _Request | None:
    """The request a message is, as the service would read it, or None."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return None
    method = message.get("method")
    params = message.get("params")
    if (
        not isinstance(method, str)
        or _key(message.get("id")) is None
        or not (params is None or isinstance(params, dict))
    ):
        return None
    return _Request(message["id"], method)


def _is_replay_id(request_id: object) -> bool:
    return isinstance(request_id, str) and request_id.startswith(REPLAY_PREFIX)


def _is_notification(message: object, method: str) -> bool:
    return (
        isinstance(message, dict)
        and message.get("method") == method
        and "id" not in message
    )


def _is_response(message: object) -> bool:
    return (
        isinstance(message, dict)
        and "id" in message
        and "method" not in message
        and ("result" in message or "error" in message)
    )


def _restarted(request: _Request, handshake: bool) -> bytes:
    """The one response a request in flight at a restart gets."""
    if request.method == "tools/call":
        result: dict = {
            "content": [{"type": "text", "text": RESTARTED_CALL}],
            "isError": True,
        }
        if not handshake:
            result["resultType"] = "complete"  # the 2026-07-28 era requires it
        return _json_line({"jsonrpc": "2.0", "id": request.id, "result": result})
    error = {"code": INTERNAL_ERROR, "message": RESTARTED}
    return _json_line({"jsonrpc": "2.0", "id": request.id, "error": error})


def _json_line(message: dict) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


def _show(value: object) -> str:
    """A value from the service, short, for a note."""
    text = json.dumps(value) if isinstance(value, str | None) else type(value).__name__
    return text if len(text) <= 40 else text[:37] + "..."


if __name__ == "__main__":
    sys.exit(main())
