"""A pretend HP 3457A behind a pretend network adapter: its inputs, its trigger, its output
buffer and its memory, and the commands that Beamfind sends.

The pages are those printed in its Operating Manual (03457-90003). What it assumes beyond them
is in ``tests/sim/assumptions/hp3457a.txt``.
"""

import re
from collections import deque
from collections.abc import Callable
from math import inf

from beamfind.sim.vxi11 import SimAnswerer, SimGateway

VOLTS = (0.03, 0.3, 3.0, 30.0, 300.0)
OHMS = (30.0, 300.0, 3e3, 3e4, 3e5, 3e6, 3e7, 3e9)
# Each function's ranges (p. 4-62). Those of frequency and period hang on FSOURCE.
RANGES = {
    **dict.fromkeys(("DCV", "ACV", "ACDCV"), VOLTS),
    **dict.fromkeys(("OHM", "OHMF"), OHMS),
    "DCI": (3e-4, 3e-3, 0.03, 0.3, 1.5),
    **dict.fromkeys(("ACI", "ACDCI"), (0.03, 0.3, 1.0)),
}
AUTO, EXT, SGL, HOLD, SYN = 1, 2, 3, 4, 5  # p. 4-161
EVENTS = {"AUTO": AUTO, "EXT": EXT, "SGL": SGL, "HOLD": HOLD, "SYN": SYN}
UNKNOWN, BAD, RANGE = 16, 32, 64  # of the error register (p. 4-52)
MATHS = {"OFF": 0, "DB": 4, "NULL": 9}  # p. 4-77
FIXED_OHMS = 1e7
COMMAND_S = 0.02
GAP_S = 0.01  # between a command and the request behind it


class _Refused(Exception):
    """A command that isn't done, with its bit of the error register."""


class Sim3457A:
    """The meter at the end of its link, as after power-on (p. 3-7). ``inputs`` is what each
    function would measure, ``refuses`` commands that this meter doesn't know, and ``before``
    is somebody else, just before a command or, as "", before a request. ``mute`` gives no
    answer to a request. ``has_end`` is whether somebody had it mark the end of a message."""

    def __init__(self, *, clock: Callable[[], float]) -> None:
        self._clock = clock
        self.inputs: dict[str, float] = {"DCV": 1.5, "OHM": 1000.0, "FREQ": 1000.0}
        self.function, self.fsource = "DCV", "ACV"
        self.fixed_range: float | None = None
        self.nplc, self.azero, self.fixedz, self.ocomp = 10.0, 1, 0, 0
        self.band, self.delay = 20.0, None
        self.trig, self.tarm, self.nrdgs = AUTO, AUTO, (1, AUTO)
        self.math, self.offset = (0, 0), 0.0
        self.memory: deque[bytes] = deque()
        self.storing = self.buffered = self.has_end = False
        self.format, self.terminals, self.card, self.scan = "ASCII", 1, 0, 0
        self.errors = 0
        self.name = "HP3457A"
        self.refuses: set[str] = set()
        self.before: Callable[[str], None] = lambda command: None
        self.mute = self.off = False
        self.received: list[str] = []
        self.taken: list[
            tuple[str, float, float]
        ] = []  # each reading: function, value, begin
        self.long_answers = False  # each answer in a reading's form
        self._out: bytes | None = None
        self._busy_until = 0.0
        self._message = b""
        self._next = clock()  # when a measurement of its own begins

    # The measurements

    @property
    def ranges(self) -> tuple[float, ...]:
        counts = self.function in ("FREQ", "PER")
        return RANGES[self.fsource if counts else self.function]

    def _true(self) -> float:
        value = self.inputs.get(
            "OHM" if self.function == "OHMF" else self.function, 0.0
        )
        if self.function in ("OHM", "OHMF") and self.fixedz:  # p. 4-56
            value = 1 / (1 / value + 1 / FIXED_OHMS) if value != inf else FIXED_OHMS
        return value

    @property
    def range(self) -> float:
        """The one in use (p. 3-6). Frequency and period range on the signal's size."""
        if self.fixed_range is not None:
            return self.fixed_range
        if self.function in ("FREQ", "PER"):
            return self.ranges[-1]
        return next(
            (r for r in self.ranges if abs(self._true()) <= 1.01 * r), self.ranges[-1]
        )

    def _takes_s(self) -> float:
        each = max(self.nplc / 60, 1e-4) * (1 + self.azero)
        ac = self.function not in ("DCV", "OHM", "OHMF", "DCI")
        settles = (1.0 if self.band < 400 else 0.1) if ac else 1e-3
        return each * (1 + self.ocomp) + (settles if self.delay is None else self.delay)

    def _reading(self, began: float) -> bytes:
        value = self._true()
        if self.function not in ("FREQ", "PER") and abs(value) > 1.01 * self.range:
            value = 1e38  # p. 2-35
        self.taken.append((self.function, value, began))
        for math in self.math:
            if math == MATHS["DB"] and value != 1e38:
                value *= 4.013  # any other number does
            elif math == MATHS["NULL"]:
                value -= self.offset
        if self.format != "ASCII":
            return b"\x12\x34"
        return f"{value:+.7E}\r\n".encode()  # p. 3-29

    def _run(self, later_s: float = 0.0) -> None:
        """What it has measured by itself up to now, or ``later_s`` from now. Each reading takes the one before's
        place in the output buffer (p. 3-29), or goes to the memory."""
        now = self._clock() + later_s
        if (self.trig, self.tarm, self.nrdgs[1]) != (AUTO, AUTO, AUTO):
            self._next = now
            return
        takes = self._takes_s()
        while self._next + takes <= now:
            self._next = max(self._next, now - 3 * takes)
            reading = self._reading(self._next)
            self._next += takes
            if self.storing:
                self.memory.append(reading)
            else:
                self._out = reading

    # The bus

    def hear(self, data: bytes, end: bool) -> int:
        if self.off:
            return 15  # what the adapter says when nobody listens
        self._message += data
        if end:
            message, self._message = self._message.decode("latin-1"), b""
            for command in re.split(r"[;\r\n]+", message):
                if command.strip():
                    self._carry_out(command.strip())
        return 0

    def _carry_out(self, command: str) -> None:
        self.before(command)
        self._run()
        self.received.append(command)
        self._out = None  # any command clears it (p. 3-29)
        self._busy_until = max(self._busy_until, self._clock()) + COMMAND_S
        name, _, values = command.partition(" ")
        try:
            if name in self.refuses:
                raise _Refused(UNKNOWN)
            if name.endswith("?"):
                self._out = self._asked(name[:-1]).encode() + b"\r\n"
            else:
                self._set(name, values.split(",") if values else [])
        except _Refused as refused:
            self.errors |= refused.args[0]

    def _asked(self, name: str) -> str:
        if name == "ERR":
            errors, self.errors = self.errors, 0
            return str(errors)
        if name == "ID":
            return self.name
        if name in ("NRDGS", "MATH"):
            both = self.nrdgs if name == "NRDGS" else self.math
            return ",".join(f"{n:+.7E}" if self.long_answers else str(n) for n in both)
        numbers = {
            "RANGE": self.range, "NPLC": self.nplc, "AZERO": self.azero,
            "FIXEDZ": self.fixedz, "OCOMP": self.ocomp, "MCOUNT": len(self.memory),
            "TRIG": self.trig, "TARM": self.tarm, "TERM": self.terminals,
            "OPT": self.card, "SLIST": self.scan, "LINE": 60.0, "CALNUM": 7,
        }  # fmt: skip
        if name not in numbers:
            raise _Refused(UNKNOWN)
        value = numbers[name]
        if self.long_answers:
            return f"{value:+.7E}"
        return str(value) if isinstance(value, int) else f"{value:.6E}"

    def _set(self, name: str, values: list[str]) -> None:
        first = values[0] if values else ""
        if name in (*RANGES, "FREQ", "PER"):
            self.function = name
            self.fixed_range = None
            if first not in ("", "AUTO"):
                fits = [r for r in self.ranges if float(first) <= r]
                if not fits:
                    raise _Refused(RANGE)
                self.fixed_range = fits[0]
            return
        event = EVENTS.get(first, AUTO)
        match name:
            case "TRIG":
                self.trig = event
            case "TARM":
                self.tarm = event
            case "NRDGS":
                self.nrdgs = int(first), EVENTS[values[1]]
            case "NPLC":
                self.nplc = float(first)
            case "AZERO":
                self.azero = int(first == "ON")
            case "FIXEDZ":
                self.fixedz = int(first == "ON")
            case "ACBAND":
                self.band = float(first)
            case "DELAY":
                self.delay = float(first) if first else None
            case "FSOURCE":
                self.fsource = first
            case "MATH":
                self.math = MATHS[first], 0
            case "MEM":
                self.storing = first != "OFF"  # OFF keeps what's there (p. 4-79)
            case "OFORMAT":
                self.format = first
            case "INBUF":
                self.buffered = first == "ON"
            case _:
                raise _Refused(UNKNOWN)

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        if self.off:
            return None
        if self._out is None:
            self.before("")
        self._run(GAP_S)
        now, waits = self._clock(), 0.0
        if self._out is None:
            if self.memory and self.storing:  # it takes one from there (p. 3-37)
                self._out = self.memory.popleft()
            elif self.trig == SYN and self.tarm == AUTO and not self.mute:
                # The request itself starts one (p. 3-42).
                began = max(now, self._busy_until)
                waits = began + self._takes_s() - now
                self._out = self._reading(began)
            elif (self.trig, self.tarm, self.nrdgs[1]) == (AUTO, AUTO, AUTO):
                waits = self._next + self._takes_s() - now
                self._out = self._reading(self._next)
                self._next += self._takes_s()
        waits = max(waits, self._busy_until - now)
        if self._out is None or waits > wait_s:
            return None
        part, rest = self._out[:size], self._out[size:]
        self._out = rest or None
        return waits, part, self.has_end and not rest


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the meter at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: Sim3457A(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
