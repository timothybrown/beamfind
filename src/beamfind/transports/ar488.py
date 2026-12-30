"""The AR488, a GPIB adapter built from an Arduino, on a USB serial port. Its settings are lines
that begin with ``++``, and any other line goes to the instrument.

It was written from the source of firmware 0.53.46, and one Arduino Uno with that firmware and
an HP 3488A behind it has been through the bench sheet (2026-12-30). What that left open is in
``bench-sheets/untested/ar488.md``.

**Its version's text ends every exchange.** The adapter does one thing after the other, and by
itself reports nothing. So each message and each read is followed by ``++ver real``, and the
version comes back once the adapter is done:

- After a message, nothing but the version. It gives a message up after ``SEND_S`` without
  saying so, so one that took that long counts as ambiguous.
- After a read, a whole reply is the reply with its line feed, ``255`` and the version. The
  adapter prints that mark only for a byte that came with the bus's end signal. The version
  alone means that nothing came in time.

Anything else that comes, too early, too late or in between, isn't the answer.

**One read for each reply,** as long as the reply may take. A reply that begins just as a read
runs out can lose its first characters, and still looks whole at the next one.

**The address goes with every message and every read,** since an adapter that has restarted is
back at the one that's saved in it.

**Each opening restarts the board,** if its DTR line can. The remote line drops for that time,
and the bus is reset (IFC). No device clear goes out. Beamfind never has the adapter save a
setting. DTR goes off for a moment first, since only its going on restarts a board, and it stayed
on if the plug came out with the port open. An Uno with a power supply of its own then still had
the instrument's address, and a stray byte from its USB chip in front of our first line. That
line went to the instrument, which noted a syntax error (bench, 2026-12-30).

**After a lost reply the port is opened again,** as a network connection is, so the worker
treats it as one (``networked``). From the first byte of a message on, a port that vanishes
makes it ambiguous, so nothing goes out twice.
"""

import math
import re
from collections.abc import Callable
from contextlib import suppress
from typing import Literal

from beamfind.transports.base import (
    AmbiguousIO,
    ClearAttempt,
    ContractViolation,
    DeadlineExceeded,
    DeviceGone,
    NothingHeard,
    ReplyContract,
    ReplyKind,
    Transport,
    TransportError,
)
from beamfind.transports.serial import (
    _PORT_ERRORS,
    LineFraming,
    LineSettings,
    SerialPort,
    _as_oserror,
    _describe,
)

LINE = LineSettings(
    115200, 8, "none", 1, "none", LineFraming(prompts=(), clear_byte=None)
)
ASK = "++ver real"
# What opening it sends, as the audit log has it.
OPENING = f"{ASK} and the adapter's own settings"
# Older ones lose characters (issues 58 and 71 of the project), or nobody has looked at them.
OLDEST = (0, 53, 20)
_VERSION = re.compile(rb"AR488 [^\r\n]*?ver\. (\d+)\.(\d+)\.(\d+)[^\r\n]*\r\n")
# Its settings, each read back: no reading by itself, the end signal and a line feed with each
# message, 255 behind a reply that ended with the end signal, no answers and polls of its own.
_SETTINGS = (
    *("auto 0", "eoi 1", "eos 2", "eot_char 255", "eot_enable 1"),
    *("idn 0", "srqauto 0", "flags 0"),
)
_MARK = b"255"
RESET_S = 0.1  # DTR off before it goes on
# untested: ar488-restart
START_S = 2.0  # before the first question, for a board that restarts
TRIES = 3  # of the question, a second apart
QUIET_S = 0.2  # without a byte before the settings go
SEND_S = 3.0  # how long the adapter waits for the instrument to take a byte
_SHORTEST_S = 0.3  # less than that isn't worth beginning
_SPARE_S = 0.25  # of a read's time, for the version to come after it
_READ_MAX_S = 32.0  # its own limit
MOST = 127  # characters in a message, or it goes out in two (``parseInput``)


class Ar488Transport(Transport):
    """A Transport over a SerialPort that ``open_port`` opens afresh on each open(), to the one
    instrument on that adapter, at ``address``. ``serial`` is the adapter's own number, if the
    bench file gives one (``++id serial``), and has to fit at each opening."""

    networked = True
    asks_behind = True  # so a relay switch is asked who it is at the start of each call
    alone = True  # on its bus, so asking again disturbs nobody else

    def __init__(
        self,
        open_port: Callable[[], SerialPort],
        address: int,
        *,
        serial: str | None = None,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        node: str | None = None,
        usb_path: str | None = None,
    ) -> None:
        self.address = address
        self.node = node
        self.usb_path = usb_path
        self.poisoned = False
        self.opening_clear: ClearAttempt | None = None
        self._open_port = open_port
        self._port: SerialPort | None = None
        self._serial = serial
        self._clock = clock
        self._sleep = sleep
        self._version = b""
        self._command = ""  # the last message, named in errors
        self._why = ""  # why it's poisoned

    # Opening

    def open(self) -> None:
        if self._port is not None:
            raise TransportError("already open")
        self.poisoned, self.opening_clear = False, None
        self._port = self._open_port()
        with suppress(*_PORT_ERRORS):  # a port with no DTR, or one that's gone by now
            self._port.dtr = False
            self._sleep(RESET_S)
            self._port.dtr = True
        self._sleep(START_S)
        self.opening_clear = ClearAttempt(OPENING)
        try:
            self._start()
        except _PORT_ERRORS as error:
            what = _describe(_as_oserror(error))
            failed = TransportError(f"the AR488 at {self.node} didn't start: {what}")
            self._not_opened(failed)
            raise failed from error
        except TransportError as error:
            self._not_opened(error)
            raise

    def _not_opened(self, error: TransportError) -> None:
        self.opening_clear = ClearAttempt(OPENING, error)
        self.close()

    def _start(self) -> None:
        """Learn that it's an AR488, before it gets anything else, and give it its settings."""
        came = b""
        for _ in range(TRIES):
            self._write(f"{ASK}\n".encode())
            came += self._until(
                lambda got, before=came: _VERSION.search(before + got),
                self._clock() + 1.0,
            )
            if found := _VERSION.search(came):
                break
        else:
            raise TransportError(
                f"no AR488 answered at {self.node}: {came[:32]!r} came to {ASK}. Check that"
                " the board is an AR488 at 115200 baud, and that no other program uses it"
            )
        version = tuple(map(int, found.groups()))
        if version < OLDEST:
            raise TransportError(
                f"the AR488 has firmware {'.'.join(map(str, version))}, and older ones than"
                f" {'.'.join(map(str, OLDEST))} can lose characters. Load a newer one, as"
                " you first loaded it"
            )
        self._version = found[0].strip() + b"\r\n"
        # Its answers to the tries before may come now. After that each question has one.
        while self._until(len, self._clock() + QUIET_S):
            pass
        if self._own("mode") != "1":
            raise TransportError(
                "the AR488 is set up as a device, and Beamfind needs it as a controller:"
                " ++mode 1, then ++savecfg"
            )
        number = self._own("id serial")
        if self._serial is not None and number != self._serial:
            raise TransportError(
                f"the AR488's own serial number is {number!r}, and gateway_serial in the"
                f" bench file is {self._serial!r}. Nothing was asked of the instrument"
            )
        for setting in (*_SETTINGS, f"addr {self.address}"):
            name, value = setting.split()
            if (now := self._own(name, value)) != value:
                raise TransportError(
                    f"the AR488 didn't take ++{setting}: it has {now!r}. If its answers"
                    " repeat the question, unplug it once"
                )

    def _own(self, name: str, value: str = "") -> str:
        """The adapter's answer about a setting of its own, once ``value`` has gone to it."""
        lines = [f"++{name} {value}", f"++{name}"] if value else [f"++{name}"]
        self._write("".join(f"{line}\n" for line in lines).encode())
        came = self._until(lambda got: got.endswith(b"\n"), self._clock() + 1.0)
        if not came.endswith(b"\n"):
            raise TransportError(f"the AR488 gave no answer to ++{name}")
        return came.decode("latin-1").strip()

    def close(self) -> None:
        port, self._port = self._port, None
        if port is not None:
            port.close()

    def let_go(self, deadline: float) -> None:
        """At the end of a call. No other program can have the port, so it stays open."""

    # Messages

    def send(self, command: str, deadline: float) -> None:
        self._ready(deadline)
        try:
            text = command.encode("ascii")
        except UnicodeEncodeError:
            raise ValueError(f"not ASCII: {command!r}") from None
        if any(byte < 0x20 or byte == 0x7F for byte in text):
            raise ValueError(f"a control character in {command!r}")
        if not 0 < len(text) <= MOST:
            raise ValueError(f"{len(text)} characters, and an AR488 takes 1 to {MOST}")
        # On a bus with nobody there it waits three times: to call the instrument, for the
        # message, and to end it. The version has to come in time even then.
        patience = min(SEND_S, (deadline - self._clock() - _SPARE_S) / 3.2)
        if patience < _SHORTEST_S:
            raise DeadlineExceeded("no time for another message; nothing was sent")
        self._command = command
        began = self._clock()
        # A + goes out behind an ESC, so no message can be an order to the adapter.
        line = text.replace(b"+", b"\x1b+")
        came = self._exchange(patience, line, "write", deadline)
        if came:
            raise self._ambiguous("write", f"{came[:32]!r} came in between")
        # Its clock can be a little fast.
        if (took := self._clock() - began) >= 0.95 * patience:
            lost = self._ambiguous(
                "write", f"not taken in {took:.0f} s, or not all of it"
            )
            lost.nobody = took >= 0.9 * 3 * patience
            raise lost

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        self._usable()
        end = min(deadline, self._clock() + contract.deadline_s)
        if end - self._clock() < _SHORTEST_S + _SPARE_S:
            raise self._ambiguous("read", "no time was left to read the reply")
        if why := self._strays():
            raise self._ambiguous("read", why)
        reply = self._read(contract, end)
        if reply is None:
            raise self._ambiguous("read", f"no reply in {contract.deadline_s:g} s")
        return reply

    def listen(self, contract: ReplyContract, deadline: float) -> bytes:
        """What the instrument has to say, with no message to it."""
        end = min(deadline, self._clock() + contract.deadline_s)
        self._ready(end - _SHORTEST_S - _SPARE_S)
        self._command = "a reading"
        reply = self._read(contract, end)
        if reply is None:
            raise NothingHeard("the instrument had nothing to say in time")
        return reply

    def _read(self, contract: ReplyContract, end: float) -> bytes | None:
        """The reply without its line feed, or None if nothing came."""
        if contract.kind is not ReplyKind.LINE or contract.until_lf:
            raise ValueError("an AR488 only gives lines with the bus's end signal")
        patience = min(_READ_MAX_S, end - self._clock() - _SPARE_S)
        came = self._exchange(patience, b"++read eoi", "read", end)
        if not came:
            return None
        if not (whole := re.fullmatch(rb"([^\n]*)\n" + _MARK, came)):
            raise self._ambiguous(
                "read", f"{came[:32]!r} came, which isn't one whole line"
            )
        if len(whole[1]) >= contract.max_bytes:
            raise ContractViolation(
                f"reply of {len(whole[1])} bytes is over its {contract.max_bytes}-byte cap"
            )
        return whole[1]

    def _exchange(
        self,
        patience: float,
        line: bytes,
        phase: Literal["write", "read"],
        end: float,
    ) -> bytes:
        """Send ``line`` with what has to stand before and after it, and wait for the version.
        Returns what came in front of that. AmbiguousIO for whatever goes wrong once a byte
        may be out."""
        own = f"++read_tmo_ms {math.ceil(1000 * patience)}\n++addr {self.address}\n"
        self.poison(f"{self._command!r} broke off")
        try:
            self._write(own.encode() + line + f"\n{ASK}\n".encode())
            came = self._until(lambda got: self._version in got, end)
        except _PORT_ERRORS as error:
            raise self._ambiguous(phase, _describe(_as_oserror(error))) from error
        if not came.endswith(self._version):
            detail = f"the adapter wasn't done in time, after {len(came)} bytes"
            if self._version in came:
                detail = "more came behind the adapter's version"
            raise self._ambiguous(phase, detail)
        self.poisoned = False
        return came.removesuffix(self._version)

    # The port

    def _write(self, data: bytes) -> None:
        port = self._port
        assert port is not None
        port.write_timeout = 2.0
        if (written := port.write(data)) != len(data):
            raise OSError(f"{written} of {len(data)} bytes went out")

    def _until(self, enough: Callable[[bytes], object], end: float) -> bytes:
        """What comes until it's ``enough``, or until ``end``."""
        port, got = self._port, b""
        assert port is not None
        while not enough(got) and (left := end - self._clock()) > 0:
            port.timeout = left
            got += port.read(max(1, port.in_waiting))
        return got

    def _usable(self) -> SerialPort:
        if self._port is None:
            raise TransportError("not open")
        if self.poisoned:
            raise TransportError(f"needs recovery: {self._why}")
        return self._port

    def _ready(self, deadline: float) -> None:
        """Before a message that nothing before depends on. What waits at the port comes too
        late to be an answer, or nobody asked for it."""
        self._usable()
        if self._clock() >= deadline:
            raise DeadlineExceeded("deadline passed; nothing was sent")
        if why := self._strays():
            raise self._gone(why)

    def _strays(self) -> str:
        """What's wrong with the port as nothing should wait there, or nothing."""
        assert self._port is not None
        try:
            waiting = self._port.in_waiting
        except _PORT_ERRORS as error:
            return _describe(_as_oserror(error))
        return f"{waiting} bytes that nobody asked for wait there" if waiting else ""

    def _gone(self, why: str) -> DeviceGone:
        gone = DeviceGone(f"the AR488 at {self.node}: {why}; this message wasn't sent")
        gone.write_not_started = True  # type: ignore[attr-defined]
        return gone

    def read_stb(self, deadline: float) -> int:
        raise TransportError("Beamfind doesn't send a status poll through an AR488")

    def clear(self, deadline: float) -> None:
        raise TransportError(
            "Beamfind doesn't send a clear through an AR488: it would reset the instrument."
            " Open the port again instead"
        )

    def poison(self, reason: str) -> None:
        self.poisoned = True
        self._why = reason

    def _ambiguous(self, phase: Literal["write", "read"], detail: str) -> AmbiguousIO:
        error = AmbiguousIO(phase, self._command, detail)
        self.poison(str(error))
        return error
