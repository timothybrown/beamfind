"""What every transport offers: reply contracts, errors and the Transport protocol.

Design 5.2: every command form declares the reply it gets, and a transport reads
exactly that, never reading when no reply is due. After ambiguous I/O a transport
sends and receives nothing more until it is cleared or reopened.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Literal, Protocol


class ReplyKind(StrEnum):
    NONE = auto()  # no reply: nothing is read
    LINE = auto()  # a line of text; one trailing LF is removed
    BLOCK = auto()  # an IEEE 488.2 definite-length block; the payload is returned
    BINARY = auto()  # bare bytes, such as the scope's HARDCopy PNG
    PROMPT = auto()  # the DMM's prompt protocol (serial transport only)
    COUNT = auto()  # exactly max_bytes bytes, then silence (``LineTransport`` only)
    QUIET = auto()  # bytes until there's silence (``LineTransport`` only)


@dataclass(frozen=True)
class ReplyContract:
    """``until_lf``, over a network only: the reply ends at its line feed too, for an
    instrument that gives no end signal (``Vxi11Transport``)."""

    kind: ReplyKind
    max_bytes: int = 65536
    deadline_s: float = 2.0
    until_lf: bool = False


class TransportError(Exception):
    """The instrument couldn't be reached, or the transport refused the call. ``nobody``
    is True where it's certain that nothing was there to answer: nothing connects, an
    adapter said that not one byte was taken, or not one came over a cable since it opened.
    ``silent`` is True where not one byte of a reply came over a cable, or where nobody on a
    network took one in time. ``adapter`` is True where that nobody is the network adapter,
    ``elsewhere`` where one of its kind is there that may be the one, and ``answered`` where
    it's gone for what it was asked and yet answered something, so it isn't switched off."""

    nobody = silent = adapter = elsewhere = answered = False


class NoAccess(TransportError):
    """The service's account may not open the device's node, so nothing was sent."""


class DeviceGone(TransportError):
    """The device was unplugged or its node vanished (ENODEV, ENOENT, ESHUTDOWN)."""


class NotSent(TransportError):
    """The transport refused before any of this command reached the instrument: another
    program has it, say. What was sent before it stands."""


class NothingHeard(NotSent):
    """The instrument had nothing to say in time, and nothing had asked it to: a reading
    that Beamfind only listened for (``Vxi11Transport.listen``)."""


class DeadlineExceeded(NotSent):
    """The deadline had passed before any I/O started, so nothing was sent."""


class AmbiguousIO(TransportError):
    """I/O failed partway, so the instrument's state is unknown.

    The transport is poisoned: it refuses all I/O until it is cleared or reopened.
    """

    def __init__(self, phase: Literal["write", "read"], command: str, detail: str):
        super().__init__(f"ambiguous {phase} of {command!r}: {detail}")
        self.phase = phase
        self.command = command
        self.detail = detail


class ContractViolation(TransportError):
    """A reply read to its end that doesn't fit its contract.

    Nothing was left unread, so the descriptor stays usable.
    """


_REFUSAL_KINDS = {"?>": "command error", "!>": "execution error"}


class InstrumentRefused(TransportError):
    """The instrument answered a line with an error prompt, and didn't carry it out.

    ``?>`` is a command error: the line wasn't understood. ``!>`` is an execution
    error: it was understood, but couldn't be done, such as an argument out of range
    (bench, 2026-12-13). The prompt ended the reply, so the link is still in step and
    the transport is never poisoned by it. ``lines`` are any lines before the prompt.
    """

    def __init__(
        self, command: str, prompt: Literal["?>", "!>"], lines: tuple[str, ...] = ()
    ):
        self.command = command
        self.prompt = prompt
        self.lines = tuple(lines)
        self.kind = _REFUSAL_KINDS[prompt]
        message = f"{command!r} was refused with {prompt}, a {self.kind}"
        if self.lines:
            message += f", after {' / '.join(self.lines)!r}"
        super().__init__(message)


@dataclass(frozen=True)
class ClearAttempt:
    """A clear a transport sent by itself, such as the one its ``open()`` sends
    first: the text the audit log names it by, and the error that ended it, or None
    once it was answered."""

    text: str
    error: BaseException | None = None


class _Port(Protocol):
    def close(self) -> None: ...


def checked_open[P: _Port](
    open_port: Callable[[], P], check: Callable[[], None] | None
) -> Callable[[], P]:
    """``open_port``, with ``check`` run once the port is open and before the transport
    has it, so before any byte is sent. What ``check`` raises closes the port and fails
    the open. With None there is no check, as for a connection."""
    if check is None:
        return open_port

    def open_checked() -> P:
        port = open_port()
        try:
            check()
        except BaseException:
            port.close()
            raise
        return port

    return open_checked


class Transport(Protocol):
    """One open connection to one instrument, used by one worker thread.

    A transport whose every line gets a prompt back, which a set reads as a query
    does, says so in ``prompt_dialect`` (True); the worker reads it with
    ``getattr``, so a transport without it reads nothing after a set.

    One that reaches its instrument over a network says so in ``networked`` (True). It has
    no device node, USB path or kernel log to report, and no clear: after a lost reply the
    worker only ever opens a new connection. One whose instrument sends readings unasked
    has ``listen(contract, deadline)`` for them (``SequenceContext.listen``).

    One that waits inside ``send``, for a pause between messages or for silence, has
    ``last_look``. The worker puts its look for a stop there right before a write, and
    ``send`` takes it out and calls it after its pause, and again after all its waits, as
    the last thing before the first byte. If it raises, nothing was sent and the link is as
    it was.

    A transport whose clear the worker may send through ``SequenceContext.clear``
    also describes it, in two attributes the worker reads with ``getattr`` (they
    aren't members of the protocol, so a transport without them has no such clear):
    ``clear_text``, the clear as the audit log names it (None when it has none), and
    ``clear_budget_s``, the most time it may take. One whose ``open()`` sends a
    clear by itself reports it in ``opening_clear`` (a ClearAttempt, or None when
    none was sent), even when the open fails, so the worker audits it.

    Every ``deadline`` is a ``time.monotonic()`` value: the sequence's deadline. No
    call starts I/O after it; each blocking call gets the time left, but at least the
    kernel's 100 ms minimum, so a call can overrun the deadline by that much. That
    bound holds while the device answers: Linux applies the timeout to each USB
    transfer within a call, and READ_STB and the clear use its fixed 5 s control
    timeout, so a device that stalls partway can hold a call longer.
    """

    usb_path: str | None
    node: str | None  # the device node it opens, such as /dev/usbtmc1, for reports
    poisoned: bool

    def open(self) -> None: ...

    def close(self) -> None: ...

    def send(self, command: str, deadline: float) -> None:
        """Send one message: ``command`` plus LF. Never resends any part of it."""
        ...

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        """Read the reply the contract describes, by the earlier of ``deadline`` and
        the call's start plus ``contract.deadline_s``."""
        ...

    def read_stb(self, deadline: float) -> int:
        """The status byte as it is now."""
        ...

    def clear(self, deadline: float) -> None:
        """Clear the device's I/O (USBTMC INITIATE_CLEAR); unpoisons on success."""
        ...

    def poison(self, reason: str) -> None:
        """Refuse all I/O, giving ``reason``, until cleared or reopened: what the
        driver read leaves the instrument's state unknown (``SequenceContext.poison``).
        Nothing is sent. This one is enough for the worker, which asks ``poisoned``
        before each message. A transport's own keeps the reason for its errors too."""
        self.poisoned = True
