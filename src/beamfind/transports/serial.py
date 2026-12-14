"""A line-and-prompt link over RS-232, for meters such as the DMM4020.

The meter reads one command per line and answers every line with its reply lines,
then a prompt line: ``=>`` when it carried the line out, ``?>`` for a command error,
``!>`` for an execution error. It does so with echo off (bench, 2026-12-13). So every
line is a transaction that ends at its prompt, and a line with no prompt by its
deadline is ambiguous.

What else the bench showed that this relies on:
- Replies wait in the host's receive buffer, so a reply never read comes back to the
  next read. ``send`` empties the buffer first and keeps what it finds, which never
  becomes part of the next reply.
- A partial line waits for its terminator indefinitely. Ctrl-C (0x03) clears it,
  drops whatever is queued and answers ``=>`` at once, changing no setting. It's
  the first byte on every new connection, and ``clear``.
- While a panel menu is open, lines get no answer at all, but Ctrl-C still answers.

Reads follow pyserial's rules: ``read(n)`` returns once n bytes have come, or with
what came before ``timeout``. pyserial itself is imported only by
``open_serial_port``, so importing this module doesn't need it.
"""

import errno
import grp
import os
import termios
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeadlineExceeded,
    DeviceGone,
    InstrumentRefused,
    ReplyContract,
    ReplyKind,
    Transport,
    TransportError,
)

if TYPE_CHECKING:
    from beamfind.transports.discovery import DeviceNode

READY = "=>"
COMMAND_ERROR = "?>"
EXECUTION_ERROR = "!>"
_PROMPTS = (READY, COMMAND_ERROR, EXECUTION_ERROR)
_READY = READY.encode("ascii")
_REFUSALS: dict[bytes, Literal["?>", "!>"]] = {b"?>": "?>", b"!>": "!>"}

OPEN_CLEAR_S = 1.0  # the open's clear; Ctrl-C answers at once (bench, 2026-12-13)
DRAIN_QUIET_S = 0.05  # the clear's drain ends once the port has been quiet this long,
DRAIN_MAX_S = 0.3  # or after this long, as a PRINT stream at rate F is never quiet
READ_CHUNK = 64  # the most bytes one read takes
_BEFORE_SEND = "emptying the port before sending it: "  # nothing was written

NO_ANSWER = (
    "no answer to Ctrl-C: check the meter's RS-232 settings against the bench file"
    " (baud, data bits, parity, stop bits, flow control)"
)

_PARITY = {"none": "N", "even": "E", "odd": "O"}  # pyserial's PARITY_* values
# Errors that mean the cable was unplugged or its node vanished.
_GONE_ERRNOS = frozenset({errno.ENODEV, errno.ENOENT, errno.ESHUTDOWN})
# Errors that mean another program holds the port.
_IN_USE_ERRNOS = frozenset({errno.EBUSY, errno.EAGAIN, errno.EWOULDBLOCK})
# What a port's I/O raises when it fails. pyserial reconfigures the port whenever a
# timeout is set, and can let termios.error, which isn't an OSError, through.
_PORT_ERRORS = (OSError, termios.error)


@dataclass(frozen=True)
class LineFraming:
    """How a meter family frames its lines: the family's part of the line settings."""

    line_ending: bytes = b"\r\n"
    prompts: tuple[str, ...] = _PROMPTS  # empty for a family without prompts
    clear_byte: bytes | None = b"\x03"  # Ctrl-C
    # Host policy, from the manual's limit; the DMM4020 accepted 120 on the bench.
    max_line_bytes: int = 50
    # The flow control the family supports; the unit's setting must be one of them.
    flow_controls: frozenset[str] = frozenset({"none"})

    def __post_init__(self) -> None:
        unknown = [prompt for prompt in self.prompts if prompt not in _PROMPTS]
        if unknown or (self.prompts and READY not in self.prompts):
            raise ValueError(
                f"prompts must be empty, or among {_PROMPTS} with {READY!r}:"
                f" {self.prompts!r}"
            )


@dataclass(frozen=True)
class LineSettings:
    """A serial unit's line settings, from the bench file, with its family's framing.

    The meter's own settings are set only at its panel, so these must match them; a
    mismatch shows as no answer to the open's Ctrl-C.
    """

    baud: int
    data_bits: Literal[7, 8]
    parity: Literal["none", "even", "odd"]
    stop_bits: Literal[1, 2]
    flow_control: Literal["none", "xonxoff", "rtscts", "dsrdtr"]
    framing: LineFraming


class SerialPort(Protocol):
    """An open serial port, as pyserial's ``Serial`` offers it."""

    timeout: float | None  # how long read() waits; 0 returns at once
    write_timeout: float | None  # how long write() waits; past it, an OSError

    @property
    def in_waiting(self) -> int:
        """The bytes received and not yet read."""
        ...

    def write(self, data: bytes) -> int:
        """Send ``data``; returns the number of bytes written."""
        ...

    def read(self, size: int) -> bytes:
        """Up to ``size`` bytes: all of them, or what arrived before ``timeout``."""
        ...

    def reset_input_buffer(self) -> None: ...

    def close(self) -> None: ...


def open_serial_port(node: DeviceNode, settings: LineSettings) -> SerialPort:
    """Open the cable's tty at the unit's line settings, under an exclusive lock.

    ``exclusive=True`` takes an advisory ``flock``, so a second program that also
    takes it is refused. pyserial is imported here and nowhere else.
    """
    import serial  # pyserial

    flow = settings.flow_control
    try:
        return serial.Serial(
            port=str(node.path),
            baudrate=settings.baud,
            bytesize=settings.data_bits,
            parity=_PARITY[settings.parity],
            stopbits=settings.stop_bits,
            xonxoff=flow == "xonxoff",
            rtscts=flow == "rtscts",
            dsrdtr=flow == "dsrdtr",
            timeout=0,
            write_timeout=0,
            exclusive=True,
        )
    except OSError as error:  # pyserial's SerialException is an OSError
        raise _open_failure(node.path, error) from error


def _open_failure(path: Path, error: OSError) -> TransportError:
    if error.errno in _GONE_ERRNOS:
        return DeviceGone(f"{path}: {_describe(error)}")
    # pyserial reports a lock it couldn't take with this text, and flock's errno.
    if error.errno in _IN_USE_ERRNOS or "exclusively lock" in str(error):
        return TransportError("the serial port is in use by another program")
    if error.errno == errno.EACCES:
        return TransportError(_no_access(path))
    return TransportError(f"couldn't open {path}: {_describe(error)}")


def _no_access(path: Path) -> str:
    """Why the service can't open the node, and the fix: the node's own group, which
    the service's process must have (the Setup Assistant checks the same)."""
    group = _group_of(path)
    which = (
        f"group {group}"
        if group is not None
        else "group (uucp on Arch; dialout on Debian, Ubuntu and Fedora)"
    )
    return (
        f"no access to {path}: the service's user lacks the port's {which},"
        " or its systemd manager started before the user joined it"
        " (reboot; or, with lingering off, log out fully)"
    )


def _group_of(path: Path) -> str | None:
    try:
        return grp.getgrgid(os.stat(path).st_gid).gr_name
    except OSError, KeyError:
        return None


def _describe(error: OSError) -> str:
    name = errno.errorcode.get(error.errno) if error.errno else None
    text = error.strerror or str(error) or type(error).__name__
    return f"{name}: {text}" if name else text


def _as_oserror(error: Exception) -> OSError:
    """The error as an OSError; termios.error carries the same (errno, text)."""
    return error if isinstance(error, OSError) else OSError(*error.args)


def _text(line: bytes | bytearray) -> str:
    return bytes(line).decode("ascii", errors="backslashreplace")


class SerialTransport(Transport):
    """A Transport over a SerialPort that ``open_port`` opens afresh on each open().

    Each line sent gets a prompt back, which ``receive`` reads with a PROMPT
    contract. After any AmbiguousIO the transport is poisoned: send and receive
    refuse without I/O until clear() gets its ``=>``, or it is reopened.
    """

    def __init__(
        self,
        open_port: Callable[[], SerialPort],
        settings: LineSettings,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        node: str | None = None,
        usb_path: str | None = None,
        stream_line: Callable[[str], bool] | None = None,
    ) -> None:
        self.settings = settings
        self.node = node
        self.usb_path = usb_path
        self.poisoned = False
        self.opened_with: bytes | None = None  # the clear byte, once it got its =>
        self.just_cleared = False  # a clear got its =>, and nothing was sent since
        self._open_port = open_port
        self._clock = clock
        self._sleep = sleep
        self._stream_line = stream_line  # the family's PRINT-line test: not built yet
        self._port: SerialPort | None = None
        self._command = ""  # the last line sent, named in errors
        self._why = ""  # why it is poisoned
        self._buffer = bytearray()  # bytes read and not yet taken as lines
        self._partial_drained = False  # the buffer begins with a line send drained
        self._drained: list[str] = []  # lines send emptied from the port, kept

    def open(self) -> None:
        """Open the port, then clear the link: the clear byte is the first byte sent.

        If the family has prompts and the clear gets no ``=>``, the port is closed
        and the line settings are the likely cause.
        """
        if self._port is not None:
            raise TransportError("already open")
        port = self._open_port()
        self._port = port
        self.poisoned = False
        self._why = ""
        self._buffer.clear()
        self._partial_drained = False
        self.opened_with = None
        self.just_cleared = False
        framing = self.settings.framing
        if framing.clear_byte is None:
            return
        try:
            deadline = self._clock() + OPEN_CLEAR_S
            self._command = _clear_name(framing.clear_byte)
            self._discard_until_quiet(port, deadline)
            self._write_clear_byte(port, framing.clear_byte, deadline)
            if not framing.prompts:
                return  # nothing comes back to confirm it
            if not self._await_ready(port, deadline):
                raise TransportError(NO_ANSWER)
        except BaseException:
            self.close()
            raise
        self.opened_with = framing.clear_byte
        self.just_cleared = True

    def close(self) -> None:
        port, self._port = self._port, None
        self.just_cleared = False
        if port is not None:
            port.close()

    def send(self, command: str, deadline: float) -> None:
        """Write one line: ``command`` and the family's line ending.

        What is waiting in the port is read first and kept, never taken as a reply.
        """
        self.just_cleared = False
        port = self._usable()
        line = self._encode(command)
        if self._clock() >= deadline:
            raise DeadlineExceeded("deadline passed; nothing was sent")
        self._command = command
        # From the first I/O on, whatever breaks it off leaves the transport poisoned.
        self._poison(f"sending {command!r} broke off")
        try:
            self._keep_waiting(port, deadline)
            self._write(port, line, deadline)
        except DeadlineExceeded:
            self._unpoison()  # nothing was written; what was read is kept
            raise
        self._unpoison()

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        """Read the reply to the line sent, through its prompt.

        ``=>`` returns the reply lines joined by LF (``b""`` for a set); ``?>`` and
        ``!>`` raise InstrumentRefused. No prompt by the earlier of ``deadline`` and
        the call's start plus ``contract.deadline_s`` is ambiguous. A reply over
        ``contract.max_bytes`` is read through to its prompt, then refused.
        """
        if contract.kind is not ReplyKind.PROMPT:
            raise ValueError(f"a serial line's reply is a prompt, not {contract.kind}")
        prompts = {prompt.encode("ascii") for prompt in self.settings.framing.prompts}
        if not prompts:
            raise ValueError("this family's lines get no prompt to read")
        port = self._usable()
        end = min(deadline, self._clock() + contract.deadline_s)
        # A reply is owed from here on, so failing to read all of it is ambiguous.
        if self._clock() >= end:
            raise self._ambiguous("read", "deadline passed before the reply was read")
        # Until its prompt is read, whatever breaks it off leaves it poisoned.
        self._poison(f"reading the reply to {self._command!r} broke off")
        lines: list[bytes] = []
        size = -1  # the length of the reply lines joined by LF
        while True:
            line = self._next_line(port, end)
            if line is None:
                raise self._ambiguous("read", "no prompt by the deadline")
            if self._partial_drained:  # it began before the send: not this reply
                self._partial_drained = False
                self._drained.append(_text(line))
                continue
            if line in prompts:
                break
            size += len(line) + 1
            if size <= contract.max_bytes:
                lines.append(line)
        self._unpoison()  # read through to its prompt: the link is in step
        if line in _REFUSALS:
            refused = tuple(_text(each) for each in lines)
            raise InstrumentRefused(self._command, _REFUSALS[line], refused)
        if size > contract.max_bytes:
            raise ContractViolation(
                f"reply of {size} bytes is over its {contract.max_bytes}-byte cap"
            )
        reply = b"\n".join(lines)
        if not reply.isascii():
            raise ContractViolation(f"reply isn't ASCII: {reply[:32]!r}")
        return reply

    def read_stb(self, deadline: float) -> int:
        raise TransportError("RS-232 has no status byte")

    def clear(self, deadline: float) -> None:
        """Drain, send the clear byte (Ctrl-C) and wait for its ``=>``; unpoisons on
        success. A failure leaves the transport poisoned.

        What arrives before the clear byte is dropped, so it can't pass for the
        answer. A stale ``=>`` that arrives after the drain still can; the identity
        check after every clear catches a link out of step.
        """
        port = self._require_open()
        framing = self.settings.framing
        if framing.clear_byte is None:
            raise TransportError("this family has no clear byte")
        if not framing.prompts:
            raise TransportError("this family sends no prompt to confirm a clear")
        if self._clock() >= deadline:
            raise DeadlineExceeded("deadline passed before the clear; nothing was sent")
        # Once it starts, only its => shows the link back in step.
        self._poison("a clear did not finish")
        self._command = _clear_name(framing.clear_byte)
        self._discard_until_quiet(port, deadline)
        self._write_clear_byte(port, framing.clear_byte, deadline)
        if not self._await_ready(port, deadline):
            raise self._ambiguous("read", f"no {READY} by the deadline")
        self._unpoison()
        self.just_cleared = True

    def _require_open(self) -> SerialPort:
        if self._port is None:
            raise TransportError("not open")
        return self._port

    def _usable(self) -> SerialPort:
        port = self._require_open()
        if self.poisoned:
            raise TransportError(f"needs recovery: {self._why}")
        return port

    def _encode(self, command: str) -> bytes:
        """The line for ``command``, or ValueError for one the meter mustn't get."""
        framing = self.settings.framing
        try:
            data = command.encode("ascii")
        except UnicodeEncodeError:
            raise ValueError(f"not ASCII: {command!r}") from None
        if any(byte < 0x20 or byte == 0x7F for byte in data):
            raise ValueError(f"a control character in {command!r}")
        if b";" in data:
            raise ValueError(f"';' would join commands on one line: {command!r}")
        if len(data) > framing.max_line_bytes:
            raise ValueError(
                f"{len(data)} bytes is over the {framing.max_line_bytes}-byte line"
                f" limit: {command!r}"
            )
        return data + framing.line_ending

    def _keep_waiting(self, port: SerialPort, deadline: float) -> None:
        """Read what is waiting and keep its lines. A partial line stays in the
        buffer, marked, so it is set aside too once the rest of it comes."""
        try:
            while True:
                try:
                    waiting = port.in_waiting
                except _PORT_ERRORS as error:
                    raise self._failed(
                        "read", _as_oserror(error), _BEFORE_SEND
                    ) from error
                if not waiting:
                    return
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise DeadlineExceeded(
                        "deadline passed while draining; nothing was sent"
                    )
                self._buffer += self._read_chunk(port, remaining, _BEFORE_SEND)
        finally:
            while (newline := self._buffer.find(b"\n")) >= 0:
                self._drained.append(_text(self._buffer[:newline].removesuffix(b"\r")))
                del self._buffer[: newline + 1]
            self._partial_drained = bool(self._buffer)

    def _discard_until_quiet(self, port: SerialPort, deadline: float) -> None:
        """Read and drop what arrives until the port has been quiet for 50 ms, for
        at most 0.3 s, so stale output can't pass for the clear's answer."""
        self._buffer.clear()
        self._partial_drained = False
        start = self._clock()
        limit = min(start + DRAIN_MAX_S, deadline)
        last = start
        while True:
            now = self._clock()
            stop = min(last + DRAIN_QUIET_S, limit)
            if now >= stop:
                return
            if self._read_chunk(port, stop - now):
                last = self._clock()

    def _write_clear_byte(
        self, port: SerialPort, clear_byte: bytes, deadline: float
    ) -> None:
        try:
            self._write(port, clear_byte, deadline)
        except DeadlineExceeded:
            detail = "deadline passed before the clear byte was sent"
            raise self._ambiguous("read", detail) from None

    def _await_ready(self, port: SerialPort, deadline: float) -> bool:
        """Read lines until one is exactly ``=>``, dropping those before it."""
        while (line := self._next_line(port, deadline)) is not None:
            if line == _READY:
                return True
        return False

    def _write(self, port: SerialPort, data: bytes, deadline: float) -> None:
        """Write ``data`` within ``deadline``. DeadlineExceeded means nothing was
        written: no time was left, before or after setting the write timeout."""
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise DeadlineExceeded("deadline passed; nothing was written")
        try:
            port.write_timeout = remaining
        except _PORT_ERRORS as error:
            raise self._failed("write", _as_oserror(error)) from error
        # Setting it reconfigures the port, which takes time of its own.
        if self._clock() >= deadline:
            raise DeadlineExceeded("deadline passed; nothing was written")
        try:
            written = port.write(data)
        except _PORT_ERRORS as error:  # pyserial's write timeout is an OSError too
            raise self._failed("write", _as_oserror(error)) from error
        if written != len(data):
            detail = f"short write: {written} of {len(data)} bytes"
            raise self._ambiguous("write", detail)

    def _next_line(self, port: SerialPort, end: float) -> bytes | None:
        """The next line, without its CR LF; None if ``end`` passes first."""
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self._buffer[:newline]).removesuffix(b"\r")
                del self._buffer[: newline + 1]
                return line
            remaining = end - self._clock()
            if remaining <= 0:
                return None
            chunk = self._read_chunk(port, remaining)
            # Setting the read's timeout takes time too, so the read can return
            # after ``end``; what it brings is too late to count.
            if self._clock() > end:
                return None
            self._buffer += chunk

    def _read_chunk(self, port: SerialPort, timeout: float, when: str = "") -> bytes:
        """What is waiting, at once; with nothing waiting, one byte if it comes
        within ``timeout``, else nothing."""
        try:
            waiting = port.in_waiting
            if waiting:
                return port.read(min(waiting, READ_CHUNK))
            port.timeout = timeout
            return port.read(1)
        except _PORT_ERRORS as error:
            raise self._failed("read", _as_oserror(error), when) from error

    def _failed(
        self, phase: Literal["write", "read"], error: OSError, when: str = ""
    ) -> TransportError:
        """DeviceGone if the port has vanished, else AmbiguousIO; poisoned either way.

        pyserial reports an unplugged cable without an errno, so a node that no
        longer exists counts as vanished too. ``when`` starts the detail.
        """
        detail = when + _describe(error)
        gone = error.errno in _GONE_ERRNOS or (
            self.node is not None and not os.path.exists(self.node)
        )
        if not gone:
            return self._ambiguous(phase, detail)
        self._poison(f"{self.node or 'the serial port'} is gone: {detail}")
        return DeviceGone(self._why)

    def _ambiguous(self, phase: Literal["write", "read"], detail: str) -> AmbiguousIO:
        error = AmbiguousIO(phase, self._command, detail)
        self._poison(str(error))
        return error

    def _poison(self, why: str) -> None:
        self.poisoned = True
        self._why = why
        self.just_cleared = False

    def _unpoison(self) -> None:
        self.poisoned = False
        self._why = ""


def _clear_name(clear_byte: bytes) -> str:
    return f"<clear byte 0x{clear_byte.hex()}>"
