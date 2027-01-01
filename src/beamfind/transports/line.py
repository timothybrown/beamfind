"""The plain serial link: what's asked for goes out in one piece, and a reply ends as its
contract says. The family gives the rest as its ``LineFraming``.

A serial line has no end of message of its own. So a reply is one of these:

- ``ReplyKind.LINE``: up to a line feed, and a CR in front of that belongs to the line's
  end too. What follows it is no part of it.
- ``ReplyKind.COUNT``: exactly ``max_bytes`` bytes, and then silence.
- ``ReplyKind.QUIET``: whatever comes until there is silence, at most ``max_bytes``.

Silence is ``quiet_s`` without a byte. A reply that's too short, too long or late is no
answer, and is never cut down to one that would fit.

**Between messages** the link waits as long as the family says: ``after_reply_s`` behind the
last byte of a reply, and ``after_set_s`` behind anything sent that gets none, also one whose
reply was lost. ``hurry`` shortens that wait for a stop. What came in unasked is taken out
before the next message goes, and set aside (``take_unsolicited``).

**A lost reply poisons the link.** ``clear`` sends nothing: it waits for silence. Nothing is
ever sent twice here, and opening sends nothing.

The Fluke 45 family answers each line with a prompt and has a link of its own
(``SerialTransport``), and so has the OWON load (``OwonOELTransport``). The BK 8500 loads
talk in frames, on this link with a few changes (``BK8500Transport``).
"""

from collections import deque
from collections.abc import Callable
from typing import Literal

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
from beamfind.transports.serial import (
    _BEFORE_SEND,
    _PORT_ERRORS,
    READ_CHUNK,
    UNSOLICITED_KEPT,
    LineSettings,
    SerialPort,
    _as_oserror,
    _encode_line,
    _port_failure,
)

_KINDS = (ReplyKind.LINE, ReplyKind.COUNT, ReplyKind.QUIET)
_HANG_UP = "device reports readiness to read but returned no data"  # pyserial's words


class LineTransport(Transport):
    """A Transport over a SerialPort that ``open_port`` opens afresh on each open()."""

    clear_text = "a wait for silence on the serial port"
    clear_budget_s = 1.0

    def __init__(
        self,
        open_port: Callable[[], SerialPort],
        settings: LineSettings,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        node: str | None = None,
        usb_path: str | None = None,
    ) -> None:
        self.settings = settings
        self.node = node
        self.usb_path = usb_path
        self.poisoned = False
        self.unsolicited_dropped = 0
        self._framing = settings.framing
        self._open_port = open_port
        self._port: SerialPort | None = None
        self._clock = clock
        self._sleep = sleep
        self.last_look: Callable[[], None] | None = None  # see ``Transport``
        self._last_byte = self._next_send = 0.0
        self._command = ""  # the last message, named in errors
        self._why = ""  # why it is poisoned
        # What the next message is, if it can't wait.
        self._hurried: Literal["stop", "question"] | None = None
        self._aside: deque[bytes] = deque(maxlen=UNSOLICITED_KEPT)

    def open(self) -> None:
        if self._port is not None:
            raise TransportError("already open")
        self._port, self._heard = self._open_port(), False
        # Something sent on the connection before may just have arrived.
        self._last_byte = self._clock()
        self._next_send = self._last_byte + self._framing.after_set_s
        self._aside.clear()
        self.unsolicited_dropped = 0
        self.poisoned = False

    def close(self) -> None:
        port, self._port = self._port, None
        if port is not None:
            port.close()

    def read_stb(self, deadline: float) -> int:
        raise TransportError("a serial line has no status byte")

    def hurry(self, *, asks: bool = False) -> None:
        """The next message is a stop, which gets no reply. It waits only ``after_reply_s``
        behind the last byte either way, and not for silence after a stray one, which
        could spoil nothing. What's sent after it waits as long as ever, also if the stop
        didn't go out. With ``asks`` it's the question before a stop, and a stray byte could
        spoil its reply."""
        self._hurried = "question" if asks else "stop"

    def send(self, command: str, deadline: float) -> None:
        hurried, self._hurried = self._hurried, None
        look, self.last_look = self.last_look, None
        port = self._usable()
        message = self._message(command)
        due = self._next_send
        if hurried:
            due = min(due, self._last_byte + self._framing.after_reply_s)
        if due >= deadline:
            raise DeadlineExceeded("no time for the gap before the next command")
        if (gap := due - self._clock()) > 0:
            self._sleep(gap)
            if look is not None:  # so that a stop needn't wait for silence too
                look()
        self._command = command
        self.poison(f"sending {command!r} broke off")
        when = _BEFORE_SEND
        if not self._take_strays(port, deadline, when, wait=hurried != "stop"):
            self.poisoned = False  # nothing was sent, and the next send goes on waiting
            raise DeadlineExceeded("deadline passed before sending the command")
        try:
            port.write_timeout = max(0.0, deadline - self._clock())
            if look is not None:
                self.poisoned = False  # if it raises, nothing was sent
                look()
                self.poisoned = True
            when = ""
            try:
                written = port.write(message)
            finally:  # even a failed write may have reached the instrument
                self._last_byte = self._clock()
                self._next_send = self._last_byte + self._framing.after_set_s
        except _PORT_ERRORS as error:
            raise self._failed("write", error, when) from error
        if written != len(message):
            detail = f"short write: {written} of {len(message)} bytes"
            raise AmbiguousIO("write", command, detail)
        self.poisoned = False

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        port = self._usable()
        if contract.kind not in _KINDS:
            raise ValueError(f"no reply to read here for a {contract.kind} contract")
        end = min(deadline, self._clock() + contract.deadline_s)
        self.poison(f"reading the reply to {self._command!r} broke off")
        got = bytearray()
        if contract.kind is ReplyKind.LINE:
            while b"\n" not in got:
                got += self._until(port, end, len(got))
            reply, _, rest = bytes(got).partition(b"\n")
            reply = reply.removesuffix(b"\r")
            if rest:
                self._keep(rest)
        else:
            enough = contract.max_bytes if contract.kind is ReplyKind.COUNT else 1
            while len(got) < enough:
                got += self._until(port, end, len(got))
            # The silence ends it, so it may last past the end of the time to read it.
            while more := self._read(port, self._clock() + self._framing.quiet_s):
                got += more
                if self._clock() > end:
                    raise self._lost(f"it went on after {len(got)} bytes")
            reply = bytes(got)
        self._next_send = self._last_byte + self._framing.after_reply_s
        self.poisoned = False
        if len(reply) > contract.max_bytes:  # read to its end, so the link is in step
            raise ContractViolation(
                f"{len(reply)} bytes came as the reply to {self._command!r}, not"
                f" {contract.max_bytes}: {reply[:32]!r}"
            )
        return reply

    def clear(self, deadline: float) -> None:
        if self._port is None:
            raise TransportError("not open")
        if self._clock() >= deadline:
            raise DeadlineExceeded("deadline passed before the clear")
        self.poison("the serial port did not go quiet")
        self._command = self.clear_text
        end = min(deadline, self._clock() + self.clear_budget_s)
        if not self._take_strays(self._port, end, quiet=True):
            raise AmbiguousIO("read", self.clear_text, self._why)
        self.poisoned = False

    def take_unsolicited(self) -> list[tuple[Literal["unexpected"], str]]:
        """What came in unasked since last time, as hex, oldest first."""
        taken = [data.hex(" ") for data in self._aside]
        self._aside.clear()
        return [("unexpected", text) for text in taken]

    def _message(self, command: str) -> bytes:
        """What goes out for ``command``. ValueError for what the instrument mustn't get."""
        return _encode_line(command, self._framing)

    def _until(self, port: SerialPort, end: float, got: int) -> bytes:
        """The next bytes of a reply, or AmbiguousIO at ``end``."""
        data = self._read(port, end)
        if not data or self._clock() > end:
            lost = self._lost(f"only {got + len(data)} bytes by the deadline")
            lost.nobody = not self._heard
            lost.silent = not (got or data)
            raise lost
        return data

    def _take_strays(
        self,
        port: SerialPort,
        deadline: float,
        when: str = "",
        *,
        quiet: bool = False,
        wait: bool = True,
    ) -> bool:
        """Set aside what waits in the port. If there was anything, or with ``quiet``, wait
        for silence too, but without ``wait`` for nothing. False if the deadline comes
        first."""
        strays = bytearray()
        while self._clock() < deadline:
            until = self._clock() + (self._framing.quiet_s if quiet else 0)
            data = self._read(port, min(until, deadline), when)
            if not data and until <= deadline:
                self._keep(strays)
                return True
            strays += data
            quiet = wait
        self._keep(strays)
        return False

    def _read(self, port: SerialPort, end: float, when: str = "") -> bytes:
        """Take the bytes that are there, or wait for one. Ready but empty is a hang-up."""
        try:
            waiting = port.in_waiting
            port.timeout = 0 if waiting else max(0.0, end - self._clock())
            data = port.read(min(waiting, READ_CHUNK) if waiting else 1)
        except _PORT_ERRORS as error:
            if _HANG_UP in str(error):
                raise DeviceGone("the serial port hung up") from error
            raise self._failed("read", error, when) from error
        if data:
            self._heard = True
            self._last_byte = self._clock()
        elif waiting or self._clock() < end:
            raise DeviceGone("the serial port hung up")
        return data

    def _keep(self, data: bytes | bytearray) -> None:
        if not data:
            return
        self.unsolicited_dropped += len(self._aside) == UNSOLICITED_KEPT
        self._aside.append(bytes(data))

    def _usable(self) -> SerialPort:
        if self._port is None:
            raise TransportError("not open")
        if self.poisoned:
            raise TransportError(f"needs recovery: {self._why}")
        return self._port

    def poison(self, reason: str) -> None:
        self.poisoned = True
        self._why = reason

    def _lost(self, detail: str) -> AmbiguousIO:
        return AmbiguousIO("read", self._command, detail)

    def _failed(
        self, phase: Literal["write", "read"], error: Exception, when: str
    ) -> DeviceGone | AmbiguousIO:
        failure = _as_oserror(error)
        return _port_failure(self.node, phase, self._command, failure, when)
