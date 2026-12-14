"""Socket connections (Task 21): the service's Unix socket, one MCP session per
connection, and the bridge's hello and goodbye lines.

``serve`` runs on a socket at ``short_socket_path`` over the example bench, simulated
on a fake clock (test_server's helpers), with three test tools: ``bench_seen``
reports the call's session, ``bench_fail`` raises ``RuntimeError("secret")`` and
``bench_huge`` returns a result over the line limit. Clients reach it as they would
on the laptop: the SDK's ``Client`` through ``UnixSocketTransport``, or ``Raw``,
which writes and reads the lines itself where a test is about what the wire
carries. Grace timers run in real time, so tests patch ``connection.GRACE_S``; the
lease manager's own grace runs on the App's wall clock, which one test fakes.
"""

import asyncio
import errno
import itertools
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager, suppress

import anyio
import pytest
import test_server as srv
from hello_fixture import bye_line, hello_line
from mcp import Client
from mcp.shared.message import SessionMessage
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    PROTOCOL_VERSION_META_KEY,
    JSONRPCNotification,
)
from mcp_types.version import LATEST_HANDSHAKE_VERSION
from test_server import (
    INTERNAL,
    MODES,
    WAIT_S,
    NoArgs,
    Reached,
    builtin,
    running,
    settle,
    sim_on,
    text,
    wait_for,
)

from beamfind import connection
from beamfind.app import App
from beamfind.client import UnixSocketTransport
from beamfind.connection import BYE_KEY, CONTROL_KEY, HELLO_KEY, MAX_LINE, serve
from beamfind.instruments.base import CallContext, ToolResult
from beamfind.instruments.keithley2230 import ConfigureResult
from beamfind.journal import public_id
from beamfind.server import build_server

pytestmark = pytest.mark.anyio

# test_server's fixtures: the example bench file under tmp_path, and the fake clock.
example_config = srv.example_config
clock = srv.clock

ARM = {
    "envelope": {"supply": {"CH1": {"volts": 5.0, "amps": 0.5}}},
    "minutes": 10,
    "label": "a grant for the tests",
}
RESERVE = {
    "units": ["supply"],
    "minutes": 60,
    "purpose": "a sweep",
    "label": "the bridge's sweep",
}
ON = {
    "channels": ["CH1"],
    "expect": {"CH1": {"volts": 5.0, "amps": 0.2}},
    "timer_s": 600,
}
PARSE_ERROR = {
    "jsonrpc": "2.0",
    "id": None,
    "error": {"code": -32700, "message": "Parse error"},
}


def ch1(volts: float, amps: float = 0.2) -> dict:
    """supply_configure's arguments for CH1."""
    return {"channels": {"CH1": {"volts": volts, "amps": amps}}}


def new_token() -> str:
    return str(uuid.uuid4())


def hello(token: str, label: str) -> dict:
    """UnixSocketTransport's hello: the body of the hello line."""
    return {"session_token": token, "label": label}


# The test tools


class SessionSeen(ToolResult):
    session_id: str
    label: str
    connection_id: str
    peer_uid: int | None


async def seen(call: CallContext, args: NoArgs) -> SessionSeen:
    info = call.session
    return SessionSeen(
        session_id=info.public_id,
        label=info.label,
        connection_id=info.connection_id,
        peer_uid=info.peer_uid,
    )


async def fail(call: CallContext, args: NoArgs) -> Reached:
    raise RuntimeError("secret")


class Huge(ToolResult):
    blob: str


async def huge(call: CallContext, args: NoArgs) -> Huge:
    return Huge(blob="x" * (MAX_LINE + 1))


class Unwritable(ToolResult):
    """A result whose summary is plain but whose structured content holds a lone
    surrogate, so only the connection's writer finds it can't be written."""

    text: str

    def summary(self) -> str:
        return "unwritable"


async def unwritable(call: CallContext, args: NoArgs) -> Unwritable:
    return Unwritable(text="a\ud800b")


def make_app(config, clock, **kwargs) -> App:
    built = App(
        config,
        simulate=True,
        sims={"supply": sim_on(clock)},
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        **kwargs,
    )
    built.registry.add(builtin("bench_seen", seen, output_model=SessionSeen))
    built.registry.add(builtin("bench_fail", fail))
    built.registry.add(builtin("bench_huge", huge, output_model=Huge))
    built.registry.add(builtin("bench_unwritable", unwritable, output_model=Unwritable))
    return built


@pytest.fixture
async def app(example_config, clock):
    """The example bench, simulated on a fake clock and started, with no connection
    open: the connection layer opens them."""
    built = make_app(example_config, clock)
    async with running(built):
        await settle(built)
        yield built


# Serving and clients


def bind(path) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(path))
        listener.listen()
    except BaseException:
        listener.close()
        raise
    return listener


@asynccontextmanager
async def serving(app: App, path, control=None):
    """``serve`` on a socket bound at ``path`` until the block ends; then serve is
    cancelled, the listener closed and its file removed."""
    listener = bind(path)
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(serve, listener, app, build_server(app), control)
            try:
                yield path
            finally:
                tg.cancel_scope.cancel()
    finally:
        listener.close()
        path.unlink(missing_ok=True)


class Calls:
    """Replaces ``owner.name`` with a wrapper that records each call's arguments and
    result, so a test can see when (and what) the connection layer asked."""

    def __init__(self, monkeypatch, owner, name: str) -> None:
        self.results: list[tuple[tuple, object]] = []
        method = getattr(owner, name)

        def spy(*args):
            result = method(*args)
            self.results.append((args, result))
            return result

        monkeypatch.setattr(owner, name, spy)


def request(id, method: str, params: dict | None = None, era: str = "legacy") -> dict:
    """A JSON-RPC request; in the 2026-07-28 era with its per-request envelope."""
    params = dict(params or {})
    if era != "legacy":
        params["_meta"] = {
            PROTOCOL_VERSION_META_KEY: era,
            CLIENT_CAPABILITIES_META_KEY: {},
        }
    message = {"jsonrpc": "2.0", "id": id, "method": method}
    if params:
        message["params"] = params
    return message


def padded(message: dict, size: int) -> bytes:
    """``message`` as one line of exactly ``size`` bytes before its newline, padded
    with JSON whitespace before its closing brace."""
    body = json.dumps(message, separators=(",", ":")).encode()
    assert len(body) <= size
    return body[:-1] + b" " * (size - len(body)) + b"}\n"


class Raw:
    """A client that writes and reads the socket's lines itself."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self._ids = itertools.count(1)

    async def send(self, data: bytes | dict, *, quietly: bool = False) -> None:
        """Write a line (a dict is written as JSON). ``quietly``: the service may
        close the connection before it has read it all."""
        if isinstance(data, dict):
            data = json.dumps(data).encode() + b"\n"
        try:
            self.writer.write(data)
            await self.writer.drain()
        except ConnectionResetError, BrokenPipeError:
            if not quietly:
                raise

    async def line(self) -> bytes | None:
        """The next line, without its newline; None once the service has closed the
        connection."""
        with anyio.fail_after(WAIT_S):
            try:
                return (await self.reader.readuntil(b"\n"))[:-1]
            except asyncio.IncompleteReadError, ConnectionResetError:
                return None

    async def reply(self, id) -> tuple[bytes, dict]:
        """The response to request ``id``, as written and parsed; anything before it
        (a notification) is skipped."""
        while True:
            line = await self.line()
            assert line is not None, "the service closed the connection"
            message = json.loads(line)
            if message.get("id") == id and "method" not in message:
                return line, message

    async def request(
        self, method: str, params: dict | None = None, era: str = "legacy"
    ) -> tuple[bytes, dict]:
        id = next(self._ids)
        await self.send(request(id, method, params, era))
        return await self.reply(id)

    async def call(
        self, name: str, arguments: dict | None = None, era: str = "legacy"
    ) -> tuple[bytes, dict]:
        return await self.request(
            "tools/call", {"name": name, "arguments": arguments or {}}, era
        )

    async def initialize(self) -> None:
        """The handshake era's opening: initialize, then initialized."""
        _, reply = await self.request(
            "initialize",
            {
                "protocolVersion": LATEST_HANDSHAKE_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "raw", "version": "0"},
            },
        )
        assert "result" in reply, reply
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def close(self) -> None:
        transport = self.writer.transport
        if transport.get_write_buffer_size():
            transport.abort()
        else:
            self.writer.close()
        with suppress(OSError):
            await self.writer.wait_closed()


@asynccontextmanager
async def raw(path, *, first: bytes | None = None, initialize: bool = True):
    """A Raw client on ``path``. It sends ``first`` (a hello, say) as its first line,
    then the handshake unless ``initialize`` is False."""
    reader, writer = await asyncio.open_unix_connection(str(path), limit=2 * MAX_LINE)
    client = Raw(reader, writer)
    try:
        if first is not None:
            await client.send(first)
        if initialize:
            await client.initialize()
        yield client
    finally:
        await client.close()


async def ok(call) -> dict:
    """A Raw call's result, which must not be an error."""
    _, reply = await call
    assert "result" in reply, reply
    assert reply["result"].get("isError") is not True, reply
    return reply["result"]


# Wire constants


def test_the_hello_fixture_matches_the_service():
    token = new_token()
    assert json.loads(hello_line(token, "bridge")) == {
        HELLO_KEY: {"session_token": token, "label": "bridge"}
    }
    assert json.loads(bye_line(token)) == {BYE_KEY: {"session_token": token}}
    assert (HELLO_KEY, BYE_KEY, CONTROL_KEY) == (
        "beamfind_hello",
        "beamfind_bye",
        "beamfind_control",
    )
    assert MAX_LINE == 16 * 1024 * 1024


# Sessions and eras


async def test_two_connections_in_both_eras_concurrently(app, short_socket_path):
    """Two connections, one in each era, at once: one App, one worker, one sim."""
    sim = app.sims["supply"]
    mark = len(sim.received)
    results: dict = {}

    async def status(key: str, client: Client) -> None:
        results[key] = await client.call_tool("supply_status")

    async with (
        serving(app, short_socket_path) as path,
        Client(UnixSocketTransport(path, hello(new_token(), "A")), mode="legacy") as a,
        Client(UnixSocketTransport(path, None), mode="2026-07-28") as b,
    ):
        async with anyio.create_task_group() as tg:
            tg.start_soon(status, "a", a)
            tg.start_soon(status, "b", b)
        configured = await a.call_tool("supply_configure", ch1(2.5))
        after = await b.call_tool("supply_status")
    assert not results["a"].is_error, text(results["a"])
    assert not results["b"].is_error, text(results["b"])
    assert not configured.is_error, text(configured)
    # What A set, B reads: the same worker and the same simulated supply.
    assert after.structured_content["channels"]["CH1"]["volts_set"] == 2.5
    assert list(app.workers) == ["supply"]
    assert sum(m.startswith("MEASURE") for m in sim.received[mark:]) >= 3


async def test_each_connection_has_its_own_session(app, short_socket_path):
    """A hello names the session; each connection without one is a session of its
    own; every connection has its own ID; the peer's uid comes from SO_PEERCRED."""
    token = new_token()
    async with (
        serving(app, short_socket_path) as path,
        Client(
            UnixSocketTransport(path, hello(token, "bridge A")), mode="legacy"
        ) as a1,
        Client(
            UnixSocketTransport(path, hello(token, "bridge A")), mode="2026-07-28"
        ) as a2,
        Client(UnixSocketTransport(path, None), mode="legacy") as b1,
        Client(UnixSocketTransport(path, None), mode="2026-07-28") as b2,
    ):
        views = []
        for c in (a1, a2, b1, b2):
            result = await c.call_tool("bench_seen")
            assert not result.is_error, text(result)
            views.append(result.structured_content)
    a1v, a2v, b1v, b2v = views
    assert a1v["session_id"] == a2v["session_id"] == public_id(token)
    assert a1v["label"] == a2v["label"] == "bridge A"
    assert b1v["label"] == b2v["label"] == connection.UNNAMED
    assert len({v["session_id"] for v in views}) == 3
    assert len({v["connection_id"] for v in views}) == 4
    uid = os.getuid() if sys.platform.startswith("linux") else None
    assert all(v["peer_uid"] == uid for v in views)


def test_peer_uid_comes_from_so_peercred(monkeypatch):
    class Peer:
        def __init__(self, fails: bool = False) -> None:
            self.fails = fails

        def getsockopt(self, level, option, size):
            if self.fails:
                raise OSError("not a Unix socket")
            assert (level, option, size) == (
                socket.SOL_SOCKET,
                17,
                struct.calcsize("3i"),
            )
            return struct.pack("3i", 4242, 1000, 1001)

    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    assert connection._peer_uid(Peer()) == 1000
    assert connection._peer_uid(Peer(fails=True)) is None
    monkeypatch.setattr(sys, "platform", "darwin")
    assert connection._peer_uid(Peer()) is None


@pytest.mark.parametrize("mode", MODES)
async def test_successful_write_over_the_socket_in_both_eras(
    mode, app, short_socket_path
):
    """supply_configure through UnixSocketTransport gives a structured result; the
    framed response, as written on the socket, has no isError: true."""
    sim = app.sims["supply"]
    token = new_token()
    async with serving(app, short_socket_path) as path:
        async with Client(UnixSocketTransport(path, hello(token, "A")), mode=mode) as c:
            result = await c.call_tool("supply_configure", ch1(2.5, 0.05))
        async with raw(
            path, first=hello_line(token, "A"), initialize=mode == "legacy"
        ) as r:
            line, reply = await r.call("supply_configure", ch1(3.0, 0.05), era=mode)
    assert not result.is_error, text(result)
    configured = ConfigureResult.model_validate(result.structured_content)
    assert configured.after["CH1"].volts_set == 2.5
    assert reply["result"]["structuredContent"]["after"]["CH1"]["volts_set"] == 3.0
    assert reply["result"].get("isError") is not True
    assert b'"isError":true' not in line
    assert sim.channels["CH1"].volts == 3.0


async def test_a_hello_after_the_first_line_changes_nothing(app, short_socket_path):
    """Only a connection's first line can be its hello: a later one is answered as a
    line that isn't JSON-RPC, and the session stays as it was."""
    token = new_token()
    async with serving(app, short_socket_path) as path, raw(path) as r:
        await r.send(hello_line(token, "impostor"))
        assert json.loads(await r.line()) == PARSE_ERROR
        result = await ok(r.call("bench_seen"))
    assert result["structuredContent"]["label"] == connection.UNNAMED
    assert result["structuredContent"]["session_id"] != public_id(token)


async def test_a_later_hello_with_another_sessions_token_changes_nothing(
    app, short_socket_path, caplog
):
    """Ruling R49: a hello is honoured only as a connection's first line. One sent
    later, carrying another live session's token, is answered as a line that isn't
    JSON-RPC and logged without its token: the connection's calls still act as its
    own session, and the other session's reservation and grant are untouched. A later
    control request isn't run either."""
    caplog.set_level(logging.DEBUG)
    controls = []

    async def control(request: dict) -> dict:
        controls.append(request)
        return {"idle": True}

    victim, mine = new_token(), new_token()
    async with (
        serving(app, short_socket_path, control=control) as path,
        raw(path, first=hello_line(victim, "victim")) as v,
    ):
        await ok(v.call("bench_reserve", RESERVE))
        await ok(v.call("bench_arm", ARM))
        async with raw(path, first=hello_line(mine, "mine")) as r:
            await r.send(hello_line(victim, "impostor"))
            assert json.loads(await r.line()) == PARSE_ERROR
            await r.send({CONTROL_KEY: {"op": "drain_if_idle"}})
            assert json.loads(await r.line()) == PARSE_ERROR
            as_seen = await ok(r.call("bench_seen"))
            _, refused = await r.call("supply_configure", ch1(1.0))
            released = await ok(r.call("bench_release", {"units": ["supply"]}))
            await r.send(bye_line(victim))  # nor can it say goodbye for it
            _, listed = await r.request("tools/list")
        assert app.arming.active(victim) is not None
        assert [h["holder_id"] for h in app.leases.snapshot()] == [public_id(victim)]
        assert app.leases.has_open_connection(victim)
    assert as_seen["structuredContent"]["session_id"] == public_id(mine)
    assert as_seen["structuredContent"]["label"] == "mine"
    assert refused["result"]["isError"] is True
    assert "held by the bridge's sweep" in refused["result"]["content"][0]["text"]
    assert released["structuredContent"]["released"] == []
    assert "result" in listed
    assert controls == []
    assert "a hello after the first line" in caplog.text
    assert "a control request after the first line" in caplog.text
    assert victim not in caplog.text
    assert mine not in caplog.text


BAD_HELLOS = {
    "token not a UUID": {"session_token": "bridge", "label": "x"},
    "token not a UUID4": {"session_token": str(uuid.uuid1()), "label": "x"},
    "token not in canonical form": {
        "session_token": str(uuid.uuid4()).upper(),
        "label": "x",
    },
    "token not text": {"session_token": 4, "label": "x"},
    "no label": {"session_token": str(uuid.uuid4())},
    "empty label": {"session_token": str(uuid.uuid4()), "label": ""},
    "label with a newline": {"session_token": str(uuid.uuid4()), "label": "a\nb"},
    "label too long": {"session_token": str(uuid.uuid4()), "label": "x" * 101},
    "label not text": {"session_token": str(uuid.uuid4()), "label": 7},
    # Valid to json.loads, but not to the JSON grammar the MCP path parses with: a
    # string that can't be written out again (review round 1).
    "label with a lone surrogate": {
        "session_token": str(uuid.uuid4()),
        "label": "a\ud800b",
    },
    "an extra field": {"session_token": str(uuid.uuid4()), "label": "x", "uid": 0},
    "not an object": str(uuid.uuid4()),
}


@pytest.mark.parametrize("problem", sorted(BAD_HELLOS))
async def test_a_malformed_hello_is_refused_and_closes_only_its_connection(
    problem, app, short_socket_path, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    opened = Calls(monkeypatch, app.leases, "connection_opened")
    body = BAD_HELLOS[problem]
    async with serving(app, short_socket_path) as path, raw(path) as other:
        async with raw(path, first=None, initialize=False) as r:
            await r.send({HELLO_KEY: body})
            line = await r.line()
            assert await r.line() is None
        _, listed = await other.request("tools/list")
    reply = json.loads(line)
    assert reply["id"] is None
    assert reply["error"]["code"] == -32600
    assert reply["error"]["message"].startswith("Invalid hello")
    assert "result" in listed
    # Only the other connection was opened.
    assert len(opened.results) == 1
    if isinstance(body, dict) and isinstance(body.get("session_token"), str):
        assert body["session_token"] not in line.decode()
        assert body["session_token"] not in caplog.text


async def test_a_hello_beside_other_keys_is_refused(app, short_socket_path):
    token = new_token()
    line = {HELLO_KEY: hello(token, "x"), "jsonrpc": "2.0"}
    async with (
        serving(app, short_socket_path) as path,
        raw(path, initialize=False) as r,
    ):
        await r.send(line)
        reply = json.loads(await r.line())
        assert await r.line() is None
    assert reply["error"]["code"] == -32600
    assert token not in json.dumps(reply)


async def test_a_first_line_naming_a_hello_that_doesnt_parse_is_refused(
    app, short_socket_path
):
    """Review round 1: a client that meant a hello but sent a line that doesn't
    parse is told so, rather than quietly given a session of its own."""
    async with (
        serving(app, short_socket_path) as path,
        raw(path, initialize=False) as r,
    ):
        await r.send(b'{"beamfind_hello": {"session_token": "x", "label": \n')
        reply = json.loads(await r.line())
        assert await r.line() is None
    assert reply["error"]["code"] == -32600
    assert reply["error"]["message"] == "Invalid hello: its line isn't valid JSON"


def test_a_label_must_be_writable_text():
    """The hello's label rule stands on its own: text that can't be encoded (a lone
    surrogate) is refused even if a parser let it through."""
    token = new_token()
    refused = connection._hello(
        {HELLO_KEY: {"session_token": token, "label": "a\ud800b"}}
    )
    assert isinstance(refused, connection._BadHello)
    assert token not in refused.reason
    kept = connection._hello(
        {HELLO_KEY: {"session_token": token, "label": "a\N{GRINNING FACE}b"}}
    )
    assert isinstance(kept, connection._Hello)


LABELS = [
    "board bring-up \N{GRINNING FACE}",
    # Right-to-left text between bidi marks, written as escapes.
    "\u00fcn\u00efc\u00f6d\u00e9 \u200f\u05e2\u05d1\u05e8\u05d9\u05ea\u200e",
    "x" * 100,
    '{"json": [1]}',
]


@pytest.mark.parametrize("label", LABELS)
async def test_a_label_never_breaks_another_sessions_replies(
    label, app, short_socket_path
):
    """Review round 1: a session's label reaches other sessions in LeaseHeld and in
    bench_status; whatever a hello may carry, their replies are still written."""
    token = new_token()
    async with (
        serving(app, short_socket_path) as path,
        raw(path, first=hello_line(token, label)) as a,
    ):
        await ok(a.call("supply_configure", ch1(1.0)))
        async with raw(path) as b, raw(path, initialize=False) as c:
            _, refused = await b.call("supply_configure", ch1(2.0))
            status = await ok(c.call("bench_status", era="2026-07-28"))
    assert refused["result"]["isError"] is True
    assert f"held by {label}" in refused["result"]["content"][0]["text"]
    [lease] = status["structuredContent"]["leases"]
    assert lease["label"] == label


# Closing before and after the point of no return


async def test_connection_closed_before_commit_sends_nothing(app, short_socket_path):
    """supply_output_on is held in its preparations; its connection closes; once let
    go it stops before its commit: no OUTPUT ON, no intent, a cancelled event."""
    sim = app.sims["supply"]
    token = new_token()
    async with serving(app, short_socket_path) as path:
        async with raw(path, first=hello_line(token, "closing")) as r:
            await ok(r.call("supply_configure", ch1(5.0)))
            mark = len(sim.received)
            held = sim.hold_next("OUTPUT:ENABLE")
            try:
                await r.send(
                    request(
                        99, "tools/call", {"name": "supply_output_on", "arguments": ON}
                    )
                )
                await wait_for(
                    lambda: any(
                        m.startswith("OUTPUT:ENABLE") for m in sim.received[mark:]
                    )
                )
                await r.close()
                await wait_for(lambda: not app.leases.has_open_connection(token))
            finally:
                held.set()
        await settle(app)
    assert "OUTPUT ON" not in sim.received[mark:]
    assert sim.master is False
    assert app.journal.operations() == []
    [cancelled] = [e for e in app.journal.recent_audit(100) if e["type"] == "cancelled"]
    assert cancelled["session_id"] == public_id(token)
    assert cancelled["detail"]["reason"] == "the caller went away"


async def test_connection_closed_after_commit_completes(app, short_socket_path):
    """Held just after its commit, supply_output_on loses its connection and runs on
    to the end: outcome done, and the closed session holds the lease its write left."""
    sim = app.sims["supply"]
    token = new_token()
    async with serving(app, short_socket_path) as path:
        async with raw(path, first=hello_line(token, "closing")) as r:
            await ok(r.call("supply_configure", ch1(5.0)))
            await ok(r.call("bench_release", {"units": ["supply"]}))
            assert app.leases.snapshot() == []
            mark = len(sim.received)
            held = sim.hold_next("OUTPUT ON")
            try:
                await r.send(
                    request(
                        99, "tools/call", {"name": "supply_output_on", "arguments": ON}
                    )
                )
                await wait_for(lambda: "OUTPUT ON" in sim.received[mark:])
                await r.close()
                await wait_for(lambda: not app.leases.has_open_connection(token))
            finally:
                held.set()
        await settle(app)
    [op] = app.journal.operations()
    assert op["status"] == "done"
    assert sim.master is True
    [lease] = app.leases.snapshot()
    assert lease["unit"] == "supply"
    assert lease["holder_id"] == public_id(token)
    assert lease["running"] is False


# Sessions across connections


async def test_hello_token_keeps_lease_across_reconnect(app, short_socket_path):
    token = new_token()
    async with serving(app, short_socket_path) as path:
        async with Client(
            UnixSocketTransport(path, hello(token, "bridge A")), mode="legacy"
        ) as a:
            first = await a.call_tool("supply_configure", ch1(2.0))
        await wait_for(lambda: not app.leases.has_open_connection(token))
        [in_grace] = app.leases.snapshot()
        async with Client(UnixSocketTransport(path, None), mode="legacy") as other:
            refused = await other.call_tool("supply_configure", ch1(3.0))
        async with Client(
            UnixSocketTransport(path, hello(token, "bridge A")), mode="2026-07-28"
        ) as again:
            second = await again.call_tool("supply_configure", ch1(4.0))
            [kept] = app.leases.snapshot()
    assert not first.is_error, text(first)
    assert not second.is_error, text(second)
    assert refused.is_error
    assert f"supply is held by bridge A ({public_id(token)})" in text(refused)
    assert token not in text(refused)
    assert in_grace["holder_id"] == kept["holder_id"] == public_id(token)
    # Disconnected, the lease ends with the session's grace at the latest; connected
    # again, it runs to its own expiry, three minutes after the last write (the
    # user's AUTO_MINUTES since Task 31, shorter than the grace).
    assert in_grace["until_epoch"] <= time.time() + 300
    assert kept["until_epoch"] > time.time() + 150
    assert app.sims["supply"].channels["CH1"].volts == 4.0


async def test_bye_revokes_grants_at_once(app, short_socket_path, caplog):
    caplog.set_level(logging.DEBUG)
    token = new_token()
    async with (
        serving(app, short_socket_path) as path,
        raw(path, first=hello_line(token, "bridge")) as r,
    ):
        await ok(r.call("supply_configure", ch1(5.0)))
        await ok(r.call("bench_arm", ARM))
        assert app.arming.active(token) is not None
        assert [h["holder_id"] for h in app.leases.snapshot()] == [public_id(token)]
        await r.send(bye_line(token))
        # At once: well inside the 300 s grace.
        await wait_for(
            lambda: app.arming.active(token) is None and app.leases.snapshot() == [],
            timeout=5.0,
        )
        # The goodbye is the bridge's last line: nothing after it is read.
        assert await r.line() is None
    assert token not in caplog.text


async def test_bye_forgets_the_sessions_stimulus_stamps(app, short_socket_path):
    """When the session ends with its goodbye, the App forgets when its calls sent
    their stimulus (Plan 2's arm watch): its leases end with it, and so would an
    arm."""
    token = new_token()
    async with (
        serving(app, short_socket_path) as path,
        raw(path, first=hello_line(token, "bridge")) as r,
    ):
        await ok(r.call("supply_configure", ch1(5.0)))
        unit, _, label = app.last_write_elsewhere(token, "scope", 0.0)
        assert (unit, label) == ("supply", "supply_configure")
        await r.send(bye_line(token))
        await wait_for(
            lambda: app.last_write_elsewhere(token, "scope", 0.0) is None,
            timeout=5.0,
        )


async def test_the_grace_forgets_the_sessions_stimulus_stamps(
    app, short_socket_path, monkeypatch
):
    """A session that closes without a goodbye keeps its stamps while another of its
    connections is open, and loses them when its grace ends."""
    monkeypatch.setattr(connection, "GRACE_S", 0.1)
    asks = Calls(monkeypatch, app.leases, "has_open_connection")
    token = new_token()
    async with serving(app, short_socket_path) as path:
        async with raw(path, first=hello_line(token, "bridge")) as second:
            async with raw(path, first=hello_line(token, "bridge")) as first:
                await ok(first.call("supply_configure", ch1(5.0)))
            await wait_for(lambda: len(asks.results) == 1)  # the timer fired and asked
            assert app.last_write_elsewhere(token, "scope", 0.0) is not None
            await ok(second.call("bench_status"))
        await wait_for(lambda: app.last_write_elsewhere(token, "scope", 0.0) is None)
    assert asks.results[-1][1] is False


async def test_bye_with_another_token_is_ignored(app, short_socket_path, caplog):
    """A goodbye ends only the session whose hello its connection sent: another
    token's, or one on a connection without a hello, is ignored and logged."""
    caplog.set_level(logging.DEBUG)
    token, other = new_token(), new_token()
    async with (
        serving(app, short_socket_path) as path,
        raw(path, first=hello_line(token, "bridge")) as r,
    ):
        await ok(r.call("supply_configure", ch1(5.0)))
        await ok(r.call("bench_arm", ARM))
        await r.send(bye_line(other))
        _, listed = await r.request("tools/list")  # the connection goes on
        async with raw(path, first=bye_line(token), initialize=False) as anonymous:
            await anonymous.initialize()
            _, listed_too = await anonymous.request("tools/list")
        await r.send(b'{"beamfind_bye": "not a goodbye"}\n')
        _, still = await r.request("tools/list")
        assert app.arming.active(token) is not None
        assert [h["holder_id"] for h in app.leases.snapshot()] == [public_id(token)]
    assert "result" in listed and "result" in listed_too and "result" in still
    assert caplog.text.count("ignored a goodbye") == 3
    assert "ignored a goodbye naming another session" in caplog.text
    assert "ignored a goodbye on a connection that sent no hello" in caplog.text
    assert "ignored a goodbye that isn't a goodbye's shape" in caplog.text
    assert token not in caplog.text
    assert other not in caplog.text


async def test_a_goodbye_that_doesnt_parse_changes_nothing(app, short_socket_path):
    """Review round 1: a goodbye whose token is a lone surrogate is a line that
    doesn't parse, in the JSON grammar the MCP lines use; it neither ends the
    session nor its connection."""
    token = new_token()
    async with (
        serving(app, short_socket_path) as path,
        raw(path, first=hello_line(token, "bridge")) as r,
    ):
        await ok(r.call("bench_arm", ARM))
        await r.send(b'{"beamfind_bye": {"session_token": "a\\ud800"}}\n')
        assert json.loads(await r.line()) == PARSE_ERROR
        await ok(r.call("bench_status"))
        assert app.arming.active(token) is not None


PIPELINED = {
    "bench_arm": ARM,
    "bench_reserve": RESERVE,
    "supply_configure": ch1(1.5),
}


@pytest.mark.parametrize("slow_s", [0.0, 0.2])
@pytest.mark.parametrize("tool", sorted(PIPELINED))
async def test_a_request_pipelined_with_the_goodbye_leaves_no_grant_or_lease(
    tool, slow_s, app, short_socket_path, monkeypatch
):
    """Review round 1: a request and the goodbye in one write. The goodbye ends the
    session as the reader meets it, before the request's handler has run; whatever
    that handler grants or holds afterwards ends too, by the time the connection
    has closed. With ``slow_s``, ending the leases takes that long (a slow sync)."""
    if slow_s:
        session_ended = app.leases.session_ended

        def slowly(token: str) -> None:
            time.sleep(slow_s)
            session_ended(token)

        monkeypatch.setattr(app.leases, "session_ended", slowly)
    token = new_token()
    call = request(50, "tools/call", {"name": tool, "arguments": PIPELINED[tool]})
    async with serving(app, short_socket_path) as path:
        async with raw(path, first=hello_line(token, "bridge")) as r:
            await ok(r.call("supply_configure", ch1(1.0)))
            await r.send(json.dumps(call).encode() + b"\n" + bye_line(token))
            while await r.line() is not None:  # to the end of the connection
                pass
            assert app.arming.active(token) is None
        await settle(app)  # a write still running holds only its claim
        assert app.leases.snapshot() == []
        assert app.arming.active(token) is None


async def test_grace_not_started_while_another_connection_is_open(
    example_config, clock, short_socket_path, monkeypatch
):
    """The session's lease keeps no grace while another of its connections is open;
    once the last one closes the grace runs from then (the App's wall clock is
    faked, so the lease manager's 300 s pass at once)."""
    monkeypatch.setattr(connection, "GRACE_S", 0.1)
    wall = FakeWall()
    built = make_app(example_config, clock, wall=wall.time)
    token = new_token()
    async with running(built):
        await settle(built)
        # The lease manager exists once the App has started.
        closes = Calls(monkeypatch, built.leases, "connection_closed")
        asks = Calls(monkeypatch, built.leases, "has_open_connection")
        async with serving(built, short_socket_path) as path, raw(path) as other:
            # The session's second connection stays open throughout.
            async with raw(path, first=hello_line(token, "bridge")):
                async with raw(path, first=hello_line(token, "bridge")) as first:
                    await ok(first.call("bench_reserve", RESERVE))
                    await ok(first.call("bench_arm", ARM))
                await wait_for(lambda: len(closes.results) == 1)
                wall.now += 400  # past the grace, had it started
                _, refused = await other.call("supply_configure", ch1(1.0))
                assert refused["result"]["isError"] is True
                assert (
                    "held by the bridge's sweep"
                    in refused["result"]["content"][0]["text"]
                )
                await wait_for(lambda: len(asks.results) == 1)  # the timer asked
                assert asks.results[0][1] is True
                assert built.arming.active(token) is not None
            await wait_for(lambda: len(closes.results) == 2)
            wall.now += 299  # the grace runs from the last close
            _, still = await other.call("supply_configure", ch1(1.0))
            assert still["result"]["isError"] is True
            wall.now += 2
            await ok(other.call("supply_configure", ch1(1.0)))
            await wait_for(lambda: built.arming.active(token) is None)


class FakeWall:
    """A wall clock that moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = time.time()

    def time(self) -> float:
        return self.now


async def test_grant_grace_asks_the_lease_manager(app, short_socket_path, monkeypatch):
    """The grace timer keeps no count of connections: when it fires it asks the lease
    manager, and the grant stays while another connection of the session is open."""
    monkeypatch.setattr(connection, "GRACE_S", 0.1)
    asks = Calls(monkeypatch, app.leases, "has_open_connection")
    token = new_token()
    async with serving(app, short_socket_path) as path:
        async with raw(path, first=hello_line(token, "bridge")) as second:
            async with raw(path, first=hello_line(token, "bridge")) as first:
                await ok(first.call("bench_arm", ARM))
            await wait_for(lambda: len(asks.results) == 1)  # the timer fired and asked
            assert asks.results[0][1] is True
            assert app.arming.active(token) is not None
            await anyio.sleep(0.3)
            assert app.arming.active(token) is not None
            assert len(asks.results) == 1
            await ok(second.call("bench_status"))
        await wait_for(lambda: app.arming.active(token) is None)
    assert asks.results[-1][1] is False


async def test_a_timer_that_fires_late_asks_again_and_a_stale_one_does_nothing(
    app, short_socket_path, monkeypatch
):
    """The grace timer asks the lease manager when it fires; the answer comes back
    "no connection", but the session reconnected while it was being asked, which
    cancelled that timer: it ends nothing."""
    monkeypatch.setattr(connection, "GRACE_S", 0.1)
    asked, go = threading.Event(), threading.Event()
    method = app.leases.has_open_connection

    def slow_answer(token: str) -> bool:
        answer = method(token)
        if not asked.is_set():  # only the first: answer from before the reconnect
            asked.set()
            go.wait(WAIT_S)
        return answer

    monkeypatch.setattr(app.leases, "has_open_connection", slow_answer)
    opened = Calls(monkeypatch, app.leases, "connection_opened")
    token = new_token()
    async with serving(app, short_socket_path) as path:
        try:
            async with raw(path, first=hello_line(token, "bridge")) as first:
                await ok(first.call("bench_arm", ARM))
            await wait_for(asked.is_set)
            async with raw(path, first=hello_line(token, "bridge")) as again:
                await wait_for(lambda: len(opened.results) == 2)
                go.set()
                await anyio.sleep(0.3)
                assert app.arming.active(token) is not None
                await ok(again.call("bench_status"))
        finally:
            go.set()


async def test_a_reconnect_cancels_the_grace_timer(app, short_socket_path, monkeypatch):
    monkeypatch.setattr(connection, "GRACE_S", 0.5)
    asks = Calls(monkeypatch, app.leases, "has_open_connection")
    closes = Calls(monkeypatch, app.leases, "connection_closed")
    token = new_token()
    async with serving(app, short_socket_path) as path:
        async with raw(path, first=hello_line(token, "bridge")) as first:
            await ok(first.call("bench_arm", ARM))
        await wait_for(lambda: len(closes.results) == 1)
        async with raw(path, first=hello_line(token, "bridge")) as again:
            await anyio.sleep(1.0)  # past the grace
            assert asks.results == []  # its timer was cancelled before it asked
            assert app.arming.active(token) is not None
            await ok(again.call("bench_status"))


# Framing


async def test_internal_error_text_not_leaked_on_legacy_socket(
    app, short_socket_path, caplog
):
    async with serving(app, short_socket_path) as path, raw(path) as r:
        line, reply = await r.call("bench_fail")
    assert reply["result"]["isError"] is True
    assert reply["result"]["content"][0]["text"] == INTERNAL
    assert b"secret" not in line
    assert "secret" in caplog.text  # in the service log


async def test_100_kib_line_accepted(app, short_socket_path):
    """Over asyncio's default 64 KiB reader limit."""
    async with serving(app, short_socket_path) as path, raw(path) as r:
        await r.send(padded(request(7, "tools/list"), 100 * 1024))
        _, reply = await r.reply(7)
    assert reply["result"]["tools"]


async def test_oversized_line_closes_only_that_connection(app, short_socket_path):
    """A line of exactly 16 MiB is read; one byte more closes its connection, unread,
    and the other connection and the listener go on."""
    with anyio.fail_after(60):
        async with serving(app, short_socket_path) as path:
            async with raw(path) as other, raw(path) as big:
                await big.send(padded(request(1, "tools/list"), MAX_LINE))
                _, reply = await big.reply(1)
                assert reply["result"]["tools"]
                await big.send(
                    padded(request(2, "tools/list"), MAX_LINE + 1), quietly=True
                )
                assert await big.line() is None
                _, listed = await other.request("tools/list")
                assert "result" in listed
            async with raw(path) as later:
                _, listed = await later.request("tools/list")
                assert "result" in listed


async def test_oversized_reply_closes_only_that_connection(app, short_socket_path):
    with anyio.fail_after(60):
        async with (
            serving(app, short_socket_path) as path,
            raw(path) as other,
            raw(path) as big,
        ):
            await big.send(request(5, "tools/call", {"name": "bench_huge"}))
            assert await big.line() is None
            _, listed = await other.request("tools/list")
            assert "result" in listed


@pytest.mark.parametrize("mode", MODES)
async def test_a_reply_that_cant_be_written_fails_only_its_request(
    mode, app, short_socket_path, caplog
):
    """Review round 1, defence in depth: a message the writer can't serialize is
    that message's failure: its request gets an internal error, logged, and the
    connection and every other go on."""
    async with (
        serving(app, short_socket_path) as path,
        raw(path) as other,
        raw(path, initialize=mode == "legacy") as r,
    ):
        _, failed = await r.call("bench_unwritable", era=mode)
        _, listed = await r.request("tools/list", era=mode)
        _, listed_too = await other.request("tools/list")
    assert failed["error"] == {"code": -32603, "message": "Internal error"}
    assert "result" in listed and "result" in listed_too
    assert "couldn't write a message" in caplog.text


async def test_invalid_json_gets_a_parse_error_and_the_connection_survives(
    app, short_socket_path
):
    async with (
        serving(app, short_socket_path) as path,
        raw(path, initialize=False) as r,
    ):
        await r.send(b"{not json\n")  # the first line
        assert json.loads(await r.line()) == PARSE_ERROR
        await r.initialize()
        await r.send(b"{not json\n")  # and a later one
        assert json.loads(await r.line()) == PARSE_ERROR
        _, listed = await r.request("tools/list")
    assert listed["result"]["tools"]


async def test_abrupt_close_mid_line_affects_nothing_else(app, short_socket_path):
    token = new_token()
    async with serving(app, short_socket_path) as path, raw(path) as other:
        async with raw(path, first=hello_line(token, "bridge")) as r:
            await r.send(b'{"jsonrpc": "2.0", "id": 1, "meth')
            r.writer.transport.abort()
        await wait_for(lambda: not app.leases.has_open_connection(token))
        _, listed = await other.request("tools/list")
    assert listed["result"]["tools"]


async def test_slow_reader_does_not_hold_up_another_connection(app, short_socket_path):
    """A client that sends and never reads fills its own socket; its replies wait,
    and another connection is answered meanwhile. Closing it frees its tasks."""
    with anyio.fail_after(60):
        async with serving(app, short_socket_path) as path, raw(path) as other:
            async with raw(path) as slow:
                for i in range(1000):
                    slow.writer.write(
                        json.dumps(request(100 + i, "tools/list")).encode() + b"\n"
                    )
                await slow.writer.drain()
                with anyio.fail_after(5):
                    _, listed = await other.request("tools/list")
                    await ok(other.call("supply_status"))
                assert "result" in listed
            _, again = await other.request("tools/list")
            assert "result" in again


async def test_stopping_serve_closes_every_connection(app, short_socket_path):
    """Cancelling serve closes each connection, records each close with the lease
    manager, and leaves the listener to its owner."""
    token = new_token()
    listener = bind(short_socket_path)
    try:
        async with anyio.create_task_group() as tg:
            scope = anyio.CancelScope()

            async def run() -> None:
                with scope:
                    await serve(listener, app, build_server(app))

            tg.start_soon(run)
            async with (
                raw(short_socket_path, first=hello_line(token, "bridge")) as a,
                raw(short_socket_path) as b,
            ):
                assert app.leases.has_open_connection(token)
                scope.cancel()
                assert await a.line() is None
                assert await b.line() is None
                await wait_for(lambda: not app.leases.has_open_connection(token))
        assert listener.fileno() != -1
    finally:
        listener.close()


async def test_a_failing_grace_timer_fails_closed_and_alone(
    app, short_socket_path, monkeypatch, caplog
):
    """Review round 1: whatever a grace timer raises is logged and ends that
    session's grant; serve and every connection go on."""
    monkeypatch.setattr(connection, "GRACE_S", 0.05)
    revoke = app.arming.revoke_session
    calls = []

    def fails_once(session: str) -> None:
        calls.append(session)
        if len(calls) == 1:
            raise RuntimeError("grace-timer-bug")
        revoke(session)

    token = new_token()
    async with serving(app, short_socket_path) as path, raw(path) as other:
        async with raw(path, first=hello_line(token, "bridge")) as r:
            await ok(r.call("bench_arm", ARM))
            monkeypatch.setattr(app.arming, "revoke_session", fails_once)
        await wait_for(lambda: app.arming.active(token) is None)
        _, listed = await other.request("tools/list")
        async with raw(path) as later:
            _, listed_too = await later.request("tools/list")
    assert "result" in listed and "result" in listed_too
    assert len(calls) == 2
    assert "grace-timer-bug" in caplog.text


async def test_accept_failures_are_retried_with_few_warnings(
    app, short_socket_path, monkeypatch, caplog
):
    """Review round 1: out of descriptors, serve retries the accept, warning once in
    ACCEPT_WARN_S with a count, and says so when it accepts again."""
    monkeypatch.setattr(connection, "ACCEPT_RETRY_S", 0.001)
    loop = asyncio.get_running_loop()
    accept = loop.sock_accept
    failures = 0

    async def short_of_descriptors(sock):
        nonlocal failures
        if failures < 50:
            failures += 1
            raise OSError(errno.EMFILE, "Too many open files")
        return await accept(sock)

    monkeypatch.setattr(loop, "sock_accept", short_of_descriptors)
    async with serving(app, short_socket_path) as path, raw(path) as r:
        _, listed = await r.request("tools/list")
    assert "result" in listed
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "couldn't accept" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "accepting connections again after 50 failed attempts" in caplog.text


# Control requests


async def test_control_line_answered_and_closed(
    app, short_socket_path, monkeypatch, caplog
):
    opened = Calls(monkeypatch, app.leases, "connection_opened")
    requests = []

    async def control(request: dict) -> dict:
        requests.append(request)
        if request.get("op") == "explode":
            raise RuntimeError("secret-control-failure")
        return {"answered": request["op"]}

    async with serving(app, short_socket_path, control=control) as path:
        async with raw(path, initialize=False) as r:
            await r.send({CONTROL_KEY: {"op": "version"}})
            assert json.loads(await r.line()) == {"answered": "version"}
            assert await r.line() is None
        async with raw(path, initialize=False) as r:
            await r.send({CONTROL_KEY: {"op": "explode"}})
            failed = await r.line()
            assert await r.line() is None
        async with raw(path, initialize=False) as r:
            await r.send({CONTROL_KEY: "version"})  # not an object
            malformed = json.loads(await r.line())
            assert await r.line() is None
        async with raw(path, initialize=False) as r:
            # Text that doesn't parse in the MCP lines' grammar never reaches control.
            await r.send({CONTROL_KEY: {"op": "a\ud800"}})
            unparsed = json.loads(await r.line())
            assert await r.line() is None
    async with (
        serving(app, short_socket_path) as path,
        raw(path, initialize=False) as r,
    ):  # serve with no control
        await r.send({CONTROL_KEY: {"op": "version"}})
        assert json.loads(await r.line()) == {"error": "no control"}
        assert await r.line() is None
    assert requests == [{"op": "version"}, {"op": "explode"}]
    assert json.loads(failed) == {"error": INTERNAL}
    assert b"secret" not in failed
    assert "secret-control-failure" in caplog.text
    assert set(malformed) == {"error"}
    assert unparsed == malformed  # refused as not a control request's shape
    assert opened.results == []  # a control request opens no session


def test_the_transport_never_shows_its_token(short_socket_path):
    token = new_token()
    transport = UnixSocketTransport(short_socket_path, hello(token, "cli"))
    assert token not in repr(transport)
    assert token not in str(transport)


async def test_the_transport_says_goodbye_last(short_socket_path):
    """With ``goodbye`` (the CLI's sessions, Task 24), the transport's last line is
    the goodbye for its hello's token, after everything the session sent. It needs a
    hello."""
    token = new_token()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(short_socket_path))
    listener.listen()
    received = bytearray()
    two_lines = threading.Event()

    def accept() -> None:
        try:
            conn, _ = listener.accept()
        except OSError:
            return  # the test failed before connecting, and closed the listener
        with conn:
            conn.settimeout(WAIT_S)
            while chunk := conn.recv(65536):
                received.extend(chunk)
                if received.count(b"\n") >= 2:
                    two_lines.set()

    thread = threading.Thread(target=accept)
    thread.start()
    try:
        transport = UnixSocketTransport(
            short_socket_path, hello(token, "cli"), goodbye=True
        )
        async with transport as (_, write):
            notification = JSONRPCNotification(
                jsonrpc="2.0", method="notifications/initialized"
            )
            await write.send(SessionMessage(notification))
            await anyio.to_thread.run_sync(two_lines.wait, WAIT_S)
        await anyio.to_thread.run_sync(thread.join, WAIT_S)
    finally:
        listener.close()
    lines = bytes(received).splitlines(keepends=True)
    assert len(lines) == 3
    assert lines[0] == hello_line(token, "cli")
    assert b"notifications/initialized" in lines[1]
    assert lines[2] == bye_line(token)
    with pytest.raises(ValueError, match="hello"):
        UnixSocketTransport(short_socket_path, None, goodbye=True)
