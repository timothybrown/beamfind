"""The OWON OEL serial link (OEL1520 over USB, bench 2026-12-21, and with its input off
over a USB-RS232 cable to its rear port, 2026-12-30).

Queries answer with one LF-terminated line, empty in local except for *IDN?.
A set is silent unless refused. A trip can send a fault message without LF,
even starting in the same read as the end of a reply. Only a drain can take
bytes past that LF.

Bytes found waiting up to the last check before a send never enter a reply,
and a lost reply poisons the link until a clear waits for quiet or the port
reopens. A late line arriving between that check and the load's own reply
can't be told apart from the reply.

A load that powers up sends nine startup lines over about a second, unasked. Its
port stays up on the computer's power meanwhile, so those lines are the only sign of
the restart. They are never a reply, and after a send they end the connection.
"""

import re
import time
from collections import deque
from collections.abc import Callable
from typing import Literal, Self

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
    checked_open,
)
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.serial import (
    _BEFORE_SEND,
    _PORT_ERRORS,
    READ_CHUNK,
    UNSOLICITED_KEPT,
    LineFraming,
    LineSettings,
    SerialPort,
    _as_oserror,
    _encode_line,
    _port_failure,
    _text,
    open_serial_port,
)

LINE_FRAMING = LineFraming(
    line_ending=b"\n", prompts=(), clear_byte=None, lower_dtr_rts=True
)
# untested: owon-write-gap
WRITE_GAP_S = 0.250
# Between a setting and the next one or its query, in remote with the input off (OEL1520,
# V1.5.0, 2026-12-30): at 50 ms and at 20 ms none of 320 was lost, at 10 ms 5 of 200. All
# else keeps the longer gap to a setting. So does the input when it's on, since a reading
# right behind a change would still show the current from before it.
SETTING_GAP_S = 0.050
_SETTING = re.compile(r"(FUNC|RES|(VOLT|CURR|POW)(:PROT)?)[ ?]")
REPLY_GAP_S = 0.020
# Wait longer than the gap between parts of a split fault message.
# On the bench that gap was about 21 ms or less.
FAULT_QUIET_S = 0.050
_IDENTIFY = "*IDN?"
_FAULT = b"CH1 Output_Fault_Code"
# A startup line names its source and line number, such as "main.c(1016): " or
# "Task_machine(29): ", or is a bare "enter rtos ". One can follow part of a reply
# that the restart cut short, so look for it anywhere in a line.
_STARTUP = re.compile(rb"[A-Za-z_][\w.]*\(\d+\): |^enter rtos *$")
# The last three startup lines came about 0.85 s after the others on the bench.
RESTART_QUIET_S = 1.5
RESTART_WAIT_S = 4.0
_HANG_UP = "device reports readiness to read but returned no data"

type SetAside = Literal["line", "refusal", "tail", "spoiled", "startup", "early"]


class LoadRestarted(DeviceGone):
    """The load sent its startup lines, so it restarted and is in local again.

    The port never went away, but everything known about the load did. As a lost
    device it gets a new connection, with a fresh identity check before any write.
    """


class SpoiledReply(ContractViolation):
    """A fault message ran into the reply. Only the caller can repeat the query."""


class OELRefused(InstrumentRefused):
    """The worker handles a complete ERR line like a refusal at a meter prompt."""

    def __init__(self, command: str):
        self.command = command
        self.prompt = "ERR"
        self.kind = "command error"
        self.lines = ()
        TransportError.__init__(self, f"the load refused {command!r} with ERR")


class OwonOELTransport(Transport):
    """An LF link. Open sends nothing and an explicit clear only waits for quiet."""

    clear_text = "a wait for quiet on the load's serial port"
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
        if settings != LineSettings(115200, 8, "none", 1, "none", LINE_FRAMING):
            raise TransportError(
                "the load needs 115200 8N1 without flow control and LF lines"
            )
        self.node = node
        self.usb_path = usb_path
        self._open_port = open_port
        self._port: SerialPort | None = None
        self._clock = clock
        self._sleep = sleep
        self.last_look: Callable[[], None] | None = None  # see ``Transport``
        self._next_send = 0.0
        self._others_from = 0.0  # when anything but a setting or its query may go
        self._command = ""
        self.poisoned = False
        self._why = ""
        self._pending = bytearray()  # received, and no part of a returned reply
        self._quiet_due = False
        self._written = False  # whether a write began on this connection
        self._introduced = False  # whether *IDN? was answered on this connection
        self._starting = False  # a startup line came, and its wait isn't over
        self._off = False  # INP? read OFF, and only settings and queries went since
        # A startup line came on this connection. The driver clears it once used.
        self.restarted = False
        self._aside: deque[tuple[SetAside, str]] = deque(maxlen=UNSOLICITED_KEPT)
        self.unsolicited_dropped = 0

    @classmethod
    def for_node(
        cls,
        node: DeviceNode,
        settings: LineSettings,
        check: Callable[[], None] | None = None,
    ) -> Self:
        """Use the bench file's line settings on the cable found for this open.
        ``check`` runs each time it opens, before anything is sent."""

        def open_port() -> SerialPort:
            return open_serial_port(node, settings)

        return cls(
            checked_open(open_port, check),
            settings,
            clock=time.monotonic,
            sleep=time.sleep,
            node=str(node.path),
            usb_path=node.usb_path,
        )

    def open(self) -> None:
        if self._port is not None:
            raise TransportError("already open")
        self._port = self._open_port()
        # A write on the previous connection may just have reached the load.
        self._next_send = self._clock() + WRITE_GAP_S
        self._pending.clear()
        self._quiet_due = False
        self._written = self._introduced = False
        self._starting = self._off = False
        self.restarted = False
        self._aside.clear()
        self.unsolicited_dropped = 0
        self.poisoned = False

    def close(self) -> None:
        port, self._port = self._port, None
        if port is not None:
            port.close()

    def poison(self, reason: str) -> None:
        self.poisoned = True
        self._why = reason

    def _usable(self) -> SerialPort:
        if self._port is None:
            raise TransportError("not open")
        if self.poisoned:
            raise TransportError(f"needs recovery: {self._why}")
        return self._port

    def read_stb(self, deadline: float) -> int:
        raise TransportError("the load has no serial status byte")

    def send(self, command: str, deadline: float) -> None:
        look, self.last_look = self.last_look, None
        port = self._usable()
        line = _encode_line(command, LINE_FRAMING)
        asks, setting = command.endswith("?"), _SETTING.match(command) is not None
        due = self._next_send if setting else max(self._next_send, self._others_from)
        if due >= deadline:
            raise DeadlineExceeded("no time for the gap before the next command")
        gap = due - self._clock()
        if gap > 0:
            self._sleep(gap)
            if look is not None:  # so that a stop needn't wait for silence too
                look()
        self._command = command
        self.poison(f"sending {command!r} broke off")
        when = _BEFORE_SEND
        try:
            # The timeout setter can reconfigure the tty. Check for bytes even
            # after it returns, right up to the write.
            while self._drain(port, deadline, when=_BEFORE_SEND):
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                when = "setting the write timeout before sending it: "
                port.write_timeout = remaining
                if self._clock() >= deadline:
                    break
                when = "checking for waiting bytes before sending it: "
                if port.in_waiting:
                    continue
                if self._clock() >= deadline:
                    break
                if look is not None:
                    self.poisoned = False  # if it raises, nothing was sent
                    look()
                    self.poisoned = True
                when = ""
                self._written = True
                self._off &= setting or asks
                short = setting and self._off and not asks
                try:
                    written = port.write(line)
                finally:
                    # Even a failed write may have reached the load. Keep its
                    # gap across a clear unless a reply sets the shorter one.
                    self._next_send = self._clock() + WRITE_GAP_S
                    if short:
                        self._others_from = self._next_send
                        self._next_send += SETTING_GAP_S - WRITE_GAP_S
                if written != len(line):
                    raise AmbiguousIO(
                        "write", command, f"short write: {written} of {len(line)} bytes"
                    )
                self.poisoned = False
                return
        except _PORT_ERRORS as error:
            raise _port_failure(
                self.node, "write", command, _as_oserror(error), when
            ) from error
        self.poisoned = False  # the drain can continue on the next send
        raise DeadlineExceeded("deadline passed before sending the command")

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        port = self._usable()
        if contract.kind is not ReplyKind.LINE:
            raise ValueError("the load answers with one line")
        end = min(deadline, self._clock() + contract.deadline_s)
        self.poison(f"reading the reply to {self._command!r} broke off")
        line = self._read_line(port, end)
        self._next_send = self._clock() + REPLY_GAP_S
        if _STARTUP.search(line):
            self._keep("startup", line)
            self._wait_out_startup(port)
        if line.startswith(_FAULT):
            self._keep("spoiled", line)
            # The LF accounted for the reply. If the deadline cuts the
            # quiet wait short, the next send must finish it.
            self._drain(port, end, quiet=True)
            self.poisoned = False
            raise SpoiledReply(
                f"a load fault message spoiled the reply to {self._command!r}"
            )
        self.poisoned = False
        if self._command == "INP?":
            self._off = line == b"OFF"
        if line == b"ERR":
            raise OELRefused(self._command)
        if len(line) + 1 > contract.max_bytes:
            raise ContractViolation(f"reply is over its {contract.max_bytes}-byte cap")
        if not line.isascii():
            raise ContractViolation(f"reply isn't ASCII: {line[:32]!r}")
        if self._command == _IDENTIFY and not self._introduced:
            self._introduced = True
            self._set_apart_early_lines()
        return line

    def _read_line(self, port: SerialPort, end: float) -> bytes:
        """Read through LF even for an oversized reply, keeping any suffix apart."""
        reply = bytearray()
        while self._clock() < end:
            chunk = self._read(port, end)
            reply += chunk
            if self._clock() > end or not chunk:
                break
            if b"\n" in chunk:
                line, _, rest = bytes(reply).partition(b"\n")
                self._pending += rest
                return line
        self._pending += reply
        lost = AmbiguousIO("read", self._command, "no LF by the deadline")
        lost.silent = not reply
        lost.nobody = lost.silent and not self._introduced
        raise lost

    def clear(self, deadline: float) -> None:
        if self._port is None:
            raise TransportError("not open")
        now = self._clock()
        if now >= deadline:
            raise DeadlineExceeded("deadline passed before the clear")
        self.poison("the serial port did not go quiet")
        self._command = self.clear_text
        end = min(deadline, now + self.clear_budget_s)
        if not self._drain(self._port, end, quiet=True):
            raise AmbiguousIO("read", self.clear_text, self._why)
        self.poisoned = False

    def _read(self, port: SerialPort, end: float, when: str = "") -> bytes:
        """Take available bytes or wait for one. A ready but empty read is EOF."""
        try:
            waiting = port.in_waiting
            timeout = 0 if waiting else max(0, end - self._clock())
            if port.timeout != timeout:
                port.timeout = timeout
            data = port.read(min(waiting, READ_CHUNK) if waiting else 1)
            if not data and (waiting or self._clock() < end):
                raise DeviceGone("the load's serial port hung up")
            return data
        except _PORT_ERRORS as error:
            if _HANG_UP in str(error):
                raise DeviceGone("the load's serial port hung up") from error
            raise _port_failure(
                self.node, "read", self._command, _as_oserror(error), when
            ) from error

    def _drain(
        self, port: SerialPort, deadline: float, *, quiet: bool = False, when: str = ""
    ) -> bool:
        """Keep complete lines and wait out a tail. Never send on a short wait.
        A startup line makes the wait longer (``_wait_out_startup``)."""
        self._quiet_due |= quiet
        while self._clock() < deadline:
            self._set_aside_lines()
            if self._starting:
                self._wait_out_startup(port, when)
                return True
            until = (
                self._clock() + FAULT_QUIET_S if self._quiet_due or self._pending else 0
            )
            chunk = self._read(port, min(until, deadline), when)
            if chunk:
                self._pending += chunk
                continue
            if until > deadline or self._clock() > deadline:
                return False
            if self._pending:
                self._keep("tail", self._pending)
                self._pending.clear()
            if self._starting:
                self._wait_out_startup(port, when)
            self._quiet_due = False
            return True
        return False

    def _wait_out_startup(self, port: SerialPort, when: str = "") -> None:
        """Wait until the port has been quiet long enough for the startup lines to
        be over. That is all a connection needs before its first write. After one,
        raise ``LoadRestarted`` and leave the link poisoned, so nothing more goes
        out on it.

        The wait can pass the caller's deadline by up to ``RESTART_WAIT_S``. The
        next connection couldn't tell that the load is still starting.
        """
        self.poison("the load restarted")
        end = self._clock() + RESTART_WAIT_S
        quiet = False
        while not quiet and (until := self._clock() + RESTART_QUIET_S) <= end:
            chunk = self._read(port, until, when)
            self._pending += chunk
            quiet = not chunk
        for line in self._pending.splitlines():
            self._keep("line", line)
        self._pending.clear()
        self._quiet_due = False
        if self._written or not quiet:
            raise LoadRestarted("the load restarted: it sent its startup lines")
        self._starting = False

    def _set_apart_early_lines(self) -> None:
        """Mark each line set aside before the load first said who it is on this
        connection: it answers nothing that is asked after that. The driver checks the
        reply, and one that it refuses ends the connection. A line received behind the
        reply is still pending, and isn't marked."""
        early = [
            ("early" if kind in ("line", "refusal") else kind, text)
            for kind, text in self._aside
        ]
        self._aside.clear()
        self._aside.extend(early)

    def _set_aside_lines(self) -> None:
        """Set aside each complete line that came after a reply. No I/O."""
        while (lf := self._pending.find(b"\n")) >= 0:
            line = self._pending[:lf]
            del self._pending[: lf + 1]
            self._keep("refusal" if line == b"ERR" else "line", line)

    def _keep(self, kind: SetAside, data: bytes | bytearray) -> None:
        if _STARTUP.search(data):
            kind = "startup"
            self._starting = self.restarted = True
        if len(self._aside) == UNSOLICITED_KEPT:
            self.unsolicited_dropped += 1
        self._aside.append((kind, _text(data)))

    def take_unsolicited(self) -> list[tuple[SetAside, str]]:
        """Take the lines, refusals and unterminated tails set aside since last time,
        with any whole line already received after the last reply. Nothing is read
        from the port. An "early" line came before the load first answered *IDN?.

        A spoiled reply is kept whole. Its digits cannot identify a fault code.
        """
        self._set_aside_lines()
        taken = list(self._aside)
        self._aside.clear()
        return taken
