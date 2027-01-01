"""VXI-11: an instrument on a network, or one behind an adapter that speaks it.

The protocol is TCP with ONC remote procedure calls. This is a client of our own, on the
standard library alone, for the four calls it needs. Rules and tables are those of
VXI-11 Revision 1.0; the calls' framing is RFC 5531's.

- The server's portmapper says which port the core channel is on (B.1.4).
- ``create_link`` opens a link to a device by name: ``inst0``, or ``gpib0,5`` behind an
  adapter. It changes nothing on the device (B.6.8), and neither does ``destroy_link``
  (B.6.11). A link also ends with its connection.
- ``device_write`` sends a message, in pieces if it's longer than the server takes at
  once. Only the last piece has END (B.6.14).
- ``device_read`` brings bytes until END, or as many as were asked for (B.6.23). For an
  instrument that gives no END, it also stops at a line feed (``ReplyContract.until_lf``).

**What it never sends:** ``device_clear``, ``device_trigger``, ``device_remote``,
``device_local``, ``device_readstb``, ``device_docmd`` and ``device_abort``. Behind an
adapter a clear is a device clear on the GPIB, which opens relays on some instruments and
resets others, and ``device_remote`` locks panels. They aren't in this file at all.

**A lost reply ends the connection,** at once and with a reset, so that bytes this
computer still holds are dropped and can't arrive later. The transport is poisoned, as
every transport is after ambiguous I/O, until it's opened again. Nothing is ever sent
twice. What the server already had is out of reach: it may still carry out a call after
the connection has gone, and even after a newer connection's. And the instrument may
still hold a reply. Both are for whoever opens the next connection to allow for.

**Locks.** A lock keeps other VXI-11 programs off the device while the connection lasts
(B.6.77), but not anybody at its panel. The transport takes one where the
server has them. A server without locks may answer error 11, which also means that
another link has the lock. So on error 8 or 11 it asks again without one, which ignores
other people's locks (B.6.6). If somebody does have it, the first call on the link says
so, and nothing has reached the device (B.6.17, B.6.25). That can be an earlier
connection of Beamfind's own, until the server has let go of it. An adapter may also
answer 11 while its bus is in use another way. A connection opened without the lock
doesn't take it later.

**Reading without asking.** Some old instruments have a reading ready for whoever asks
them to talk. ``listen`` takes it, and hearing nothing in time is no failure of the link.

**An instrument behind an adapter** is known by the adapter. With ``adapter``, opening the
connection opens a link to the adapter alone. There are two kinds:

- One that can't say who it is. ``*IDN?`` goes to the adapter and nowhere else, and nothing
  else does. The instrument's own link opens on the same connection with the first
  ``listen``, which the worker allows only once that ``*IDN?`` has been accepted.
- One that ``answers`` it. ``ask_adapter`` puts the question to the adapter, and whoever
  accepts the reply sets ``adapter_proved``. From then on, on this connection, every message
  goes to the instrument, ``*IDN?`` too.

Until then no message for the instrument goes out.

**The instrument's link lasts for one call** (``let_go``, which the worker calls at its end),
and the next ``listen`` or message opens it again. An adapter may keep its bus for whoever has
a link to an instrument on it, so one left open would shut every other program out (bench
2026-12-25). Between calls nothing is locked either. That's so for an instrument on a port of
its own too. If the connection has died by then, as after a power cycle, opening the link is
what finds it out: ``DeviceGone``, since no message had gone out.

``receive`` is for a reply that something sent before is owed, so there every failure is
ambiguous. **Behind an adapter that reply waits for the bus too,** for up to ``BUS_WAIT_S``,
since another instrument can take it between a question and its answer. It's read again each
time that its own time passes with nothing read, which loses nothing (bench 2026-12-25: two
reads of 1 s and one of 5.5 s came to nothing, and the next had the reply, whole). Nothing is
sent again. A turn-off that waits ends that after the read under way, so it waits no longer
than for any other answer, and a stop's own questions don't wait like this. That holds for a
turn-off of any instrument at the same address: they share the bus.

**Time.** Each call gets the time left until its deadline. The server is told a little
less, so that its own time-out still arrives here (B.4.4 and Observation B.4.6).
"""

import errno
import socket
import struct
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from typing import Literal, Protocol
from weakref import WeakSet

from beamfind.transports.base import (
    AmbiguousIO,
    DeadlineExceeded,
    DeviceGone,
    NothingHeard,
    NotSent,
    ReplyContract,
    ReplyKind,
    Transport,
    TransportError,
)
from beamfind.transports.usbtmc import _unwrap

_PORTMAPPER, _PORTMAPPER_PORT, _GETPORT, _TCP = 100000, 111, 3, 6
_CORE = 395183
_CREATE_LINK, _DEVICE_WRITE, _DEVICE_READ, _DESTROY_LINK = 10, 11, 12, 23
_END_FLAG = 8  # of a write's flags: its last byte ends the message
_END, _CHR = 4, 2  # of a read's reasons: the message has ended; the character came
_TERMCHR_SET, _LF = 0x80, 10  # of a read's flags: stop at this character too
_LOCKED, _NOT_SUPPORTED, _TIMED_OUT = 11, 8, 15
_IDENTITY = "*IDN?"  # the one question for an adapter in its instrument's place
# An adapter itself, by custom: VXI-11.2 names only its buses and what's on them (B.1).
ADAPTER = "inst0"
OWN_PORT = "inst0"  # what an instrument on a port of its own calls itself, by custom
# Table B.2, in our words.
_ERRORS = {
    1: "a syntax error",
    3: "the device can't be reached",
    4: "the link is no longer valid",
    5: "a parameter error",
    8: "it doesn't support the call",
    9: "it is out of resources",
    11: "another program or an earlier connection has it locked, or its bus is in use",
    15: "the device didn't finish in time",
    17: "an I/O error",
    21: "no such address",
    23: "the call was aborted",
}

# Builder's numbers. How long opening may take, in all and for each connection; how much
# sooner than Beamfind the server gives up; what an idle connection's keepalive asks.
OPEN_S = 5.0
BUS_POLL_S = 0.2  # between a stop's tries at a bus that's in use
# How long a stop tries at an adapter's own link as it connects, and how long an answer is
# waited for behind an adapter. A 5335A listens for 15 s if it has no signal.
BUS_WAIT_S = 20.0
REREAD_S = 2.0  # each further read for it at most, since a turn-off may wait for one
CONNECT_S = 3.0
RESET_PAUSE_S = 0.2  # before the portmapper is asked again after a reset
# An adapter's portmapper takes only so many connections at a time (bench: two), and cuts off
# another one. So Beamfind's own take turns there, by address, for as long as one wait.
TURN_S = 1.0
_TURNS: dict[str, threading.Lock] = {}
# The transports in use, by address, so that each can ask whether a turn-off of another waits.
_THERE: dict[str, WeakSet[Vxi11Transport]] = {}
_THERE_LOCK = threading.Lock()
SERVER_MARGIN_S = 0.5
KEEPALIVE_S = 10
# What is taken from a server at most: in an answer beside its data, in how many parts,
# and in one read.
_ANSWER_MAX = 1024
_PARTS_MAX = 1024
_READ_MAX = 1 << 20


class Stream(Protocol):
    """One TCP connection. Every call raises OSError when it fails, TimeoutError when
    its time is over."""

    def send(self, data: bytes, timeout_s: float) -> None: ...

    def receive(self, size: int, timeout_s: float) -> bytes:
        """At least one byte and at most ``size``; b"" once the other end has closed."""
        ...

    def quiet(self) -> bool:
        """Whether it's open with nothing waiting to be read."""
        ...

    def close(self, *, reset: bool) -> None:
        """With ``reset``, drop what hasn't been sent yet."""
        ...


class _TcpStream:
    def __init__(self, sock: socket.socket) -> None:
        self._socket = sock

    def send(self, data: bytes, timeout_s: float) -> None:
        self._socket.settimeout(timeout_s)
        self._socket.sendall(data)

    def receive(self, size: int, timeout_s: float) -> bytes:
        self._socket.settimeout(timeout_s)
        return self._socket.recv(size)

    def quiet(self) -> bool:
        try:
            self._socket.setblocking(False)
            self._socket.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return True
        except OSError:
            return False
        return False  # closed by the other end, or bytes that nobody asked for

    def close(self, *, reset: bool) -> None:
        try:
            if reset:
                linger = struct.pack("ii", 1, 0)
                self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        finally:
            self._socket.close()


def tcp_connect(address: str, port: int, timeout_s: float) -> Stream:
    """A connection that sends each call at once, and notices a dead one while idle."""
    sock = socket.create_connection((address, port), timeout_s)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (
            ("TCP_KEEPIDLE", KEEPALIVE_S),
            ("TCP_KEEPINTVL", KEEPALIVE_S // 2),
            ("TCP_KEEPCNT", 3),
        ):
            if hasattr(socket, name):  # Linux has all three
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
    except BaseException:
        sock.close()
        raise
    return _TcpStream(sock)


class InUse(NotSent):
    """Error 11: another program has it, or its bus is taken. Nothing was taken."""


class _Untrusted(Exception):
    """An answer that isn't one to the call. The connection can't be used any more."""


def _opaque(data: bytes) -> bytes:
    """Bytes as an argument: their length, and zeros up to a whole word."""
    return struct.pack(">I", len(data)) + data + bytes(-len(data) % 4)


class _Program:
    """Calls to one RPC program over one connection."""

    def __init__(
        self,
        stream: Stream,
        program: int,
        version: int,
        clock: Callable[[], float],
    ) -> None:
        self.stream = stream
        self._program, self._version = program, version
        self._clock = clock
        self._xid = 0

    def call(
        self, procedure: int, arguments: bytes, end: float, data_max: int = 0
    ) -> bytes:
        """Send one call and return its results. Raises OSError or _Untrusted, and then
        the call may have been carried out or not."""
        self._xid = (self._xid + 1) & 0xFFFFFFFF
        head = (self._xid, 0, 2, self._program, self._version, procedure)
        # No credentials and no verifier (AUTH_NONE), which is all VXI-11 has.
        body = struct.pack(">6I", *head) + bytes(16) + arguments
        mark = struct.pack(">I", 0x80000000 | len(body))
        self.stream.send(mark + body, self._left(end))
        return self._results(self._record(end, _ANSWER_MAX + data_max))

    def _left(self, end: float) -> float:
        left = end - self._clock()
        if left <= 0:
            raise TimeoutError("timed out")
        return left

    def _exactly(self, size: int, end: float) -> bytes:
        got = bytearray()
        while len(got) < size:
            piece = self.stream.receive(size - len(got), self._left(end))
            if not piece:
                raise _Untrusted("the other end closed the connection")
            got += piece
        return bytes(got)

    def _record(self, end: float, size_max: int) -> bytes:
        """One answer, from its parts (RFC 5531, section 11)."""
        got = bytearray()
        for _ in range(_PARTS_MAX):
            (mark,) = struct.unpack(">I", self._exactly(4, end))
            size = mark & 0x7FFFFFFF
            if len(got) + size > size_max:
                raise _Untrusted(f"an answer of over {size_max} bytes")
            got += self._exactly(size, end)
            if mark >> 31:
                return bytes(got)
        raise _Untrusted(f"an answer in over {_PARTS_MAX} parts")

    def _results(self, answer: bytes) -> bytes:
        try:
            xid, kind, denied, _, length = struct.unpack_from(">5I", answer)
            if (xid, kind) != (self._xid, 1):
                raise _Untrusted("an answer to another call")
            if denied:
                raise _Untrusted("the server refused the call")
            start = 20 + length + -length % 4
            (status,) = struct.unpack_from(">I", answer, start)
        except struct.error:
            raise _Untrusted("an answer cut short") from None
        if status:
            raise _Untrusted(f"the server didn't run the call (RPC status {status})")
        return answer[start + 4 :]


def _words(results: bytes, count: int) -> tuple[int, ...]:
    if len(results) < 4 * count:
        raise _Untrusted("an answer cut short")
    return struct.unpack_from(f">{count}I", results)


def _cut(stream: Stream) -> None:
    """End the connection now. A failure to do so matters less than why."""
    with suppress(OSError):
        stream.close(reset=True)


_NOBODY_THERE = (errno.EHOSTUNREACH, errno.EHOSTDOWN, errno.ENETUNREACH)


def _described(error: Exception) -> str:
    return str(error) or type(error).__name__


class Vxi11Transport(Transport):
    """A Transport to the device ``link`` names, on the server at ``address``.

    After any AmbiguousIO it is poisoned until it's opened again. ``locked`` says
    whether the device's link got its lock when it was last opened on this connection, None
    before that.
    ``adapter`` is the adapter's own link, and ``answers`` whether the instrument behind it
    says who it is by itself (module docstring).

    ``late_s`` is for an instrument that can hold its bus: when a read's time is over, the
    adapter can only say so once the instrument lets go. So a read's answer is waited for
    that much longer than its time. A connection cut off before would leave the bus as it
    is, and the next call would run into it.

    ``ends_at_lf`` is for an instrument that gives no END: each of its messages ends at a
    line feed too, as a single one does with ``ReplyContract.until_lf``."""

    networked = True

    def __init__(
        self,
        address: str,
        link: str,
        *,
        adapter: str | None = None,
        answers: bool = False,
        late_s: float = 0.0,
        ends_at_lf: bool = False,
        connect: Callable[[str, int, float], Stream] = tcp_connect,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.address, self.link = address, link
        # Set by the worker for a stop: go on trying while the server says error 11.
        self.waits_for_bus = False
        # The worker's own too: whether a turn-off waits for the call under way.
        self.stop_waits: Callable[[], object] = lambda: False
        self._sleep = sleep
        self._door = adapter or link  # the link that opens with the connection
        self.own_port = adapter is None  # so there's no bus that others use
        self._asked = link if answers else self._door  # the one that *IDN? goes to
        self._late_s, self._ends_at_lf = late_s, ends_at_lf
        # Whether the adapter is the right one, on this connection.
        self.adapter_proved = False
        self._owes = self._asked  # the link of the last message, which owes any reply
        self.usb_path = None
        self.node = f"{address} {link}"
        self.poisoned = False
        self.locked: bool | None = None
        self._connect = connect
        self._clock = clock
        self._core: _Program | None = None
        # The open links by name: each one's ID, and the most bytes it takes in one write.
        self._links: dict[str, tuple[int, int]] = {}
        self._command = ""  # the last command sent, named in errors
        self._why = ""  # why it is poisoned
        # Whether a listen has opened the instrument's link on this connection.
        self._listened = False

    def open(self) -> None:
        if self._core is not None:
            raise TransportError("already open")
        with _THERE_LOCK:
            _THERE.setdefault(self.address, WeakSet()).add(self)
        end = self._clock() + OPEN_S
        try:
            try:
                port = self._core_port(end)
            except ConnectionResetError, BrokenPipeError:
                # Another program was there. No link exists yet, and nothing was asked.
                self._sleep(RESET_PAUSE_S)
                port = self._core_port(end)
            stream = self._connected(port, end)
        except (OSError, _Untrusted) as error:
            raise self._unreachable(error) from error
        core = _Program(stream, _CORE, 1, self._clock)
        try:
            until = self._clock() + BUS_WAIT_S if self.waits_for_bus else 0.0
            while (error := self._create_link(core, self._door, end)) == _LOCKED:
                if self._clock() >= until:
                    break
                self._sleep(BUS_POLL_S)
                end = self._clock() + OPEN_S
            if error:
                refused = self._refused(self._door, error)
                if self._door != self.link:
                    refused += ". Beamfind needs an adapter that answers *IDN? there"
                raise TransportError(refused)
        except (OSError, _Untrusted) as error:
            _cut(stream)
            raise self._unreachable(error) from error
        except BaseException:
            _cut(stream)
            raise
        self._core = core
        self.poisoned = False
        self._why = ""

    def _connected(self, port: int, end: float) -> Stream:
        left = end - self._clock()
        if left <= 0:
            raise TimeoutError("timed out")
        return self._connect(self.address, port, min(CONNECT_S, left))

    def _core_port(self, end: float) -> int:
        turn = _TURNS.setdefault(self.address, threading.Lock())
        mine = turn.acquire(timeout=TURN_S)
        try:
            return self._core_port_now(end)
        finally:
            if mine:
                turn.release()

    def _core_port_now(self, end: float) -> int:
        stream = self._connected(_PORTMAPPER_PORT, end)
        try:
            mapper = _Program(stream, _PORTMAPPER, 2, self._clock)
            wanted = struct.pack(">4I", _CORE, 1, _TCP, 0)
            (port,) = _words(mapper.call(_GETPORT, wanted, end), 1)
        finally:
            stream.close(reset=False)
        if not 0 < port < 65536:
            raise _Untrusted("there's no VXI-11 server")
        return port

    def _create_link(self, core: _Program, name: str, end: float) -> int:
        """Open a link, or give the server's error. The device's own takes the lock if
        there is one. An adapter's never does, since other programs ask it too."""
        for lock in (True, False) if name == self.link else (False,):
            arguments = struct.pack(">3I", 0, lock, 0) + _opaque(name.encode("ascii"))
            results = core.call(_CREATE_LINK, arguments, end)
            error, link_id, _, piece_max = _words(results, 4)
            if not (lock and error in (_NOT_SUPPORTED, _LOCKED)):
                break
        if not error:
            # B.6.3: at least 1024
            self._links[name] = link_id, piece_max or _ANSWER_MAX
            if name == self.link:
                self.locked = lock
        return error

    def _refused(self, name: str, error: int) -> str:
        why = _ERRORS.get(error, f"error {error}")
        if error == _LOCKED:
            why += ". Close the other program or wait, then call again"
        return f"{self.address} didn't open {name}: {why}"

    def _unreachable(self, error: Exception) -> TransportError:
        failed = TransportError(
            f"no VXI-11 connection to {self.address}: {_described(error)}"
        )
        failed.nobody = isinstance(error, TimeoutError) or (
            getattr(error, "errno", None) in _NOBODY_THERE
        )
        failed.adapter = failed.nobody and not self.own_port
        return failed

    def close(self) -> None:
        with _THERE_LOCK:
            _THERE.get(self.address, WeakSet()).discard(self)
        core, self._core = self._core, None
        self._links = {}
        self.locked = None
        self._listened = self.adapter_proved = False
        if core is not None and not self.poisoned:  # poisoned, it's closed already
            core.stream.close(reset=False)

    def send(self, command: str, deadline: float) -> None:
        try:
            message = (command + "\n").encode("ascii")
        except UnicodeEncodeError:
            raise ValueError(f"command is not ASCII: {command!r}") from None
        self._send(message, command, deadline)

    def send_bytes(self, message: bytes, deadline: float) -> None:
        """Send one complete binary message verbatim. Keep its bytes out of errors."""
        self._send(message, "binary message", deadline)

    def _send(self, message: bytes, command: str, deadline: float) -> None:
        core = self._ready(deadline)
        self._command = command
        link = self._asked if command == _IDENTITY else self.link
        proved = self._listened or self.adapter_proved or self._door == self.link
        if link not in self._links and proved:
            self._open_behind(core, deadline)
        if link not in self._links:
            raise NotSent(
                f"{command!r} wasn't sent: {link}'s link isn't open on this connection"
            )
        self._write(core, link, message, deadline)

    def _when_free(self, act: Callable[[], None], deadline: float) -> None:
        """For a stop, again and again while the server says that it's in use, until its
        time is over. Every try comes to nothing or is the last one."""
        while True:
            try:
                return act()
            except InUse:
                if not self.waits_for_bus or self._clock() + BUS_POLL_S >= deadline:
                    raise
                self._sleep(BUS_POLL_S)

    @property
    def asks_behind(self) -> bool:
        """Whether ``*IDN?`` goes past the adapter, to whatever has the link's address."""
        return self._door != self.link and self._asked == self.link

    @property
    def asks_adapter(self) -> bool:
        """Whether the adapter answers ``*IDN?``, since the instrument can't."""
        return self._door != self.link and not self.asks_behind

    @property
    def adapter_due(self) -> bool:
        """Whether the adapter has to be asked before the instrument on this connection."""
        return self.asks_behind and not self.adapter_proved

    def ask_adapter(self, contract: ReplyContract, deadline: float) -> bytes:
        """The adapter's reply to ``*IDN?``, asked on its own link."""
        core = self._ready(deadline)
        self._command = _IDENTITY
        self._write(core, self._door, f"{_IDENTITY}\n".encode("ascii"), deadline)
        return self.receive(contract, deadline)

    def _write(
        self, core: _Program, link: str, message: bytes, deadline: float
    ) -> None:
        """Send one message to ``link``, which owes any reply from then on."""
        self._owes = link
        self._when_free(
            lambda: self._write_once(core, link, message, deadline), deadline
        )

    def _write_once(
        self, core: _Program, link: str, message: bytes, deadline: float
    ) -> None:
        link_id, piece_max = self._links[link]
        began = self._clock()
        for start in range(0, len(message), piece_max):
            piece = message[start : start + piece_max]
            last = start + len(piece) == len(message)
            flags = _END_FLAG if last else 0
            try:
                head = (link_id, self._server_ms(deadline), 0, flags)
                arguments = struct.pack(">4I", *head) + _opaque(piece)
                results = core.call(_DEVICE_WRITE, arguments, deadline)
                error, written = _words(results, 2)
            except (OSError, _Untrusted) as e:
                raise self._ambiguous("write", _described(e)) from e
            if error == _LOCKED and start + written == 0:
                raise self._in_use(link)
            if error or written != len(piece):
                detail = (
                    _ERRORS.get(error, f"error {error}") if error else "short write"
                )
                if error == _TIMED_OUT:
                    detail = (
                        f"not taken in {max(1.0, self._clock() - began):.0f} s, because"
                        " the bus was busy or the instrument doesn't listen"
                    )
                detail += f", after {start + written} of {len(message)} bytes"
                failed = self._ambiguous("write", detail)
                failed.nobody = start + written == 0
                failed.silent = failed.nobody and error == _TIMED_OUT
                raise failed

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        core = self._usable()
        end = min(deadline, self._clock() + contract.deadline_s)
        # A reply is owed from here on, so failing to read all of it is ambiguous.
        if self._clock() >= end:
            raise self._ambiguous("read", "deadline passed before the reply was read")
        until = 0.0
        if self._door != self._owes and not self.waits_for_bus:
            until = min(deadline, self._clock() + BUS_WAIT_S)
        return self._read_message(core, self._owes, contract, end, until=until)

    def listen(self, contract: ReplyContract, deadline: float) -> bytes:
        """The next message of a device that sends one unasked. Nothing is owed yet, so
        a deadline that has passed, a dead connection, another program's lock or a device
        with nothing to say leaves everything as it was."""
        end = min(deadline, self._clock() + contract.deadline_s)
        core = self._ready(end)
        self._command = "a reading"
        if self.link not in self._links:
            self._open_behind(core, end)
            self._listened = True
        return self._read_message(core, self.link, contract, end, unasked=True)

    def _open_behind(self, core: _Program, end: float) -> None:
        """Open the instrument's link again. NotSent if it's refused, DeviceGone if there's
        no answer: while the link is closed, no message has gone through it in this call.
        An adapter may answer late, since it does one thing at a time for everybody."""
        if self._door == self.link:
            end = min(end, self._clock() + OPEN_S)

        def once() -> None:
            try:
                error = self._create_link(core, self.link, end)
            except (OSError, _Untrusted) as e:
                # So whatever comes next in this call finds it dead too.
                _cut(core.stream)
                raise self._gone(_described(e)) from e
            if error:
                raise (InUse if error == _LOCKED else NotSent)(
                    f"{self._refused(self.link, error)}. Nothing reached the instrument."
                    " Check that it's on, and that this link is the right one"
                )

        self._when_free(once, end)

    def let_go(self, deadline: float) -> None:
        """At the end of a call: close the instrument's link, so that other programs can use
        it, or the bus it's on. If that fails, end the connection, which closes it
        too, and the next call opens a new one. Never raises for the other end's sake."""
        self.waits_for_bus = False  # a stop is over
        if self._core is None or self.poisoned:
            return
        link = self._links.pop(self.link, None)
        if link is None:
            return
        try:
            answer = self._core.call(
                _DESTROY_LINK, struct.pack(">I", link[0]), deadline
            )
            closed = _words(answer, 1) == (0,)
        except OSError, _Untrusted:
            closed = False
        if not closed:
            _cut(self._core.stream)

    def _read_message(
        self,
        core: _Program,
        link: str,
        contract: ReplyContract,
        end: float,
        *,
        unasked: bool = False,
        until: float = 0.0,
    ) -> bytes:
        """``until`` is how long to go on reading if nothing comes by ``end``, 0 for not."""
        if contract.kind not in (ReplyKind.LINE, ReplyKind.BLOCK, ReplyKind.BINARY):
            raise ValueError(f"no VXI-11 reply to read for a {contract.kind} contract")
        until_lf = contract.until_lf or (self._ends_at_lf and link == self.link)
        contract = replace(contract, until_lf=until_lf)
        data = bytearray()
        while True:
            got = len(data)
            error, reason, piece = self._read_piece(core, link, contract, got, end)
            data += piece
            again = self.waits_for_bus and self._clock() + BUS_POLL_S < end
            if error == _LOCKED and not data and again:
                self._sleep(BUS_POLL_S)
                continue
            waits = self._clock() + SERVER_MARGIN_S < until
            if error == _TIMED_OUT and not data and waits and not self._stop_there():
                end = min(until, self._clock() + min(contract.deadline_s, REREAD_S))
                continue
            if unasked and error == _LOCKED and not data:
                raise self._in_use(link)
            if unasked and error == _TIMED_OUT and not data:
                raise NothingHeard(
                    f"{link} at {self.address} had nothing to say in time"
                )
            if error:
                detail = _ERRORS.get(error, f"error {error}")
                raise self._ambiguous("read", f"{detail}, after {len(data)} bytes")
            if reason & _END or (contract.until_lf and reason & _CHR):
                return _unwrap(contract, bytes(data))
            if not piece:
                raise self._ambiguous("read", "an empty answer that doesn't end")
            if len(data) > contract.max_bytes:
                detail = f"over {contract.max_bytes} bytes with no end of message"
                raise self._ambiguous("read", detail)

    def _stop_there(self) -> bool:
        """Whether a turn-off waits or runs, of this instrument or another at the address."""
        with _THERE_LOCK:
            there = [*_THERE[self.address]]
        return any(each.waits_for_bus or each.stop_waits() for each in there)

    def _read_piece(
        self, core: _Program, link: str, contract: ReplyContract, got: int, end: float
    ) -> tuple[int, int, bytes]:
        """One device_read: its error, why it ended and its bytes."""
        # One more than the cap allows, so a reply that fits exactly is told apart from
        # one that runs over.
        size = min(contract.max_bytes - got + 1, _READ_MAX)
        try:
            stop = (_TERMCHR_SET, _LF) if contract.until_lf else (0, 0)
            arguments = (self._links[link][0], size, self._server_ms(end), 0, *stop)
            packed = struct.pack(">6I", *arguments)
            late = self._late_s if link == self.link else 0.0
            results = core.call(_DEVICE_READ, packed, end + late, data_max=size)
            error, reason, length = _words(results, 3)
            piece = results[12 : 12 + length]
            if length > size or len(piece) != length:
                raise _Untrusted("its length doesn't match its bytes")
        except (OSError, _Untrusted) as e:
            detail = f"{_described(e)}, after {got} bytes"
            raise self._ambiguous("read", detail) from e
        return error, reason, piece

    def read_stb(self, deadline: float) -> int:
        raise TransportError("Beamfind doesn't send a status poll over VXI-11")

    def clear(self, deadline: float) -> None:
        raise TransportError(
            "Beamfind doesn't send a clear over VXI-11: behind an adapter it would reset"
            " the instrument. Open a new connection instead"
        )

    def poison(self, reason: str) -> None:
        if self._core is not None and not self.poisoned:
            _cut(self._core.stream)
        self.poisoned = True
        self._why = reason

    def _usable(self) -> _Program:
        if self._core is None:
            raise TransportError("not open")
        if self.poisoned:
            raise TransportError(f"needs recovery: {self._why}")
        return self._core

    def _ready(self, deadline: float) -> _Program:
        """The core channel, for a call that nothing sent before depends on."""
        core = self._usable()
        if self._clock() >= deadline:
            raise DeadlineExceeded("deadline passed; nothing was sent")
        if not core.stream.quiet():
            raise self._gone("it has ended or is out of step")
        return core

    def _gone(self, why: str) -> DeviceGone:
        gone = DeviceGone(
            f"the connection to {self.address}: {why}; this message wasn't sent"
        )
        gone.write_not_started = True  # type: ignore[attr-defined]
        return gone

    def _server_ms(self, end: float) -> int:
        """The time the server gets: what's left, less a margin for its answer."""
        left = end - self._clock()
        if left <= 0:
            raise TimeoutError("timed out")
        return max(1, int(1000 * (left - min(SERVER_MARGIN_S, left / 4))))

    def _in_use(self, link: str) -> NotSent:
        return InUse(
            f"{link} at {self.address}: {_ERRORS[_LOCKED]}. So {self._command!r} was"
            " refused, and none of it reached the instrument. Close the other program or"
            " wait, then call again"
        )

    def _ambiguous(self, phase: Literal["write", "read"], detail: str) -> AmbiguousIO:
        error = AmbiguousIO(phase, self._command, detail)
        self.poison(str(error))
        return error
