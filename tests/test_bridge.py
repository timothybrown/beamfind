"""The bridge, beamfind-bridge (Task 23): Claude Code's stdio server, relaying JSON
lines between its stdin and stdout and the service's socket, hiding restarts.

- **Subprocesses.** Each test runs the bridge as Claude Code would (through SSH):
  ``python -I -m beamfind.bridge --socket <path>``, speaking JSON lines on its
  stdin and stdout (``BridgeProcess``).
- **The service** is ``FakeService``: a JSON-line server on a Unix socket at
  ``short_socket_path`` (macOS limits a socket's path to 104 bytes) that the test
  drives line by line. ``restart`` stands in for the service restarting: it closes
  every connection and the listener, removes the socket file, and binds a new
  listener at the same path, after ``gap_s`` if given.
- **Secrets.** Tests that read the session token from the hello check, at the end,
  that it appears nowhere in the bridge's stdout or stderr (ruling R43).
"""

import ast
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path

import mcp_types._v2025_11_25 as v2025
import mcp_types._v2026_07_28 as v2026
import pytest
from hello_fixture import bye_line, hello_line
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    PROTOCOL_VERSION_META_KEY,
    JSONRPCError,
    JSONRPCResponse,
    jsonrpc_message_adapter,
)

from beamfind import bridge, connection

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_SOURCE = ROOT / "src" / "beamfind" / "bridge.py"
BRIDGE = [sys.executable, "-I", "-m", "beamfind.bridge"]
WAIT_S = 10.0  # real seconds to wait for a line, a connection or an exit
QUIET_S = 0.3  # how long "nothing arrives" is watched for

HANDSHAKE_VERSION = "2025-11-25"
RESTARTED_CALL = (
    "Beamfind restarted; this call may or may not have run: check bench_status"
)
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def json_line(message: dict) -> bytes:
    return json.dumps(message).encode() + b"\n"


def initialize(request_id: object = 0) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {
            "protocolVersion": HANDSHAKE_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "claude-code", "version": "2.1.341"},
        },
    }


def initialize_result(request_id: object, version: str = HANDSHAKE_VERSION) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "beamfind", "version": "0.1.0"},
        },
    }


def tools_call(request_id: object, modern: bool = False, **arguments) -> dict:
    """A ``tools/call`` of bench_status; on the 2026-07-28 era with its envelope."""
    params: dict = {"name": "bench_status", "arguments": arguments}
    if modern:
        params["_meta"] = {
            PROTOCOL_VERSION_META_KEY: "2026-07-28",
            CLIENT_CAPABILITIES_META_KEY: {},
        }
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": params,
    }


def request(request_id: object, method: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method}


def result(request_id: object, **fields) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": fields}


def cancelled(request_id: object) -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": request_id, "reason": "user"},
    }


def replay_of(request_id: str) -> dict:
    """The bridge's replay of ``initialize()``: the same request, its own ID."""
    return initialize() | {"id": request_id}


class Peer:
    """One accepted connection, read line by line by the test."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._buffer = bytearray()
        self.lines: list[bytes] = []  # every line read, without its newline

    def line(self, timeout: float = WAIT_S) -> bytes:
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("no line from the bridge in time")
            self.sock.settimeout(remaining)
            try:
                data = self.sock.recv(1 << 16)
            except TimeoutError:
                raise AssertionError("no line from the bridge in time") from None
            if not data:
                raise AssertionError(
                    f"the bridge closed the connection; unread {bytes(self._buffer[:200])!r}"
                )
            self._buffer += data
        end = self._buffer.index(b"\n")
        line = bytes(self._buffer[:end])
        del self._buffer[: end + 1]
        self.lines.append(line)
        return line

    def message(self, timeout: float = WAIT_S) -> dict:
        return json.loads(self.line(timeout))

    def quiet(self, seconds: float = QUIET_S) -> None:
        """Nothing more arrives within ``seconds``, and the connection stays open."""
        deadline = time.monotonic() + seconds
        while (remaining := deadline - time.monotonic()) > 0:
            assert b"\n" not in self._buffer, (
                f"unexpected {bytes(self._buffer[:200])!r}"
            )
            self.sock.settimeout(remaining)
            try:
                data = self.sock.recv(1 << 16)
            except TimeoutError:
                break
            assert data, "the bridge closed the connection"
            self._buffer += data
        assert b"\n" not in self._buffer, f"unexpected {bytes(self._buffer[:200])!r}"

    def rest(self, timeout: float = WAIT_S) -> list[bytes]:
        """Every line until the bridge closes the connection."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("the bridge didn't close the connection in time")
            self.sock.settimeout(remaining)
            try:
                data = self.sock.recv(1 << 16)
            except TimeoutError:
                continue
            except ConnectionResetError:
                data = b""
            if not data:
                break
            self._buffer += data
        *lines, tail = bytes(self._buffer).split(b"\n")
        assert tail == b"", f"a last line without its newline: {tail[:200]!r}"
        self._buffer.clear()
        self.lines += lines
        return lines

    def read_bytes(self, count: int) -> bytes:
        data = bytearray(self._buffer[:count])
        del self._buffer[:count]
        self.sock.settimeout(WAIT_S)
        while len(data) < count:
            chunk = self.sock.recv(count - len(data))
            assert chunk, "the bridge closed the connection"
            data += chunk
        return bytes(data)

    def send(self, message: dict | bytes) -> None:
        data = message if isinstance(message, bytes) else json_line(message)
        self.sock.settimeout(WAIT_S)
        self.sock.sendall(data)

    def close(self) -> None:
        self.sock.close()


class FakeService:
    """A JSON-line server on a Unix socket, standing in for the service."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.peers: list[Peer] = []
        self._listener: socket.socket | None = None
        self.start()

    def start(self) -> None:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.path))
        listener.listen(8)
        self._listener = listener

    def accept(self, timeout: float = WAIT_S) -> Peer:
        assert self._listener is not None
        self._listener.settimeout(timeout)
        try:
            sock, _ = self._listener.accept()
        except TimeoutError:
            raise AssertionError("the bridge didn't connect in time") from None
        peer = Peer(sock)
        self.peers.append(peer)
        return peer

    def stop(self) -> None:
        """The service dies: every connection closes and the socket file goes."""
        for peer in self.peers:
            peer.close()
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        with suppress(FileNotFoundError):
            self.path.unlink()

    def restart(self, gap_s: float = 0.0) -> None:
        self.stop()
        time.sleep(gap_s)
        self.start()


class BridgeProcess:
    """The bridge as a subprocess: lines to its stdin, lines from its stdout."""

    def __init__(self, path: Path | None, *options: str, env: dict | None = None):
        argv = [
            *BRIDGE,
            *(["--socket", str(path)] if path is not None else []),
            *options,
        ]
        self.process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.received: list[bytes] = []  # every stdout line, without its newline
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._stderr = bytearray()
        self._threads = [
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _read_stdout(self) -> None:
        with suppress(OSError, ValueError):
            for line in self.process.stdout:
                self.received.append(line.rstrip(b"\n"))
                self._lines.put(line)
        self._lines.put(None)

    def _read_stderr(self) -> None:
        with suppress(OSError, ValueError):
            while chunk := self.process.stderr.read1(4096):
                self._stderr += chunk

    @property
    def stderr(self) -> str:
        return self._stderr.decode(errors="replace")

    def write(self, data: bytes) -> None:
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def send(self, message: dict) -> None:
        self.write(json_line(message))

    def line(self, timeout: float = WAIT_S) -> bytes:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(
                f"no line from the bridge; stderr: {self.stderr}"
            ) from None
        if line is None:
            self._lines.put(None)
            raise AssertionError(f"the bridge closed its stdout; stderr: {self.stderr}")
        assert line.endswith(b"\n"), line[-200:]
        return line[:-1]

    def message(self, timeout: float = WAIT_S) -> dict:
        return json.loads(self.line(timeout))

    def quiet(self, seconds: float = QUIET_S) -> None:
        with suppress(queue.Empty):
            line = self._lines.get(timeout=seconds)
            raise AssertionError(f"unexpected output {line!r}")

    def close_stdin(self) -> None:
        with suppress(BrokenPipeError):
            self.process.stdin.close()

    def wait(self, timeout: float = WAIT_S) -> int:
        try:
            return self.process.wait(timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(
                f"the bridge didn't exit; stderr: {self.stderr}"
            ) from None

    def finish(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        for thread in self._threads:
            thread.join(WAIT_S)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            with suppress(OSError):
                stream.close()

    def assert_secret(self, token: str) -> None:
        """The session token is nowhere in what the bridge wrote (R43)."""
        assert token not in self.stderr
        assert not any(token.encode() in line for line in self.received)


@pytest.fixture
def service(short_socket_path):
    fake = FakeService(short_socket_path)
    try:
        yield fake
    finally:
        fake.stop()


@pytest.fixture
def start_bridge(short_socket_path):
    """``start(*options, path=…, env=…)`` runs a bridge on ``short_socket_path`` (or
    ``path``); every bridge started is killed at teardown if it's still running."""
    started: list[BridgeProcess] = []

    def start(*options: str, path: Path | None = short_socket_path, env=None):
        process = BridgeProcess(path, *options, env=env)
        started.append(process)
        return process

    try:
        yield start
    finally:
        for process in started:
            process.finish()


def hello_token(peer: Peer) -> str:
    """The token in the bridge's hello, which must be the connection's first line
    and exactly the fixture's form."""
    line = peer.line()
    token = json.loads(line)["beamfind_hello"]["session_token"]
    assert line + b"\n" == hello_line(token, "bridge")
    return token


def handshake(client: BridgeProcess, peer: Peer, request_id: object = 0) -> None:
    """The handshake era's initialize, its result and the initialized notification."""
    client.send(initialize(request_id))
    assert peer.message() == initialize(request_id)
    peer.send(initialize_result(request_id))
    assert client.message() == initialize_result(request_id)
    client.send(INITIALIZED)
    assert peer.message() == INITIALIZED


def accept_replay(service: FakeService, token: str, number: int = 1) -> Peer:
    """Accept the reconnected bridge: its hello with the same token, then the replayed
    initialize (answered) and the initialized notification."""
    peer = service.accept()
    assert hello_token(peer) == token
    replay_id = f"beamfind-bridge-replay-{number}"
    assert peer.message() == replay_of(replay_id)
    peer.send(initialize_result(replay_id))
    assert peer.message() == INITIALIZED
    return peer


def round_trip(client: BridgeProcess, peer: Peer, request_id: object) -> list[dict]:
    """Send a ping through and answer it. Returns every message the client got up to
    and including the ping's reply."""
    client.send(request(request_id, "ping"))
    assert peer.message() == request(request_id, "ping")
    peer.send(result(request_id))
    got = []
    while True:
        message = client.message()
        got.append(message)
        if message.get("id") == request_id:
            return got


def ids(messages: list[dict]) -> list[object]:
    return [message.get("id") for message in messages]


# --- Packaging -----------------------------------------------------------------------


def test_imports_only_stdlib():
    """Imported by a fresh, isolated interpreter, the bridge brings in the standard
    library and nothing else of the package; its source imports nothing else even
    lazily."""
    code = (
        "import sys; before = set(sys.modules); import beamfind.bridge; "
        "print('\\n'.join(sorted(set(sys.modules) - before)))"
    )
    run = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    imported = run.stdout.split()
    ours = [name for name in imported if name.split(".")[0] == "beamfind"]
    assert ours == ["beamfind", "beamfind.bridge"]
    foreign = [
        name
        for name in imported
        if name.split(".")[0] not in sys.stdlib_module_names | {"beamfind"}
    ]
    assert foreign == []

    tree = ast.parse(BRIDGE_SOURCE.read_text())
    named = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            named |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative imports"
            named.add(node.module.split(".")[0])
    assert named <= sys.stdlib_module_names


def test_runs_as_a_module(tmp_path):
    run = subprocess.run(
        [*BRIDGE, "--help"],
        check=False,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=WAIT_S,
    )
    assert run.returncode == 0, run.stderr
    assert "--socket" in run.stdout
    assert "--reconnect-limit" in run.stdout


def test_constants_match_the_service():
    """The bridge can't import the connection layer (it would bring its
    dependencies), so it keeps its own copies of the shared values."""
    assert bridge.MAX_LINE == connection.MAX_LINE
    assert bridge.HELLO_KEY == connection.HELLO_KEY
    assert bridge.BYE_KEY == connection.BYE_KEY
    assert bridge.CONTROL_KEY == connection.CONTROL_KEY
    assert bridge.RECONNECT_LIMIT_S == 150


@pytest.mark.parametrize("limit", ["0", "-1", "nan", "inf", "soon"])
def test_a_bad_reconnect_limit_is_refused(limit):
    run = subprocess.run(
        [*BRIDGE, "--socket", "/nonexistent", "--reconnect-limit", limit],
        check=False,
        capture_output=True,
        text=True,
        timeout=WAIT_S,
        stdin=subprocess.DEVNULL,
    )
    assert run.returncode == 2
    assert "--reconnect-limit" in run.stderr


def test_the_socket_path_comes_from_the_option_then_the_environment():
    runtime = {"XDG_RUNTIME_DIR": "/run/user/1000"}
    both = runtime | {"BEAMFIND_SOCKET": "/tmp/x.sock"}
    assert bridge.socket_path("/a.sock", both) == "/a.sock"
    assert bridge.socket_path(None, both) == "/tmp/x.sock"
    assert bridge.socket_path(None, runtime) == "/run/user/1000/beamfind/mcp.sock"
    assert bridge.socket_path(None, {"BEAMFIND_SOCKET": "", **runtime}) == (
        "/run/user/1000/beamfind/mcp.sock"
    )
    assert bridge.socket_path(None, {}) is None


def test_no_socket_anywhere_exits_2():
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("BEAMFIND_SOCKET", "XDG_RUNTIME_DIR")
    }
    run = subprocess.run(
        BRIDGE,
        check=False,
        capture_output=True,
        text=True,
        timeout=WAIT_S,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    assert run.returncode == 2
    assert "BEAMFIND_SOCKET" in run.stderr


def test_the_environment_names_the_socket(service, start_bridge):
    env = os.environ | {"BEAMFIND_SOCKET": str(service.path)}
    client = start_bridge(path=None, env=env)
    hello_token(service.accept())
    client.close_stdin()
    assert client.wait() == 0


# --- Starting ------------------------------------------------------------------------


def test_hello_first_matches_fixture(service, start_bridge):
    """The first line is the hello, exactly as the service reads it, with a fresh
    canonical UUID4 for each bridge and the label "bridge"."""
    first = start_bridge()
    second = start_bridge()
    tokens = [hello_token(service.accept()), hello_token(service.accept())]
    for token in tokens:
        assert uuid.UUID(token).version == 4
        assert str(uuid.UUID(token)) == token
    assert tokens[0] != tokens[1]
    for client in (first, second):
        client.close_stdin()
        assert client.wait() == 0
        for token in tokens:
            client.assert_secret(token)


def test_waits_for_the_service_at_start(short_socket_path, start_bridge):
    """With no service yet, the bridge keeps trying (holding the client's lines) until
    one answers."""
    client = start_bridge()
    client.send(initialize())
    time.sleep(0.5)
    service = FakeService(short_socket_path)
    try:
        peer = service.accept()
        token = hello_token(peer)
        assert peer.message() == initialize()
        peer.send(initialize_result(0))
        assert client.message() == initialize_result(0)
        client.assert_secret(token)
    finally:
        service.stop()


# --- Relaying ------------------------------------------------------------------------


@pytest.mark.parametrize("size", [100 * 1024, 1024 * 1024])
def test_long_line_passes(service, start_bridge, size):
    client = start_bridge()
    peer = service.accept()
    hello_token(peer)
    call = tools_call(1, pad="x" * size)
    client.send(call)
    assert peer.line() + b"\n" == json_line(call)
    reply = result(1, content=[{"type": "text", "text": "y" * size}], isError=False)
    peer.send(reply)
    assert client.line() + b"\n" == json_line(reply)


def test_a_line_of_exactly_the_limit_passes(service, start_bridge):
    client = start_bridge()
    peer = service.accept()
    hello_token(peer)
    frame = json_line(tools_call(1, pad=""))
    pad = bridge.MAX_LINE - (len(frame) - 1)
    line = json_line(tools_call(1, pad="x" * pad))
    assert len(line) == bridge.MAX_LINE + 1  # the limit, and its newline
    writer = threading.Thread(target=client.write, args=(line,), daemon=True)
    writer.start()
    assert peer.line(timeout=30) + b"\n" == line
    writer.join(WAIT_S)


def test_a_line_over_the_limit_exits_1(service, start_bridge):
    """The client's line is never sent; the bridge says goodbye and exits 1."""
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    client.send(request(1, "ping"))
    assert peer.message() == request(1, "ping")

    def write():
        with suppress(BrokenPipeError):
            client.write(b"x" * (bridge.MAX_LINE + 1))

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    assert client.wait(timeout=30) == 1
    writer.join(WAIT_S)
    assert str(bridge.MAX_LINE) in client.stderr
    assert peer.rest() == [bye_line(token)[:-1]]
    client.assert_secret(token)


def test_partial_lines_and_bursts(service, start_bridge):
    """A line written in pieces arrives whole; a burst of lines arrives in order, both
    ways."""
    client = start_bridge()
    peer = service.accept()
    hello_token(peer)
    line = json_line(request(1, "ping"))
    client.write(line[:7])
    time.sleep(0.1)
    client.write(line[7:20])
    time.sleep(0.1)
    client.write(line[20:])
    assert peer.message() == request(1, "ping")

    burst = [request(n, "tools/list") for n in range(2, 302)]
    client.write(b"".join(json_line(message) for message in burst))
    assert [peer.message() for _ in burst] == burst
    replies = [result(message["id"], tools=[]) for message in burst]
    peer.send(b"".join(json_line(reply) for reply in replies))
    assert [client.message() for _ in replies] == replies


def test_control_records_from_the_client_are_dropped(service, start_bridge):
    """Only the bridge speaks for the session: a client's hello, goodbye or control
    request never reaches the service, even inside another message."""
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    other = str(uuid.uuid4())
    client.write(hello_line(other, "intruder"))
    client.write(bye_line(other))
    client.write(bye_line(token))  # even one naming the real session
    client.send({"beamfind_control": {"op": "idle"}})
    client.send(request(5, "ping") | {"beamfind_bye": {"session_token": other}})
    client.send(request(6, "ping"))
    assert peer.message() == request(6, "ping")
    peer.send(result(6))
    assert client.message() == result(6)
    client.quiet()
    client.close_stdin()
    assert client.wait() == 0
    assert peer.rest() == [bye_line(token)[:-1]]
    assert len(peer.lines) == 3  # the hello, the ping and the goodbye


def test_bye_on_stdin_eof(service, start_bridge):
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    client.close_stdin()
    assert client.wait() == 0
    assert peer.rest() == [bye_line(token)[:-1]]
    client.assert_secret(token)


def test_a_last_line_without_its_newline_is_dropped(service, start_bridge):
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    client.write(json_line(request(1, "ping"))[:-1])
    client.close_stdin()
    assert client.wait() == 0
    assert peer.rest() == [bye_line(token)[:-1]]


# --- Losing the service ----------------------------------------------------------------


@pytest.mark.parametrize("era", ["handshake", "2026-07-28"])
def test_in_flight_tools_call_gets_a_valid_result_in_each_era(
    service, start_bridge, era
):
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    modern = era == "2026-07-28"
    if not modern:
        handshake(client, peer)
    client.send(tools_call(7, modern=modern))
    assert peer.message() == tools_call(7, modern=modern)
    service.restart()

    line = client.line()
    message = jsonrpc_message_adapter.validate_json(line, by_name=False)
    assert isinstance(message, JSONRPCResponse)
    assert message.id == 7
    model = v2026.CallToolResult if modern else v2025.CallToolResult
    call_result = model.model_validate(message.result, by_name=False)
    assert call_result.is_error is True
    assert [block.text for block in call_result.content] == [RESTARTED_CALL]
    if modern:
        assert call_result.result_type == "complete"
    else:
        assert "resultType" not in message.result
    assert json.loads(line) == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {
            "content": [{"type": "text", "text": RESTARTED_CALL}],
            "isError": True,
        }
        | ({"resultType": "complete"} if modern else {}),
    }

    if modern:
        peer = service.accept()
        assert hello_token(peer) == token
        peer.quiet()  # nothing is replayed on this era
    else:
        peer = accept_replay(service, token)
    assert ids(round_trip(client, peer, 8)) == [8]
    client.assert_secret(token)


def test_two_outstanding_ids_each_resolved_once(service, start_bridge):
    """A tools/call and another request in flight each get one response (a tool error
    and an internal error) and are never sent to the new service."""
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    client.send(tools_call(1))
    client.send(request("two", "tools/list"))
    assert peer.message() == tools_call(1)
    assert peer.message() == request("two", "tools/list")
    service.restart()

    first, second = client.message(), client.message()
    assert first["id"] == 1 and first["result"]["isError"] is True
    assert second == {
        "jsonrpc": "2.0",
        "id": "two",
        "error": {"code": -32603, "message": "Beamfind restarted"},
    }
    assert isinstance(
        jsonrpc_message_adapter.validate_python(second, by_name=False), JSONRPCError
    )
    peer = accept_replay(service, token)
    assert ids(round_trip(client, peer, 3)) == [3]  # nothing more for 1 or "two"
    assert len(peer.lines) == 4  # hello, replay, initialized, the ping
    client.assert_secret(token)


def test_partial_write_resolved_once_and_never_resent(service, start_bridge):
    """The service closes in the middle of reading a request's line: the request gets
    exactly one response, and the new service never receives its ID. The client's
    next line, waiting while the write was stuck, is held and goes to the new
    service."""
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    big = tools_call(1, pad="x" * (4 * 1024 * 1024))
    client.send(big)  # more than the socket holds: the bridge's write is stuck
    client.send(request(2, "tools/list"))
    start = peer.read_bytes(1000)
    assert start == json_line(big)[:1000]
    service.restart()

    response = client.message()
    assert response["id"] == 1 and response["result"]["isError"] is True
    peer = accept_replay(service, token)
    assert peer.message() == request(2, "tools/list")
    peer.send(result(2, tools=[]))
    assert client.message() == result(2, tools=[])
    assert ids(round_trip(client, peer, 3)) == [3]
    assert not any(b'"id": 1' in line or b'"id":1' in line for line in peer.lines)
    client.assert_secret(token)


def test_a_reply_read_before_the_close_is_forwarded(service, start_bridge):
    """A request the service answered before dying gets that answer, not a second
    one."""
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    client.send(tools_call(1))
    assert peer.message() == tools_call(1)
    reply = result(1, content=[{"type": "text", "text": "done"}], isError=False)
    peer.send(reply)
    service.restart()
    assert client.message() == reply
    peer = accept_replay(service, token)
    assert ids(round_trip(client, peer, 2)) == [2]


def test_death_before_the_initialize_reply(service, start_bridge):
    """An initialize with no reply yet gets -32603 and isn't replayed."""
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    client.send(initialize())
    assert peer.message() == initialize()
    service.restart()
    assert client.message() == {
        "jsonrpc": "2.0",
        "id": 0,
        "error": {"code": -32603, "message": "Beamfind restarted"},
    }
    peer = service.accept()
    assert hello_token(peer) == token
    peer.quiet()
    # The ID now names another request: its result doesn't make the lost initialize
    # one that succeeded, so the next restart still replays nothing.
    assert ids(round_trip(client, peer, 0)) == [0]
    service.restart()
    peer = service.accept()
    assert hello_token(peer) == token
    peer.quiet()
    client.send(initialize(1))
    assert peer.message() == initialize(1)
    client.assert_secret(token)


def test_replays_initialize_and_hides_reply(service, start_bridge):
    """After a restart the bridge says hello with the same token, replays the
    client's initialize under its own ID and swallows the reply; the client sees
    nothing of it. Each restart's replay has the next number, and no goodbye is ever
    sent on a reconnect."""
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    for number in (1, 2):
        service.restart()
        peer = accept_replay(service, token, number)
        assert ids(round_trip(client, peer, f"after-{number}")) == [f"after-{number}"]
    assert not any(b"replay" in line for line in client.received)
    for each in service.peers:
        assert not any(b"beamfind_bye" in line for line in each.lines)
    client.close_stdin()
    assert client.wait() == 0
    assert peer.rest() == [bye_line(token)[:-1]]
    client.assert_secret(token)


def test_lines_before_the_replay_reply_are_dropped(service, start_bridge):
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    service.restart()
    peer = service.accept()
    assert hello_token(peer) == token
    assert peer.message() == replay_of("beamfind-bridge-replay-1")
    peer.send({"jsonrpc": "2.0", "method": "notifications/message", "params": {}})
    peer.send(result(0, stale=True))
    peer.send(initialize_result("beamfind-bridge-replay-1"))
    assert peer.message() == INITIALIZED
    assert ids(round_trip(client, peer, 1)) == [1]


def test_death_during_the_replay_reconnects_again(service, start_bridge):
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    service.restart()
    peer = service.accept()
    assert hello_token(peer) == token
    assert peer.message() == replay_of("beamfind-bridge-replay-1")
    service.restart()  # before it answers
    peer = accept_replay(service, token, 2)
    assert ids(round_trip(client, peer, 1)) == [1]


@pytest.mark.parametrize(
    "reply",
    [
        {
            "jsonrpc": "2.0",
            "id": "beamfind-bridge-replay-1",
            "error": {"code": -32603, "message": "no"},
        },
        initialize_result("beamfind-bridge-replay-1", version="2025-06-18"),
        {"jsonrpc": "2.0", "id": "beamfind-bridge-replay-1", "result": []},
    ],
    ids=["error", "another-version", "not-a-result"],
)
def test_failed_replay_exits_1(service, start_bridge, reply):
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    service.restart()
    peer = service.accept()
    assert hello_token(peer) == token
    assert peer.message() == replay_of("beamfind-bridge-replay-1")
    peer.send(reply)
    assert client.wait() == 1
    assert "initialize" in client.stderr
    assert not any(b"replay" in line for line in client.received)
    client.assert_secret(token)


def test_client_line_during_backoff_waits_for_replay(service, start_bridge):
    """A tools/call written while the service is away waits, and arrives only after
    the replayed handshake."""
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    service.stop()
    time.sleep(0.3)
    client.send(tools_call(1))
    time.sleep(0.5)  # the bridge is backing off
    service.start()
    peer = service.accept()
    assert hello_token(peer) == token
    assert peer.message() == replay_of("beamfind-bridge-replay-1")
    peer.quiet()  # nothing passes the replay
    peer.send(initialize_result("beamfind-bridge-replay-1"))
    assert peer.message() == INITIALIZED
    assert peer.message() == tools_call(1)
    peer.send(result(1, content=[], isError=False))
    assert client.message() == result(1, content=[], isError=False)
    client.assert_secret(token)


def test_cancellation_for_a_resolved_request_is_dropped(service, start_bridge):
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    client.send(tools_call(1))
    assert peer.message() == tools_call(1)
    service.restart()
    assert client.message()["id"] == 1
    peer = accept_replay(service, token)
    client.send(cancelled(1))
    client.send(cancelled(9))  # one the bridge knows nothing of passes
    assert peer.message() == cancelled(9)
    # A new request may reuse the ID; a cancellation of it then passes.
    client.send(tools_call(1))
    assert peer.message() == tools_call(1)
    client.send(cancelled(1))
    assert peer.message() == cancelled(1)


def test_eof_during_backoff_exits_0(service, start_bridge):
    client = start_bridge()
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    client.send(tools_call(1))
    assert peer.message() == tools_call(1)
    service.stop()
    assert client.message()["id"] == 1
    client.send(tools_call(2))  # held: never sent, never answered
    time.sleep(0.3)
    began = time.monotonic()
    client.close_stdin()
    assert client.wait() == 0
    assert time.monotonic() - began < 2.0  # at once, not after the limit
    client.assert_secret(token)


def test_gives_up_after_limit(service, start_bridge):
    client = start_bridge("--reconnect-limit", "1")
    peer = service.accept()
    token = hello_token(peer)
    handshake(client, peer)
    service.stop()
    began = time.monotonic()
    assert client.wait() == 1
    assert 0.8 < time.monotonic() - began < 5.0
    assert "gave up" in client.stderr
    client.assert_secret(token)


def test_gives_up_at_start_after_limit(short_socket_path, start_bridge):
    began = time.monotonic()
    client = start_bridge("--reconnect-limit", "1")
    assert client.wait() == 1
    assert 0.8 < time.monotonic() - began < 5.0
    assert "gave up" in client.stderr


# --- In-process parts --------------------------------------------------------------


def test_stdin_waits_while_a_line_is_held():
    """The stdin reader hands lines over one at a time: while the owner hasn't taken
    a line, the next one waits, so an absent service holds stdin back."""
    inbox = bridge._Inbox()
    inbox.put_client(b"one\n")
    second = threading.Thread(target=inbox.put_client, args=(b"two\n",), daemon=True)
    second.start()
    second.join(QUIET_S)
    assert second.is_alive()  # waiting for the slot
    event = inbox.next(until=time.monotonic() + WAIT_S, take_client=True)
    assert event == bridge._ClientLine(b"one\n")
    second.join(WAIT_S)
    assert not second.is_alive()
    # Not taking client lines, the owner still sees the end of stdin at once.
    inbox.end_client(None)
    assert inbox.next(until=time.monotonic() + WAIT_S, take_client=False) == (
        bridge._ClientEnd(None)
    )
    assert inbox.next(until=time.monotonic() + WAIT_S, take_client=True) == (
        bridge._ClientLine(b"two\n")
    )


@pytest.mark.parametrize("chunk", [1, 3, 64 * 1024])
def test_line_reader_framing(chunk):
    data = b"a\n" + b"b" * 10 + b"\n" + b"c" * 25 + b"\nlast"
    view = memoryview(data)
    position = 0

    def read(size):
        nonlocal position
        piece = bytes(view[position : position + min(size, chunk)])
        position += len(piece)
        return piece

    reader = bridge._LineReader(read)
    assert reader.readline(20) == b"a\n"
    assert reader.readline(20) == b"b" * 10 + b"\n"
    assert reader.readline(20) == b"c" * 20  # over the limit: the limit's worth
    assert reader.readline(20) == b"c" * 5 + b"\n"
    assert reader.readline(20) == b"last"  # at EOF without a newline
    assert reader.readline(20) == b""
