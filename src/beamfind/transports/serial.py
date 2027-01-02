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
- ``PRINT`` makes the meter send a reading line on its own, such as ``+1.0123E-3
  VDC`` (a bare number in format 1), and those lines mix into replies.

So lines that aren't a reply are set aside, never returned, for the family to take
with ``take_unsolicited``: every line ``send`` empties from the port, and, while the
stream filter is on, every line within a reply that the family's ``stream_line``
test matches. A meter with echo on sends back every byte as it arrives, so Ctrl-C
gives its own byte and then ``=>`` on one line, and each line comes back before its
reply (bench, 2026-12-24). The clear sets ``echo`` by that, and ``receive`` drops the
repeat of each line.

Reads follow pyserial's rules: ``read(n)`` returns once n bytes have come, or with
what came before ``timeout``. pyserial itself is imported only by
``open_serial_port``, so importing this module doesn't need it.
"""

import errno
import grp
import os
import termios
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from beamfind.transports.base import (
    AmbiguousIO,
    ClearAttempt,
    ContractViolation,
    DeadlineExceeded,
    DeviceGone,
    InstrumentRefused,
    NoAccess,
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
UNSOLICITED_KEPT = 200  # lines set aside are kept up to this many; older ones go
_BEFORE_SEND = "emptying the port before sending it: "  # nothing was written
_LISTENING = "listening for lines: "

# A line set aside: a reading the stream filter matched, or anything else.
type SetAside = Literal["stream", "unexpected"]

NO_ANSWER = (
    "no answer to Ctrl-C: check the meter's RS-232 settings against the bench file"
    " (baud, data bits, parity, stop bits, flow control). After a reset at its panel"
    " it may be back at the factory's 9600 baud"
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
    # The family's test for a line its meter streams unasked (a PRINT reading), which
    # whoever builds the transport passes on as its ``stream_line``: the family's
    # own open_transport and the App's simulated one alike. None for none.
    stream_line: Callable[[str], bool] | None = None
    # Whether ``open_serial_port`` lowers DTR and RTS. Opening a port raises both, and
    # each change resets some boards, so setup's prompt says which it is.
    lower_dtr_rts: bool = False
    # For ``LineTransport`` alone: the least time from a reply's last byte, and from a
    # message that gets no reply, to the next message, and how long no byte comes before
    # a reply without an end of its own is over.
    after_reply_s: float = 0.0
    after_set_s: float = 0.0
    quiet_s: float = 0.1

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
    baudrate: int  # setting it changes an open port's speed, and not DTR or RTS
    dtr: bool  # the DTR line, on once it's open. An OSError if there's none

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
    """Open the cable's tty at the instrument's line settings under an exclusive lock.

    ``exclusive=True`` takes an advisory ``flock``, so a second program that also
    takes it is refused. If the framing says ``lower_dtr_rts``, open with both control
    lines low and disable hang-up on close. pyserial is imported here and nowhere else.
    """
    import serial  # pyserial

    flow = settings.flow_control
    lower_dtr_rts = settings.framing.lower_dtr_rts
    try:
        port = serial.Serial(
            port=None if lower_dtr_rts else str(node.path),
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
        if lower_dtr_rts:
            # Set the initial states before open so pyserial lowers both lines
            # as soon as it configures the tty. Check the ioctls again because
            # pyserial can ignore a failed line change during open.
            port.port = str(node.path)
            port.dtr = port.rts = False
            try:
                port.open()
                port.dtr = port.rts = False
                fd = port.fileno()
                attrs = termios.tcgetattr(fd)
                attrs[2] &= ~termios.HUPCL
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
            except _PORT_ERRORS as error:
                port.close()
                raise _open_failure(node.path, _as_oserror(error)) from error
        return port
    except OSError as error:  # pyserial's SerialException is an OSError
        raise _open_failure(node.path, error) from error


def _open_failure(path: Path, error: OSError) -> TransportError:
    if error.errno in _GONE_ERRNOS:
        return DeviceGone(f"{path}: {_describe(error)}")
    # pyserial reports a lock it couldn't take with this text, and flock's errno.
    if error.errno in _IN_USE_ERRNOS or "exclusively lock" in str(error):
        return TransportError("the serial port is in use by another program")
    if error.errno == errno.EACCES:
        return NoAccess(_no_access(path))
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
        " (reboot; or, with lingering off, log out fully)."
        " `~/.local/bin/beamfind doctor` on the lab machine says what to paste"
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


def _port_failure(
    node: str | None,
    phase: Literal["write", "read"],
    command: str,
    error: OSError,
    when: str = "",
) -> DeviceGone | AmbiguousIO:
    """pyserial can report an unplug without an errno. A vanished node counts too."""
    detail = when + _describe(error)
    if error.errno in _GONE_ERRNOS or (node is not None and not os.path.exists(node)):
        return DeviceGone(f"{node or 'the serial port'} is gone: {detail}")
    return AmbiguousIO(phase, command, detail)


def _encode_line(command: str, framing: LineFraming) -> bytes:
    """The line for ``command``, or ValueError for one the instrument mustn't get."""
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


class SerialTransport(Transport):
    """A Transport over a SerialPort that ``open_port`` opens afresh on each open().

    Each line sent gets a prompt back, which ``receive`` reads with a PROMPT
    contract. After any AmbiguousIO the transport is poisoned: send, receive and
    listen refuse without I/O until clear() gets its ``=>``, or it is reopened.

    The stream filter is on from each open() until the family stops it, and the
    family starts it again where a stream may have restarted (a recall, a
    re-identification). While it's on, the family sends no reading query, so a
    reading that ``stream_line`` matches is never a reply. ``echo`` is off at each
    open(). A clear sets it once the meter repeats the clear byte, and the family once
    it sees the meter repeat a line.

    ``prompt_dialect`` says whether lines get prompts. Its clear is the clear byte
    (Ctrl-C), named ``clear_text`` in the audit log and given ``clear_budget_s``;
    ``opening_clear`` reports the one open() sends.
    """

    clear_budget_s = OPEN_CLEAR_S  # Ctrl-C answers at once (bench, 2026-12-13)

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
        # The clear byte the last open() sent, and how it ended; None if it sent
        # none.
        self.opening_clear: ClearAttempt | None = None
        self.just_cleared = False  # a clear got its =>, and nothing was sent since
        self.echo = False  # the meter repeats each line first: receive drops it
        # Lines set aside on this connection and then dropped, oldest first, to keep
        # at most UNSOLICITED_KEPT.
        self.unsolicited_dropped = 0
        self._open_port = open_port
        self._clock = clock
        self._sleep = sleep
        self._stream_line = stream_line  # the family's test for a PRINT reading line
        self._filtering = True  # the stream filter is on
        self._port: SerialPort | None = None
        self._command = ""  # the last line sent, named in errors
        self._why = ""  # why it is poisoned
        self._buffer = bytearray()  # bytes read and not yet taken as lines
        self._partial_drained = False  # the buffer begins with a line send drained
        self._unsolicited: deque[tuple[SetAside, str]] = deque()  # set aside, kept

    def open(self) -> None:
        """Open the port, then clear the link: the clear byte is the first byte sent.

        If the family has prompts and the clear gets no ``=>``, the port is closed
        and the line settings are the likely cause. Once the clear byte's write has
        begun, ``opening_clear`` reports it, with the error that ended it if any,
        whether or not open() returns.
        """
        self.open_unsent()
        port = self._require_open()
        framing = self.settings.framing
        if framing.clear_byte is None:
            return
        attempted = False
        name = _clear_name(framing.clear_byte)
        try:
            deadline = self._clock() + OPEN_CLEAR_S
            self._command = name
            self._discard_until_quiet(port, deadline)
            attempted = True
            self._write_clear_byte(port, framing.clear_byte, deadline)
            if not framing.prompts:
                # Nothing comes back to confirm it.
                self.opening_clear = ClearAttempt(
                    name,
                    TransportError("this family sends no prompt to confirm a clear"),
                )
                return
            instead: list[bytes] = []
            if not self._await_ready(port, deadline, instead):
                unanswered = TransportError(NO_ANSWER)
                unanswered.nobody = not (instead or self._buffer)
                raise unanswered
        except BaseException as error:
            if attempted:
                self.opening_clear = ClearAttempt(name, error)
            self.close()
            raise
        self.opening_clear = ClearAttempt(name)
        self.opened_with = framing.clear_byte
        self.just_cleared = True

    def open_unsent(self) -> None:
        """Open the port and send nothing, for ``set_speed`` and ``clear_once``."""
        if self._port is not None:
            raise TransportError("already open")
        self.opening_clear = None
        port = self._open_port()
        self._port = port
        self.poisoned = False
        self._why = ""
        self._buffer.clear()
        self._partial_drained = False
        self.opened_with = None
        self.just_cleared = False
        # A new connection starts clean: echo and any stream are detected anew.
        self.echo = False
        self._filtering = True
        self._unsolicited.clear()
        self.unsolicited_dropped = 0

    def set_speed(self, baud: int) -> bytes:
        """For setup, which looks for a meter's speed on a port it opened once: change
        the open port to ``baud`` and empty it. Returns what was in it. Nothing is sent,
        and the transport is poisoned until ``clear_once`` gets its ``=>``."""
        port = self._require_open()
        self._poison("its speed was changed")
        if baud != self.settings.baud:
            try:
                port.baudrate = baud
            except _PORT_ERRORS as error:
                why = _describe(_as_oserror(error))
                raise TransportError(f"couldn't set {baud} baud: {why}") from error
            self.settings = replace(self.settings, baud=baud)
        return self._discard_until_quiet(port, self._clock() + DRAIN_MAX_S)

    def clear_once(self) -> bytes | None:
        """After ``set_speed``: send the clear byte once. None if its ``=>`` came within
        OPEN_CLEAR_S, else what came instead, and the transport stays poisoned."""
        port = self._require_open()
        clear_byte = self.settings.framing.clear_byte
        assert clear_byte is not None
        deadline = self._clock() + OPEN_CLEAR_S
        self._command = _clear_name(clear_byte)
        self._write_clear_byte(port, clear_byte, deadline)
        instead: list[bytes] = []
        if not self._await_ready(port, deadline, instead):
            return b"\n".join([*instead, bytes(self._buffer)])
        self._unpoison()
        self.opened_with = clear_byte
        self.just_cleared = True
        return None

    @property
    def prompt_dialect(self) -> bool:
        """Whether every line sent gets a prompt back (the family's framing has
        prompts), so a set reads its prompt as a query does."""
        return bool(self.settings.framing.prompts)

    @property
    def clear_text(self) -> str | None:
        """The clear as the audit log names it: ``<clear byte 0x03>`` for Ctrl-C.
        None for a family that can't clear: no clear byte, or no prompt to confirm
        one (``clear`` refuses both), so ``SequenceContext.clear`` sends nothing."""
        framing = self.settings.framing
        if framing.clear_byte is None or not framing.prompts:
            return None
        return _clear_name(framing.clear_byte)

    def poison(self, reason: str) -> None:
        """Refuse all I/O, giving ``reason``, until clear() gets its ``=>`` or the
        port is reopened: what the family read leaves the meter's state unknown.
        Nothing is sent."""
        self._poison(reason)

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
        line = _encode_line(command, self.settings.framing)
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
        ``contract.max_bytes`` is read through to its prompt, then refused with
        ContractViolation, whatever its prompt: a refusal whose lines were cut
        must never pass for one with none.

        Not part of the reply: the end of a line ``send`` found partly arrived and a
        line the stream filter matches, both set aside; and, with ``echo`` on, a
        first line equal to the line sent.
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
        echo = self._command.encode("ascii") if self.echo else None
        lines: list[bytes] = []
        size = -1  # the length of the reply lines joined by LF
        while True:
            line = self._next_line(port, end)
            if line is None:
                raise self._ambiguous("read", "no prompt by the deadline")
            if self._partial_drained:  # it began before the send: not this reply
                self._partial_drained = False
                self._set_aside(_text(line))
                continue
            if line in prompts:
                break
            if line == echo:  # the meter repeating the line sent
                echo = None
                continue
            text = _text(line)
            if self._kind(text) == "stream":
                self._set_aside(text, "stream")
                continue
            echo = None  # only the first line of the reply can be the echo
            size += len(line) + 1
            if size <= contract.max_bytes:
                lines.append(line)
        self._unpoison()  # read through to its prompt: the link is in step
        if size > contract.max_bytes:
            raise ContractViolation(
                f"reply of {size} bytes is over its {contract.max_bytes}-byte cap"
            )
        if line in _REFUSALS:
            refused = tuple(_text(each) for each in lines)
            raise InstrumentRefused(self._command, _REFUSALS[line], refused)
        reply = b"\n".join(lines)
        if not reply.isascii():
            raise ContractViolation(f"reply isn't ASCII: {reply[:32]!r}")
        return reply

    def read_stb(self, deadline: float) -> int:
        raise TransportError("RS-232 has no status byte")

    def stop_stream_filter(self) -> None:
        """Turn the stream filter off, once the family has stopped the stream."""
        self._filtering = False

    def start_stream_filter(self) -> None:
        """Turn the stream filter on again, where a stream may have restarted."""
        self._filtering = True

    def take_unsolicited(self) -> list[tuple[SetAside, str]]:
        """Every line set aside since the last take, oldest first, then forget them.

        A line the stream filter matched when it was set aside is ``"stream"``; any
        other is ``"unexpected"``. While the filter is off, the family sends reading
        queries, so a reading found before a send may be a late reply, and isn't
        called a stream. Past ``UNSOLICITED_KEPT`` lines, the oldest are dropped and
        counted in ``unsolicited_dropped``.
        """
        taken = list(self._unsolicited)
        self._unsolicited.clear()
        return taken

    def listen(self, duration: float) -> list[str]:
        """Read lines for ``duration`` seconds without sending, and return them.

        This is how the family sees whether a stream is running. Every line is
        returned, none set aside, and the stream filter isn't applied. A line still
        arriving at the end waits for the next read. Nothing is sent, so a clear
        before it is still the last thing sent (``just_cleared``).
        """
        if not duration >= 0:  # NaN too
            raise ValueError(f"a listen's duration must be 0 or more: {duration!r}")
        port = self._usable()
        end = self._clock() + duration
        lines: list[str] = []
        while (line := self._next_line(port, end, _LISTENING)) is not None:
            # A line send found partly arrived is returned here, so it's done with.
            self._partial_drained = False
            lines.append(_text(line))
        return lines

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
        instead: list[bytes] = []
        if not self._await_ready(port, deadline, instead):
            lost = self._ambiguous("read", f"no {READY} by the deadline")
            lost.silent = not (instead or self._buffer)
            raise lost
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
                text = _text(self._buffer[:newline].removesuffix(b"\r"))
                del self._buffer[: newline + 1]
                self._set_aside(text)
            self._partial_drained = bool(self._buffer)

    def _discard_until_quiet(self, port: SerialPort, deadline: float) -> bytes:
        """Read what arrives until the port has been quiet for 50 ms, for at most
        0.3 s, so stale output can't pass for the clear's answer. Returns it, for setup
        alone: everyone else drops it."""
        dropped = b""
        self._buffer.clear()
        self._partial_drained = False
        start = self._clock()
        limit = min(start + DRAIN_MAX_S, deadline)
        last = start
        while True:
            now = self._clock()
            stop = min(last + DRAIN_QUIET_S, limit)
            if now >= stop:
                return dropped
            if chunk := self._read_chunk(port, stop - now):
                dropped += chunk
                last = self._clock()

    def _write_clear_byte(
        self, port: SerialPort, clear_byte: bytes, deadline: float
    ) -> None:
        try:
            self._write(port, clear_byte, deadline)
        except DeadlineExceeded:
            detail = "deadline passed before the clear byte was sent"
            raise self._ambiguous("read", detail) from None

    def _await_ready(
        self, port: SerialPort, deadline: float, instead: list[bytes] | None = None
    ) -> bool:
        """Just after the clear byte went: read lines until one is exactly ``=>``, or
        that byte and then ``=>``, as a meter with echo on answers it (bench,
        2026-12-24). That sets ``echo``. The lines before it are dropped, or
        go in ``instead``."""
        clear_byte = self.settings.framing.clear_byte
        assert clear_byte is not None
        while (line := self._next_line(port, deadline)) is not None:
            if line in (_READY, clear_byte + _READY):
                if line != _READY:  # a plain => doesn't show that echo is off
                    self.echo = True
                return True
            if instead is not None:
                instead.append(line)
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

    def _next_line(self, port: SerialPort, end: float, when: str = "") -> bytes | None:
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
            self._buffer += self._read_chunk(port, remaining, when)
            # Setting the read's timeout takes time too, so the read can return
            # after ``end``; what it brings is too late to count, and waits in the
            # buffer for the next read.
            if self._clock() > end:
                return None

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
        failure = _port_failure(self.node, phase, self._command, error, when)
        self._poison(str(failure))
        return failure

    def _ambiguous(self, phase: Literal["write", "read"], detail: str) -> AmbiguousIO:
        error = AmbiguousIO(phase, self._command, detail)
        self._poison(str(error))
        return error

    def _kind(self, text: str) -> SetAside:
        """``"stream"`` if the stream filter is on and matches the line."""
        stream_line = self._stream_line
        if self._filtering and stream_line is not None and stream_line(text):
            return "stream"
        return "unexpected"

    def _set_aside(self, text: str, kind: SetAside | None = None) -> None:
        """Keep a line that isn't a reply, for take_unsolicited, within the bound."""
        if len(self._unsolicited) >= UNSOLICITED_KEPT:
            self._unsolicited.popleft()
            self.unsolicited_dropped += 1
        self._unsolicited.append((kind or self._kind(text), text))

    def _poison(self, why: str) -> None:
        self.poisoned = True
        self._why = why
        self.just_cleared = False

    def _unpoison(self) -> None:
        self.poisoned = False
        self._why = ""


def _clear_name(clear_byte: bytes) -> str:
    return f"<clear byte 0x{clear_byte.hex()}>"
