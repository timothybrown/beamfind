"""USBTMC through the Linux kernel's ``usbtmc`` driver (Design 3.2, 5.2).

What the driver does, from its source (7.2.15's ``drivers/usb/class/usbtmc.c``):
- ``write()`` sends one message with EOM set.
- Every ``read()`` sends a new REQUEST_DEV_DEP_MSG_IN and returns one device transfer,
  of at most the size asked for. ``MSG_IN_ATTR`` then gives that transfer's EOM bit.
- ``USBTMC_IOCTL_WRITE`` can send just the request, leaving collection to user space.
- ``USBTMC_IOCTL_READ`` collects bulk-IN data, header included, without a request.
- A late reply to an earlier request carries an old tag, and ``read()`` returns
  nothing for it. So a zero-length read always means something went wrong.
- ``READ_STB`` reads the status byte as it is at that moment.

The transport reads each reply until EOM, polls the status byte for MAV first where
the instrument supports it, and treats any I/O that fails partway as ambiguous.

For an instrument a class control request could hang (the scope: a clear sent while
the MSO2024B was busy hung its USB link until a power cycle), its driver declares
``no_class_requests``, and the App bars the transport its worker uses
(``bar_class_requests``), so no clear or status-byte read reaches it. Barred, a transport opens only a kernel port this package knows, the real
node's or the simulator's, since only their paths to the device it can bar.
"""

import ctypes
import errno
import fcntl
import math
import os
import signal
import struct
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import StrEnum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeadlineExceeded,
    DeviceGone,
    ReplyContract,
    ReplyKind,
    Transport,
    TransportError,
)

if TYPE_CHECKING:
    from beamfind.transports.discovery import DeviceNode

# The ioctl numbers in linux/usb/tmc.h, built as Linux's generic _IOC does. They're
# Linux's: the simulated test suite also runs on macOS, where nothing issues them.
_IOC_NONE, _IOC_WRITE, _IOC_READ = 0, 1, 2
_USBTMC_IOC_TYPE = 91


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (_USBTMC_IOC_TYPE << 8) | nr


SET_TIMEOUT = _ioc(_IOC_WRITE, 10, 4)  # __u32 milliseconds, per descriptor
WRITE = _ioc(_IOC_READ | _IOC_WRITE, 13, 12 + struct.calcsize("P"))
READ = _ioc(_IOC_READ | _IOC_WRITE, 14, 12 + struct.calcsize("P"))
MSG_IN_ATTR = _ioc(_IOC_READ, 24, 1)  # __u8: the last transfer's attributes
PULSE = _ioc(_IOC_NONE, 1, 0)  # INDICATOR_PULSE
ABORT_IN = _ioc(_IOC_NONE, 4, 0)  # INITIATE_ABORT_BULK_IN, and what follows it
CLEAR = _ioc(_IOC_NONE, 2, 0)  # INITIATE_CLEAR, then the bulk-OUT halt is cleared
CLEAR_OUT_HALT = _ioc(_IOC_NONE, 6, 0)
CLEAR_IN_HALT = _ioc(_IOC_NONE, 7, 0)
READ_STB = _ioc(_IOC_READ, 18, 1)  # __u8: the IEEE 488.2 status byte
AUTO_ABORT = _ioc(_IOC_WRITE, 25, 1)  # __u8: abort the bulk transfer after an error

# The kernel refuses a shorter timeout (USBTMC_MIN_TIMEOUT; SET_TIMEOUT gives EINVAL).
MIN_TIMEOUT_MS = 100
# Builder's number (Global Constraints): how often receive() polls for MAV.
POLL_INTERVAL_S = 0.05

EOM = 0x01  # bit 0 of MSG_IN_ATTR: this transfer ends the message
MAV = 0x10  # bit 4 of the status byte: a reply is waiting

# Errors that mean the device was unplugged or its node vanished. Python would raise
# ESHUTDOWN as a BrokenPipeError, which must not pass for the 2230's EPIPE wedge.
_GONE_ERRNOS = frozenset({errno.ENODEV, errno.ENOENT, errno.ESHUTDOWN})


class RawReadTimeout(TimeoutError):
    """A raw bulk-IN read timed out after transferring exactly zero bytes."""


class KernelPort(Protocol):
    """One open descriptor on the usbtmc driver, as user space sees it."""

    def write(self, data: bytes) -> int:
        """Send one message, with EOM. Returns the number of bytes written."""
        ...

    def read(self, size: int) -> bytes:
        """One request: up to ``size`` bytes of one device transfer."""
        ...

    def request_read(self, size: int) -> None:
        """Request one transfer without collecting or discarding any reply."""
        ...

    def read_raw(self, size: int) -> tuple[bytes, bool]:
        """Collect a queued transfer (payload, EOM) without sending a request.

        RawReadTimeout means no transfer arrived. Even an empty payload arrived
        with a header, so it is a transfer.
        """
        ...

    def transfer_attributes(self) -> int:
        """The byte from ``MSG_IN_ATTR`` for the last transfer read; bit 0 is EOM."""
        ...

    def set_timeout(self, ms: int) -> None:
        """Set the timeout of later calls. Raises ValueError below 100 ms."""
        ...

    def read_stb(self) -> int:
        """The status byte now (``READ_STB``). Raises TimeoutError."""
        ...

    def clear(self) -> None:
        """USBTMC INITIATE_CLEAR (``CLEAR``)."""
        ...

    def abort(self) -> None:
        """End the transfer under way (``ABORT_IN``). Only for a UsbGpib."""
        ...

    def pulse(self) -> None:
        """USBTMC INDICATOR_PULSE (``PULSE``). Only for a UsbGpib."""
        ...

    def close(self) -> None: ...


def _describe(error: OSError) -> str:
    name = errno.errorcode.get(error.errno) if error.errno else None
    text = error.strerror or str(error) or type(error).__name__
    return f"{name}: {text}" if name else text


@contextmanager
def _signals_blocked() -> Iterator[None]:
    """Block every signal in this thread for the duration.

    The kernel waits interruptibly while it collects a transfer longer than its 4 KiB
    buffer, and in READ_STB on a device with an interrupt endpoint. A signal there
    makes the call fail with EINTR, and Python retries it, so a read would send a
    second request in the middle of a transfer. Blocked here, a signal goes to another
    thread, or waits until the call returns.
    """
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


class FdKernelPort(KernelPort):
    """A ``/dev/usbtmcN`` node, held under an advisory ``flock`` (Design 5.3).

    ``ENODEV``, ``ENOENT`` and ``ESHUTDOWN`` raise DeviceGone; every other OSError
    passes through as Python raises it (TimeoutError, BrokenPipeError, ...).
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        fd = self._call(os.open, self.path, os.O_RDWR | os.O_CLOEXEC)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise TransportError(
                    f"{self.path} is in use by another process"
                ) from None
            # Off by default, but set explicitly: an abort is a class control
            # request, like the clear that hung the scope, so none goes unasked.
            self._call(fcntl.ioctl, fd, AUTO_ABORT, struct.pack("B", 0))
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def write(self, data: bytes) -> int:
        return self._call(os.write, self._fd, data)

    def read(self, size: int) -> bytes:
        with _signals_blocked():
            return self._call(os.read, self._fd, size)

    def request_read(self, size: int) -> None:
        # REQUEST_DEV_DEP_MSG_IN, no termination character. Use the bench's
        # tag. Recovery collects every tag in order, including older ones.
        packet = ctypes.create_string_buffer(12)
        struct.pack_into("<BBBxI4x", packet, 0, 2, 0x55, 0xAA, size)
        message = bytearray(12 + struct.calcsize("P"))
        struct.pack_into("=III", message, 0, len(packet), 0, 0)
        struct.pack_into("P", message, 12, ctypes.addressof(packet))
        with _signals_blocked():
            self._call(fcntl.ioctl, self._fd, WRITE, message)
        if struct.unpack_from("=I", message, 4)[0] != len(packet):
            raise OSError(errno.EIO, "short USBTMC read request")

    def read_raw(self, size: int) -> tuple[bytes, bool]:
        # linux/usb/tmc.h: packed usbtmc_message. Allow a DEV_DEP_MSG_IN
        # header and up to three bytes of padding after the payload.
        capacity = 12 + ((size + 3) & ~3)
        buffer = ctypes.create_string_buffer(capacity)
        # Give ioctl a buffer larger than Python's 1024-byte scratch space so
        # the kernel's transferred count is visible even on error. Require it
        # to have been filled in before accepting zero.
        message = bytearray(1025)
        struct.pack_into("=III", message, 0, capacity, 0xFFFFFFFF, 0)
        struct.pack_into("P", message, 12, ctypes.addressof(buffer))
        with _signals_blocked():
            try:
                self._call(fcntl.ioctl, self._fd, READ, message)
            except TimeoutError as error:
                count = struct.unpack_from("=I", message, 4)[0]
                if error.errno == errno.ETIMEDOUT and count == 0:
                    raise RawReadTimeout(error.errno, "no bulk-IN data") from error
                raise
        count = struct.unpack_from("=I", message, 4)[0]
        if not 12 <= count <= capacity:
            raise OSError(errno.EIO, f"invalid raw transfer size: {count}")
        kind, tag, inverse, length, attributes = struct.unpack_from("<BBBxIB", buffer)
        if kind != 2 or not tag or tag ^ inverse != 0xFF:
            raise OSError(errno.EIO, "invalid DEV_DEP_MSG_IN header")
        if length > size or not 0 <= count - 12 - length <= (-length % 4):
            raise OSError(errno.EIO, "raw transfer doesn't match its declared length")
        return buffer[12 : 12 + length], bool(attributes & EOM)

    def transfer_attributes(self) -> int:
        result = bytearray(1)
        self._call(fcntl.ioctl, self._fd, MSG_IN_ATTR, result)
        return result[0]

    def set_timeout(self, ms: int) -> None:
        if ms < MIN_TIMEOUT_MS:
            raise ValueError(f"timeout {ms} ms is below the kernel's {MIN_TIMEOUT_MS}")
        self._call(fcntl.ioctl, self._fd, SET_TIMEOUT, struct.pack("I", ms))

    def read_stb(self) -> int:
        result = bytearray(1)
        with _signals_blocked():
            self._call(fcntl.ioctl, self._fd, READ_STB, result)
        return result[0]

    def clear(self) -> None:
        self._call(fcntl.ioctl, self._fd, CLEAR)

    def abort(self) -> None:
        self._call(fcntl.ioctl, self._fd, ABORT_IN)

    def pulse(self) -> None:
        self._call(fcntl.ioctl, self._fd, PULSE)

    def close(self) -> None:
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            os.close(fd)

    def _call[T](self, function: Callable[..., T], *args) -> T:
        try:
            return function(*args)
        except OSError as error:
            if error.errno in _GONE_ERRNOS:
                raise DeviceGone(f"{self.path}: {_describe(error)}") from error
            raise


class ClassRequestRefused(TransportError):
    """A USBTMC class control request (a clear or a status-byte read) refused before
    it reached the port: nothing was sent."""


class ForeignTransport(TransportError):
    """A transport or kernel port refused before anything is sent through it, because
    its class control requests can't be barred (``bar_class_requests``)."""


class StbMode(StrEnum):
    """How receive() waits for a reply; set per driver from the bench probe."""

    NONE = auto()  # read at once, blocking until the reply comes or the timeout
    POLL = auto()  # poll the status byte until MAV, then read


def _timeout_ms(remaining_s: float) -> int:
    return max(MIN_TIMEOUT_MS, math.ceil(remaining_s * 1000))


class UsbtmcTransport(Transport):
    """A Transport over a KernelPort that ``open_port`` opens afresh on each open().

    After any AmbiguousIO the transport is poisoned: send, receive and read_stb
    refuse without I/O until clear() succeeds or it is reopened. ``device`` is the
    USB device discovery found for it (``open_usbtmc``), or None. Once barred
    (``bar_class_requests``) it sends no class control request at all.
    """

    # The most bytes that one read asks for, where the family's link says so
    # (``Usbtmc.max_request``). None: as many as the reply may still have.
    max_request: int | None = None
    # The family's pauses (``pace``), or None for a link that never waits.
    _pauses: tuple[float, float] | None = None
    _hurried = False  # whether the next message is a stop's, which can't wait
    _last_talk = _next_send = 0.0

    def __init__(
        self,
        open_port: Callable[[], KernelPort],
        stb_mode: StbMode,
        usb_path: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        node: str | None = None,
        *,
        device: DeviceNode | None = None,
    ) -> None:
        self.stb_mode = stb_mode
        self.usb_path = usb_path
        self.node = node
        self.device = device
        self.poisoned = False
        self._open_port = open_port
        self._clock = clock
        self._sleep = sleep
        self._port: KernelPort | None = None
        self._command = ""  # the last command sent, named in errors
        self._why = ""  # why it is poisoned
        self._barred: str | None = None  # why class requests are refused, if they are
        self._on_foreign: Callable[[ForeignTransport], None] | None = None

    def pace(self, after_reply_s: float, after_set_s: float) -> None:
        """From now on, wait between messages as ``LineTransport`` does: ``after_reply_s``
        behind a reply, and ``after_set_s`` behind the opening, a clear and anything sent
        that gets no reply. Only such a link has ``last_look`` (see ``Transport``)."""
        self._pauses = after_reply_s, after_set_s
        self.last_look: Callable[[], None] | None = None

    def hurry(self, *, asks: bool = False) -> None:
        """The next message is a stop. It waits only ``after_reply_s``, behind whatever went
        either way last. What's sent after it waits as long as ever, also if the stop didn't
        go out. With ``asks`` it's the question before a stop, on a new connection, and waits
        as long as ever too: the stop comes right behind its answer, and a setting may just
        have gone out on the connection before."""
        self._hurried = not asks

    def bar_class_requests(
        self,
        why: str,
        on_foreign: Callable[[ForeignTransport], None] | None = None,
    ) -> None:
        """From now on, send no class control request, for ``why``: clear and
        read_stb raise ClassRequestRefused before they reach the port, and receive
        reads each reply at once, never polling the status byte (``stb_mode``
        becomes NONE). It can't be undone, and only ``clear_for_stop`` goes past it.
        ``on_foreign`` is told of a port that ``open`` refuses."""
        if not why:
            raise ValueError("say why class requests are barred: it can't be undone")
        self._on_foreign = on_foreign
        self._barred = why
        self.stb_mode = StbMode.NONE

    def open(self) -> None:
        """Open a new port. Barred, it takes only a port whose every path to the
        device this module knows (``_bars_port``): any other is closed without
        anything sent through it, and ForeignTransport raised, once ``on_foreign``
        has been told. The port's own close is driver code, so it may do I/O."""
        self._attach_port()
        self.poisoned = False
        self._why = ""

    def _attach_port(self) -> None:
        """Open the port without assuming a fresh descriptor clears the link."""
        if self._port is not None:
            raise TransportError("already open")
        port = self._open_port()
        if self._barred is not None and not _bars_port(port):
            refusal = ForeignTransport(
                f"{self._barred}, but its kernel port ({type(port).__qualname__}) is"
                " neither the real node's nor the simulator's, so its class requests"
                " can't be barred. Nothing was sent through it, but it was closed,"
                " and a port's own close may have done I/O"
            )
            try:
                port.close()
            except Exception as e:  # noqa: BLE001 - the refusal is what matters
                refusal.add_note(f"closing the port failed too: {e!r}")
            if self._on_foreign is not None:
                self._on_foreign(refusal)
            raise refusal
        self._port = port
        self._talked()  # something sent on the connection before may just have arrived

    def close(self) -> None:
        port, self._port = self._port, None
        if port is not None:
            port.close()

    def send(self, command: str, deadline: float) -> None:
        only_this = self._taken_out()
        port = self._usable()
        try:
            message = (command + "\n").encode("ascii")
        except UnicodeEncodeError:
            raise ValueError(f"command is not ASCII: {command!r}") from None
        self._pause(deadline, *only_this)
        self._write(port, message, command, deadline)

    def send_bytes(self, message: bytes, deadline: float) -> None:
        """Send one complete binary message verbatim. Keep its bytes out of errors."""
        only_this = self._taken_out()
        port = self._usable()
        self._pause(deadline, *only_this)
        self._write(port, message, "binary message", deadline)

    def _talked(self, *, replied: bool = False) -> None:
        """The next message waits from now on."""
        if self._pauses is not None:
            self._last_talk = self._clock()
            self._next_send = self._last_talk + self._pauses[0 if replied else 1]

    def _taken_out(self) -> tuple[bool, Callable[[], None] | None]:
        """What's for this one message: whether it's in a hurry, and the worker's look."""
        hurried, self._hurried = self._hurried, False
        look = None
        if self._pauses is not None:
            look, self.last_look = self.last_look, None
        return hurried, look

    def _pause(
        self, deadline: float, hurried: bool, look: Callable[[], None] | None
    ) -> None:
        """Wait until the next message may go, then look for a stop that came meanwhile.
        If that raises, nothing was sent."""
        if self._pauses is None:
            return
        due = self._next_send
        if hurried:
            due = min(due, self._last_talk + self._pauses[0])
        if due >= deadline:
            raise DeadlineExceeded("no time for the gap before the next command")
        if (gap := due - self._clock()) > 0:
            self._sleep(gap)
        if look is not None:
            look()

    def _write(
        self, port: KernelPort, message: bytes, command: str, deadline: float
    ) -> None:
        try:
            port.set_timeout(self._timeout_until(deadline))
        except (DeviceGone, OSError) as error:
            # The same failure during port.write can mean the command arrived.
            # Keep the original error for the worker's recovery decision.
            error.write_not_started = True  # type: ignore[attr-defined]
            raise
        self._command = command
        try:
            written = port.write(message)
        except OSError as error:
            raise self._ambiguous("write", _describe(error)) from error
        finally:  # even a failed write may have reached the instrument
            self._talked()
        if written != len(message):
            detail = f"short write: {written} of {len(message)} bytes"
            raise self._ambiguous("write", detail)

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        if contract.kind not in (ReplyKind.LINE, ReplyKind.BLOCK, ReplyKind.BINARY):
            raise ValueError(f"no USBTMC reply to read for a {contract.kind} contract")
        port = self._usable()
        end = min(deadline, self._clock() + contract.deadline_s)
        # A reply is owed from here on, so failing to read all of it is ambiguous.
        if self._clock() >= end:
            raise self._ambiguous("read", "deadline passed before the reply was read")
        try:
            if self.stb_mode is StbMode.POLL and self._barred is None:
                self._await_mav(port, end)
            raw = self._read_message(port, contract.max_bytes, end)
        except OSError as error:
            raise self._ambiguous("read", _describe(error)) from error
        self._talked(replied=True)
        return _unwrap(contract, raw)

    def read_stb(self, deadline: float) -> int:
        self._refuse_class_request("status-byte read")
        port = self._usable()
        port.set_timeout(self._timeout_until(deadline))
        try:
            return port.read_stb()
        except OSError as error:
            raise self._ambiguous("read", f"status byte: {_describe(error)}") from error

    def clear(self, deadline: float) -> None:
        self._refuse_class_request("clear")
        self._clear(deadline)

    def clear_for_stop(self, deadline: float) -> None:
        """The one clear that goes past the bar: a stop's last resort on an instrument
        that nobody has confirmed, which didn't say who it is on a new connection. The
        worker sends it (``InstrumentWorker._identify_for_stop``), and only to an
        instrument with outputs, so never to a scope."""
        self._clear(deadline)

    def _clear(self, deadline: float) -> None:
        port = self._require_open()
        if self._clock() >= deadline:
            raise DeadlineExceeded("deadline passed before the clear; nothing was sent")
        # The kernel's clear runs on its own 5 s control-request timeouts, not the
        # descriptor's, so no timeout is set. Once it starts, a failure leaves the
        # device's state unknown.
        self.poisoned = True
        self._why = "a clear did not finish"
        try:
            port.clear()
        except OSError as error:
            self._why = f"USBTMC clear failed: {_describe(error)}"
            raise TransportError(self._why) from error
        self._talked()
        self.poisoned = False
        self._why = ""

    def poison(self, reason: str) -> None:
        self.poisoned = True
        self._why = reason

    def _refuse_class_request(self, request: str) -> None:
        if self._barred is not None:
            raise ClassRequestRefused(
                f"{self._barred}, so the {request} was refused; nothing was sent"
            )

    def _require_open(self) -> KernelPort:
        if self._port is None:
            raise TransportError("not open")
        return self._port

    def _usable(self) -> KernelPort:
        port = self._require_open()
        if self.poisoned:
            raise TransportError(f"needs recovery: {self._why}")
        return port

    def _timeout_until(self, deadline: float) -> int:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise DeadlineExceeded("deadline passed; nothing was sent")
        return _timeout_ms(remaining)

    def _ambiguous(self, phase: Literal["write", "read"], detail: str) -> AmbiguousIO:
        error = AmbiguousIO(phase, self._command, detail)
        self.poisoned = True
        self._why = str(error)
        return error

    def _await_mav(self, port: KernelPort, end: float) -> None:
        while True:
            port.set_timeout(_timeout_ms(end - self._clock()))
            if port.read_stb() & MAV:
                return
            self._sleep(POLL_INTERVAL_S)
            if self._clock() >= end:
                raise self._ambiguous("read", "no reply: MAV never set")

    def _read_message(self, port: KernelPort, max_bytes: int, end: float) -> bytes:
        return self._read_into(port, bytearray(), max_bytes, end)

    def _read_into(
        self, port: KernelPort, data: bytearray, max_bytes: int, end: float
    ) -> bytes:
        # A transport that can resume a cut reply keeps the partial message.
        while True:
            remaining = end - self._clock()
            if remaining <= 0:
                detail = f"deadline passed after {len(data)} bytes, before EOM"
                raise self._ambiguous("read", detail)
            port.set_timeout(_timeout_ms(remaining))
            # One more than the cap allows, so a reply that fits exactly is told
            # apart from one that runs over.
            if self._read_transfer(port, data, max_bytes - len(data) + 1):
                return bytes(data)
            if len(data) > max_bytes:
                detail = f"over {max_bytes} bytes with no end of message"
                raise self._ambiguous("read", detail)

    def _read_transfer(self, port: KernelPort, data: bytearray, size: int) -> bool:
        """Issue one request, append the transfer and report EOM."""
        chunk = port.read(min(size, self.max_request or size))
        if not chunk:
            detail = "zero-length read: an empty transfer, or a late reply"
            raise self._ambiguous("read", detail)
        data += chunk
        return bool(port.transfer_attributes() & EOM)


def _without_class_requests(
    opener: Callable[[], Transport],
    unit: str,
    fail_closed: Callable[[str, ForeignTransport], None],
    reason: str,
) -> Callable[[], Transport]:
    """``opener``, its every transport barred from USBTMC class control requests
    before it opens (``bar_class_requests``), its driver's own ``open_transport``'s
    included, for a unit whose driver declares ``no_class_requests``, the ``reason``.

    Only a UsbtmcTransport itself, never a subclass, can be barred: any other could
    send one from its own open or receive, so it is refused unopened. That refusal,
    or the barred transport's of a port of the family's own, fails the unit closed:
    ``fail_closed`` is told, and from then on every open fails before ``opener`` is
    asked. This bounds the framework's paths to the device; driver code is trusted: a
    family that opened the node itself could send what it liked."""
    why = f"{unit}: {reason}"
    refusals: list[ForeignTransport] = []  # the one, once there is one

    def refused(error: ForeignTransport) -> None:
        refusals.append(error)
        fail_closed(unit, error)

    def open_transport() -> Transport:
        if refusals:
            raise ForeignTransport(
                f"{refusals[0]}; nothing is opened until the service restarts"
            )
        transport = opener()
        if type(transport) in _of_other_links():
            return transport
        if type(transport) is not UsbtmcTransport:
            error = ForeignTransport(
                f"{why}, but its transport ({type(transport).__qualname__}) isn't a"
                " UsbtmcTransport, so its class requests can't be barred; nothing was"
                " opened"
            )
            refused(error)
            raise error
        transport.bar_class_requests(why, refused)
        return transport

    return open_transport


def _of_other_links() -> tuple[type[Transport], ...]:
    """The transports that have no USBTMC class request to bar: this package's own over a
    serial line or a network, and as before no subclass, which could be anything."""
    from beamfind.transports.line import LineTransport  # they import this module
    from beamfind.transports.serial import SerialTransport
    from beamfind.transports.vxi11 import Vxi11Transport

    return LineTransport, SerialTransport, Vxi11Transport


def _bars_port(port: KernelPort) -> bool:
    """Whether a barred transport can keep every class request off ``port``: only
    the real node's port and the simulator's, whose every path to the device this
    package knows, so a family's own port, a subclass of either included, is not."""
    from beamfind.sim.kernel import SimKernelPort  # the simulator imports this module

    kind = type(port)  # compared by identity: a class may compare equal to anything
    return kind is FdKernelPort or kind is SimKernelPort


def _unwrap(contract: ReplyContract, raw: bytes) -> bytes:
    if len(raw) > contract.max_bytes:
        raise ContractViolation(
            f"reply of {len(raw)} bytes is over its {contract.max_bytes}-byte cap"
        )
    if contract.kind is ReplyKind.LINE:
        return raw.removesuffix(b"\n")
    if contract.kind is ReplyKind.BLOCK:
        return _block_payload(raw)
    return raw


def format_block(payload: bytes) -> bytes:
    """Frame the payload as a definite-length block, without a terminator."""
    length = str(len(payload)).encode("ascii")
    if len(length) > 9:
        raise ValueError("a definite-length block takes at most nine length digits")
    return b"#" + str(len(length)).encode("ascii") + length + payload


def _block_header(raw: bytes | bytearray) -> tuple[int, int]:
    """The start and declared length of the payload in a definite-length block."""
    count = raw[1:2]
    if raw[:1] != b"#" or not count.isdigit() or count == b"0":
        raise ContractViolation(f"not a definite-length block: {raw[:16]!r}")
    start = 2 + int(count)
    length_field = raw[2:start]
    if len(length_field) != int(count) or not length_field.isdigit():
        raise ContractViolation(f"bad block header: {raw[:16]!r}")
    return start, int(length_field)


def _block_payload(raw: bytes) -> bytes:
    """The payload of ``#<n><len><payload>``, with one optional LF after it."""
    start, length = _block_header(raw)
    payload, rest = raw[start : start + length], raw[start + length :]
    if len(payload) != length or rest not in (b"", b"\n"):
        raise ContractViolation(
            f"block header says {length} bytes; {len(raw) - start} follow it"
        )
    return payload
