"""A pretend VXI-11 server on simulated time: an instrument on a network, or an adapter
with instruments behind it.

``SimGateway.connect`` stands in for the transport's own ``connect`` and gives it a
connection in memory. The server reads the calls' real bytes and answers in real bytes,
as the specification has them (VXI-11 1.0, cited by rule). ``calls`` keeps every call it
got, in order, so a test can say what may ever be sent. Nothing here opens a socket.

What it assumes beyond the specification is in ``tests/sim/assumptions/vxi11.txt``.
"""

import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

from beamfind.sim.kernel import SimDevice

PORTMAPPER, CORE = 100000, 395183
PORTMAPPER_PORT = 111
GETPORT = 3
CREATE_LINK, DEVICE_WRITE, DEVICE_READ, DESTROY_LINK = 10, 11, 12, 23
NAMES = {
    CREATE_LINK: "create_link",
    DEVICE_WRITE: "device_write",
    DEVICE_READ: "device_read",
    DESTROY_LINK: "destroy_link",
}
NOT_ACCESSIBLE, INVALID_LINK, LOCKED, IO_TIMEOUT, IO_ERROR = 3, 4, 11, 15, 17
REQCNT, CHR, END = 1, 2, 4
END_FLAG, TERMCHR_SET = 8, 0x80
LF = 10


class SimLinkDevice(Protocol):
    """What sits at the end of a link."""

    def hear(self, data: bytes, end: bool) -> int:
        """Take part of a message; ``end`` marks its last part. Returns an error code
        (Table B.2), 0 for none."""
        ...

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        """Up to ``size`` bytes of the next reply, after how many seconds they come, and
        whether they end it. None if nothing comes within ``wait_s``, and then the reply
        stays where it is."""
        ...


@dataclass
class SimAnswerer:
    """A device that answers fixed messages, each after ``delay_s``."""

    answers: Mapping[bytes, bytes]
    delay_s: float = 0.0
    heard: list[bytes] = field(default_factory=list)
    _message: bytes = b""
    _reply: bytes = b""

    def hear(self, data: bytes, end: bool) -> int:
        self._message += data
        if end:
            message, self._message = self._message, b""
            self.heard.append(message)
            self._reply = self.answers.get(message, b"")
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        if not self._reply or self.delay_s > wait_s:
            return None
        data, self._reply = self._reply[:size], self._reply[size:]
        return self.delay_s, data, not self._reply


class SimOnLink:
    """An instrument simulated for USBTMC, at the end of a link. ``heard`` is each message
    that came."""

    def __init__(
        self,
        sim: SimDevice,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        self.sim, self._clock, self._sleep = sim, clock, sleep
        self.heard: list[str] = []
        self._message = b""

    def hear(self, data: bytes, end: bool) -> int:
        self._message += data
        if end:
            message, self._message = self._message, b""
            self.heard.append(message.decode("latin-1").strip())  # or a waveform
            self.sim.handle(message)
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        until = self._clock() + wait_s
        read = getattr(self.sim, "network_transfer", self.sim.next_transfer)
        while (part := read(size)) is None:
            if self._clock() >= until:
                return None
            self._sleep(0.01)
        return 0.0, *part


@dataclass(frozen=True)
class SimCall:
    """One call the server got: its procedure, the name of its link and what it asked."""

    procedure: str
    link: str
    arguments: tuple


class SimGateway:
    """The server. ``devices`` are the links it knows, by name.

    ``locks`` is ``"offered"``, or the error code that a request for a lock gets from a
    server without any. ``locked_by_another`` names the links that another program has
    locked. ``fragment`` splits every answer into parts of that many bytes, and
    ``trickle_s`` is how long each byte of one takes to come, or 0 for all at once.
    ``late_s`` is how much later than asked it gives up a read, for a link by name. ``spoil``
    changes the next core answer's bytes, once: None in place of bytes is silence."""

    def __init__(
        self,
        devices: Mapping[str, SimLinkDevice],
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        locks: Literal["offered"] | int = "offered",
        core_port: int = 1024,
    ) -> None:
        self.devices = dict(devices)
        self.clock, self.sleep = clock, sleep
        self.locks = locks
        self.core_port = core_port
        self.max_receive = 1024
        self.locked_by_another: set[str] = set()
        self.taken: set[str] = set()  # links that nobody else can open now
        self.reachable = True
        self.silent_ports: set[int] = set()  # they accept, and never answer
        # How many connections its portmapper takes at a time. It resets any other.
        self.portmapper_takes = 99
        self.fragment: int | None = None
        self.trickle_s = 0.0
        self.late_s: dict[str, float] = {}
        self.spoil: Callable[[bytes], bytes | None] | None = None
        self.calls: list[SimCall] = []
        self.connections: list[SimStream] = []
        self._last_link = 0
        # What a link's device has said beyond a character that a read stopped at.
        self._rest: dict[str, tuple[bytes, bool]] = {}

    def connect(self, address: str, port: int, timeout_s: float) -> SimStream:
        if not self.reachable:
            self.sleep(timeout_s)
            raise TimeoutError("timed out")
        if port not in (PORTMAPPER_PORT, self.core_port):
            raise ConnectionRefusedError(111, "Connection refused")
        stream = SimStream(self, port)
        there = [s for s in self.connections if s.port == port and s.closed is None]
        if port == PORTMAPPER_PORT:
            taken = sum(not s.cut for s in there)
            stream.cut = taken >= self.portmapper_takes
        self.connections.append(stream)
        return stream

    def hang_up(self) -> None:
        """End every connection from this side, as a restart does."""
        for stream in self.connections:
            stream.ended = True

    # The calls

    def run(self, stream: SimStream, call: bytes) -> tuple[float, bytes | None]:
        """How long the call takes, and its answer's bytes as they go out."""
        xid, kind, rpc, program, version, procedure = struct.unpack_from(">6I", call)
        assert (kind, rpc) == (0, 2)
        # AUTH_NONE twice, each with no body (RFC 5531).
        assert call[24:40] == bytes(16)
        arguments = call[40:]
        if stream.port == PORTMAPPER_PORT:
            assert (program, version, procedure) == (PORTMAPPER, 2, GETPORT)
            wanted = struct.unpack(">4I", arguments)
            port = self.core_port if wanted[:3] == (CORE, 1, 6) else 0
            return 0.0, self._answer(xid, struct.pack(">I", port))
        assert (program, version) == (CORE, 1)
        delay, results = self._core(stream, procedure, arguments)
        answer: bytes | None = self._answer(xid, results)
        if self.spoil is not None:
            spoil, self.spoil = self.spoil, None
            answer = spoil(answer)
        return delay, answer

    def _answer(self, xid: int, results: bytes) -> bytes:
        body = struct.pack(">6I", xid, 1, 0, 0, 0, 0) + results
        size = self.fragment or len(body)
        parts = [body[i : i + size] for i in range(0, len(body), size)]
        last = len(parts) - 1
        return b"".join(
            struct.pack(">I", (i == last) << 31 | len(part)) + part
            for i, part in enumerate(parts)
        )

    def _core(
        self, stream: SimStream, procedure: int, arguments: bytes
    ) -> tuple[float, bytes]:
        name = NAMES.get(procedure, str(procedure))
        if procedure == CREATE_LINK:
            _, lock, wait_ms, length = struct.unpack_from(">4I", arguments)
            link = arguments[16 : 16 + length].decode("ascii")
            assert len(arguments) == 16 + length + -length % 4
            self.calls.append(SimCall(name, link, (bool(lock), wait_ms)))
            return 0.0, self._create_link(stream, link, bool(lock))
        link_id = struct.unpack_from(">I", arguments)[0]
        link = stream.links.get(link_id, "")
        if procedure == DEVICE_WRITE:
            _, io_ms, _, flags, length = struct.unpack_from(">5I", arguments)
            data = arguments[20 : 20 + length]
            assert len(arguments) == 20 + length + -length % 4
            self.calls.append(SimCall(name, link, (data, bool(flags & END_FLAG))))
            error = self._refusal(stream, link)
            if not error and length > self.max_receive:
                error = 5  # B.6.16
            if not error:
                error = self.devices[link].hear(data, bool(flags & END_FLAG))
            return 0.0, struct.pack(">2I", error, 0 if error else length)
        if procedure == DEVICE_READ:
            _, size, io_ms, _, flags, stop = struct.unpack(">6I", arguments)
            assert (flags, stop) in ((0, 0), (TERMCHR_SET, LF))
            asked = (size, io_ms, stop) if flags else (size, io_ms)
            self.calls.append(SimCall(name, link, asked))
            return self._read(stream, link, size, io_ms / 1000, stop=bool(flags))
        if procedure == DESTROY_LINK:
            self.calls.append(SimCall(name, link, ()))
            stream.links.pop(link_id, None)
            stream.locks.discard(link)
            return 0.0, struct.pack(">I", 0 if link else INVALID_LINK)
        # Nothing else is modelled: the transport has no business sending it.
        self.calls.append(SimCall(name, link, ()))
        return 0.0, struct.pack(">I", 8)

    def _create_link(self, stream: SimStream, link: str, lock: bool) -> bytes:
        error = 0
        if link not in self.devices:
            error = NOT_ACCESSIBLE
        elif link in self.taken:
            error = LOCKED
        elif lock and self.locks != "offered":
            error = self.locks
        elif lock and self._locked_for(stream, link):
            error = LOCKED  # B.6.7; without a lock, others' locks are ignored (B.6.6)
        if not error:
            self._last_link += 1
            stream.links[self._last_link] = link
            if lock:
                stream.locks.add(link)
        return struct.pack(
            ">4I", error, 0 if error else self._last_link, 0, self.max_receive
        )

    def _refusal(self, stream: SimStream, link: str) -> int:
        if not link:
            return INVALID_LINK
        return LOCKED if self._locked_for(stream, link) else 0

    def _locked_for(self, stream: SimStream, link: str) -> bool:
        """Whether somebody else has the lock. It ends with its connection (B.6.77)."""
        return link in self.locked_by_another or any(
            link in other.locks
            for other in self.connections
            if other is not stream and not other.ended and other.closed is None
        )

    def _read(
        self, stream: SimStream, link: str, size: int, timeout_s: float, *, stop: bool
    ) -> tuple[float, bytes]:
        def results(error: int, reason: int = 0, data: bytes = b"") -> bytes:
            padded = data + bytes(-len(data) % 4)
            return struct.pack(">3I", error, reason, len(data)) + padded

        error = self._refusal(stream, link)
        if error:
            return 0.0, results(error)
        began = self.clock()
        if link in self._rest:
            said = (0.0, *self._rest.pop(link))
        else:
            said = self.devices[link].say(size, timeout_s)
        if said is None:
            left = max(0.0, timeout_s - (self.clock() - began))  # ``say`` may take time
            return left + self.late_s.get(link, 0.0), results(IO_TIMEOUT)
        delay, data, ended = said
        at = data.find(LF) + 1 if stop else 0
        if at and at < len(data):
            self._rest[link], data, ended = (data[at:], ended), data[:at], False
        reason = END * ended | REQCNT * (len(data) == size) | CHR * bool(at)
        return delay, results(0, reason, data)


class SimStream:
    """One connection, as the transport's ``Stream``."""

    def __init__(self, server: SimGateway, port: int) -> None:
        self.port = port
        self.links: dict[int, str] = {}
        self.locks: set[str] = set()
        self.ended = self.cut = False  # by the server, with a reset if it's cut
        self.closed: Literal["closed", "reset"] | None = None  # by the transport
        self._server = server
        self._out = b""
        self._in = b""
        self._ready_at = 0.0

    def send(self, data: bytes, timeout_s: float) -> None:
        assert self.closed is None
        if self.cut:
            raise ConnectionResetError(104, "Connection reset by peer")
        if self.ended:
            raise BrokenPipeError(32, "Broken pipe")
        self._out += data
        while len(self._out) >= 4:
            (mark,) = struct.unpack_from(">I", self._out)
            assert mark >> 31, "the transport sends each call as one part"
            end = 4 + (mark & 0x7FFFFFFF)
            if len(self._out) < end:
                return
            call, self._out = self._out[4:end], self._out[end:]
            delay, answer = self._server.run(self, call)
            self._ready_at = self._server.clock() + delay
            if self.port not in self._server.silent_ports:
                self._in += answer or b""

    def receive(self, size: int, timeout_s: float) -> bytes:
        assert self.closed is None
        if self.ended:
            return b""
        wait = max(0.0, self._ready_at - self._server.clock())
        if not self._in or wait > timeout_s:
            self._server.sleep(timeout_s)
            raise TimeoutError("timed out")
        self._server.sleep(wait)
        if self._server.trickle_s:
            size = 1
            self._ready_at = self._server.clock() + self._server.trickle_s
        data, self._in = self._in[:size], self._in[size:]
        return data

    def quiet(self) -> bool:
        return self.closed is None and not self.ended and not self._in

    def close(self, *, reset: bool) -> None:
        if self.closed is None:
            self.closed = "reset" if reset else "closed"
