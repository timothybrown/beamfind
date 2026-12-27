"""A pretend Keithley 197 or 175 behind a pretend network adapter: the readings, the status
word and the codes that Beamfind sends.

The pages are those of the Model 1973 interface manual (1973-901-01 Rev C), as printed, and
"1753" those of the 175's (1753-901-01 Rev E). What it assumes beyond them is in
``tests/sim/assumptions/keithley197.txt``.
"""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from beamfind.sim.vxi11 import SimAnswerer, SimGateway

DCV, ACV, OHM, DCA, ACA, DC_DB, AC_DB = CODES = 0, 1, 2, 4, 5, 6, 7  # p. 4-7
_NAMES = ("DCV", "ACV", "OHM", "DCA", "ACA", "DCD", "ACD")
_LETTERS = dict(zip(CODES, _NAMES, strict=True))
# What each command takes (Table 4-3, p. 4-5). A string with anything else is dropped whole.
_COMMAND = re.compile(
    rb"[ \r\n]|(?P<code>R[0-5]|[ZDKGB][01]|T[0-5]|U0|L0)|(?P<value>V[+-]?[\d.]+)"
)
# The highest number of each range, by its code.
_VOLTS = (0.2, 2, 20, 200, 1000)
_OHMS = (200, 2e3, 2e4, 2e5, 2e8)
_AMPS = (2e-4, 2e-3, 0.02, 0.2, 2, 20)


@dataclass
class _Measurement:
    """What it began with: a change after that doesn't touch it."""

    function: int
    range: int
    value: float
    ends: float


class SimKeithley197:
    """The meter at the end of its link. ``inputs`` is what each function sees, and
    ``shown`` what the display has. ``sends`` are messages that go out before its own, None
    for silence.
    ``refuses`` are codes that this meter doesn't take. ``calibrated`` is whether anything
    reached its calibration."""

    def __init__(self, model: str = "197", *, clock: Callable[[], float]) -> None:
        self._clock = clock
        self.model = model
        self.inputs = {DCV: 1.23456, ACV: 0.5, OHM: 1500.0, DCA: 0.0123, ACA: 0.001}
        self.function, self.range, self.trigger = DCV, 0, 0
        self.prefix = True
        self.baseline: tuple[int, float | None] | None = None  # and its function
        self.refuses: set[str] = set()
        self.calibrated = False
        self.sends: list[bytes | None] = []
        self.written: list[bytes] = []
        self.shown = ""
        self._message = b""
        self._kept = b""  # a string that no X has carried out yet
        self._word_due = False
        self._waiting: str | None = None  # finished, and nobody has read it
        self._now: _Measurement | None = None
        self.running = True  # one after the other, as it does from power-on
        self._begin(clock())

    def panel(
        self, *, function: int | None = None, range: int | None = None, **inputs: float
    ) -> None:
        """Somebody presses a button, or changes what a function's input gets, by the
        letters in its readings."""
        self._measure()
        self.function = self.function if function is None else function
        self.range = self.range if range is None else range
        for letters, value in inputs.items():
            self.inputs[CODES[_NAMES.index(letters)]] = value

    # Measuring

    def _begin(self, at: float) -> None:
        """Start one, unless one is under way."""
        if self._now is not None:
            return
        slow = self.function == OHM
        if self.model == "197":
            takes = 0.65 if slow else 0.5  # the specifications
        else:
            takes = 1.0 if slow else 0.7  # 1753, the specifications
        source = {DC_DB: DCV, AC_DB: ACV}.get(self.function, self.function)
        value = self.inputs[source]
        self._now = _Measurement(self.function, self.range, value, at + takes)

    def _measure(self) -> None:
        while self._now is not None and self._now.ends <= self._clock():
            done, self._now = self._now, None
            self.shown = self._text(done)
            self._waiting = self._waiting or self.shown
            if self.running:
                self._begin(done.ends)

    def _text(self, done: _Measurement) -> str:
        """One reading (Figure 4-3, p. 4-10)."""
        value, places = done.value, 5 if self.model == "197" else 4
        ranges = {OHM: _OHMS, DCA: _AMPS, ACA: _AMPS}.get(done.function, _VOLTS)
        tops = [ranges[done.range - 1]] if done.range else ranges
        top = next((top for top in tops if abs(value) <= 1.1 * top), None)
        flag = "N"
        if top is None:  # it looks like any number
            flag, value, top = "O", 1.1 * tops[-1], tops[-1]
        elif done.function in (DC_DB, AC_DB):
            value, top = 20 * math.log10(max(abs(value), 1e-6) / 0.7746), 10
        if flag == "N" and self.baseline and self.baseline[0] == done.function:
            flag, stored = "Z", self.baseline[1]
            if (
                stored is None
            ):  # the next one after REL is stored, and goes out as it is
                self.baseline = done.function, value
            value -= stored or 0.0
        exponent = math.floor(math.log10(top))
        number = f"{value / 10**exponent:+.{places}f}E{exponent:+d}"
        return (flag + _LETTERS[done.function] if self.prefix else "") + number

    # The bus

    def hear(self, data: bytes, end: bool) -> int:
        self.written.append(data)
        self._message += data
        if end:
            message, self._message = self._message, b""
            self._measure()
            *strings, self._kept = (self._kept + message).split(b"X")
            for string in strings:
                self._carry_out(string)
        return 0

    def _carry_out(self, string: bytes) -> None:
        """One string up to its X, or nothing of it (p. 4-3)."""
        at, found = 0, []
        while at < len(string):
            command = _COMMAND.match(string, at)
            if command is None or command[0].decode() in self.refuses:
                return
            at = command.end()
            if command["code"]:
                found.append(command["code"].decode())
            self.calibrated |= bool(command["value"]) or command["code"] == b"L0"
        for code in found:
            self._set(code[0], int(code[1]))
        if self.trigger in (4, 5):  # X is the trigger
            self.running = self.trigger == 4
            self._begin(self._clock())

    def _set(self, letter: str, digit: int) -> None:
        if letter == "R" and self.function not in (DCA, ACA):  # p. 4-5
            self.range = digit
        elif letter == "D" and self.function not in (OHM, DCA, ACA):  # p. 4-4
            self.function, self.range = self.function % 6 + 6 * digit, 0
        elif letter == "Z" and not digit:
            self.baseline = None
        elif letter == "Z" and not self.relative:
            self.baseline = self.function, None
        elif letter == "T":
            self.trigger, self.running = digit, False
        elif letter == "G":
            self.prefix = not digit
        elif letter == "U":
            self._word_due = True

    @property
    def relative(self) -> bool:
        return self.baseline is not None and self.baseline[0] == self.function

    def _word(self) -> str:
        """The status word (Figure 4-1, p. 4-7). A 175's lacks the logger's digit (1753
        p. 3-12)."""
        now = f"{self.function}{self.range}{self.relative:d}0{self.trigger}"
        logger = "0" if self.model == "197" else ""
        return (self.model if self.prefix else "") + now + logger + "0000:"

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        if self.sends:
            message = self.sends.pop(0)
            return None if message is None else (0.0, message + b"\r\n", True)
        self._measure()
        waited = self._waiting
        if self.trigger in (
            0,
            1,
        ):  # being asked to talk is the trigger, for the word too
            self.running = self.trigger == 0
            self._begin(self._clock())
        if self._word_due:
            self._word_due = False
            return 0.0, f"{self._word()}\r\n".encode(), True
        after = 0.0
        if waited is None:
            if self._now is None or self._now.ends - self._clock() > wait_s:
                return None
            after, done = self._now.ends - self._clock(), self._now
            self._now = None
            self.shown = waited = self._text(done)
            if self.running:
                self._begin(done.ends)
        self._waiting = None
        return after, f"{waited}\r\n".encode(), True


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and a 197 at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: SimKeithley197(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
