"""A pretend Keithley 197, 175 or 195A behind a pretend network adapter: the readings, the
status word and the codes that Beamfind sends.

The pages are those of the Model 1973 interface manual (1973-901-01 Rev C), as printed, and
"1753" those of the 175's (1753-901-01 Rev E). In ``SimKeithley195`` they're those of the
195A's manual (195A-901-01 Rev F). The 197 does what a real 197A did (bench 2026-12-27). What
it assumes beyond that is in
``tests/sim/assumptions/keithley197.txt`` and ``keithley195.txt``.
"""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from beamfind.sim.vxi11 import SimAnswerer, SimGateway

DCV, ACV, OHM, DCA, ACA, DC_DB, AC_DB = CODES = 0, 1, 2, 4, 5, 6, 7  # p. 4-7
_NAMES = ("DCV", "ACV", "OHM", "DCA", "ACA", "DCD", "ACD")
_LETTERS = dict(zip(CODES, _NAMES, strict=True))
# The highest number of each range, by its code.
_VOLTS = (0.2, 2, 20, 200, 1000)
_OHMS = (200, 2e3, 2e4, 2e5, 2e6, 2e7, 2e8)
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

    # What each command takes (Table 4-3, p. 4-5). A string with anything else is dropped whole.
    commands = re.compile(
        rb"[ \r\n]|(?P<code>R[0-5]|[ZDKGB][01]|T[0-5]|U0|L0)|(?P<value>V[+-]?[\d.]+)"
    )

    # What a real 197A showed, and nobody has seen of a 195A: in autorange the word has the
    # range in use, a finished reading makes way for the next one, REL's own reading is 0
    # already, an overload has nines, one button has the three highest ranges of ohms, and T0
    # after an overload in T1 stops it for good, but for one more reading.
    range_in_use = newest_waits = stored_is_zero = nines = shared_button = freezes = (
        True
    )

    def __init__(self, model: str = "197", *, clock: Callable[[], float]) -> None:
        self._clock = clock
        self.model = model
        self.inputs = {DCV: 1.23456, ACV: 0.5, OHM: 1500.0, DCA: 0.0123, ACA: 0.001}
        self.function, self.range, self.trigger = DCV, 0, 0
        self.used = 2  # the range of the last measurement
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
        self.frozen = self._last_one = False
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
        source = {DC_DB: DCV, AC_DB: ACV}.get(self.function, self.function)
        value = self.inputs.get(source, 0.0)
        self._now = _Measurement(self.function, self.range, value, at + self._takes_s())

    def _takes_s(self) -> float:
        slow = self.function == OHM
        if self.model == "197" and self.running:
            return 0.32
        if self.model == "197":
            return 0.45 if slow else 0.52 if self.function in (ACV, AC_DB) else 0.4
        return 1.0 if slow else 0.7  # 1753, the specifications

    def _tops(self, function: int) -> tuple[float, ...]:
        """The highest number of each range, from the code 1."""
        return {OHM: _OHMS, DCA: _AMPS, ACA: _AMPS}.get(function, _VOLTS)

    def _measure(self) -> None:
        while self._now is not None and self._now.ends <= self._clock():
            done, self._now = self._now, None
            self.shown = self._text(done)
            if self._waiting is None or self.newest_waits:
                self._waiting = self.shown
            if self.running:
                self._begin(done.ends)

    def _text(self, done: _Measurement) -> str:
        """One reading (Figure 4-3, p. 4-10)."""
        value, places = done.value, 4 if self.model == "175" else 5
        ranges = self._tops(done.function)
        tops = [ranges[done.range - 1]] if done.range else ranges
        if self.shared_button and (done.function, done.range) == (OHM, 5):
            tops = ranges[4:]
        top = next((top for top in tops if abs(value) <= 1.1 * top), None)
        flag, self.used = "N", 1 + ranges.index(top or tops[-1])
        if top is None and self.nines:
            flag, value, top = "O", 9.99999e9, 1e9
        elif top is None:  # it looks like any number
            flag, value, top = "O", 1.1 * tops[-1], tops[-1]
        elif done.function in (DC_DB, AC_DB):
            value, top = 20 * math.log10(max(abs(value), 1e-6) / 0.7746), 100
            self.used = 4
        if flag == "N" and self.baseline and self.baseline[0] == done.function:
            flag, stored = "Z", self.baseline[1]
            if stored is None:  # the next one after REL is stored
                self.baseline = done.function, value
                stored = value if self.stored_is_zero else 0.0
            value -= stored
        exponent = math.floor(math.log10(top))
        number = f"{value / 10**exponent:+.{places}f}E{exponent:+d}"
        return (flag + _LETTERS[done.function] if self.prefix else "") + number

    # The bus

    def hear(self, data: bytes, end: bool) -> int:
        self.written.append(data)
        if self.frozen:
            return 0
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
            command = self.commands.match(string, at)
            if command is None or command[0].decode() in self.refuses:
                return
            at = command.end()
            if command["code"]:
                found.append(command["code"].decode())
            self.calibrated |= bool(command["value"]) or command["code"] in (
                b"L0",
                b"L1",
            )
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
            over = self.shown.startswith("O")
            self._last_one = self.freezes and over and (self.trigger, digit) == (1, 0)
            self.trigger, self.running = digit, False
        elif letter == "G":
            self.prefix = not digit
        elif letter == "U":
            self._word_due = True

    @property
    def relative(self) -> bool:
        return self.baseline is not None and self.baseline[0] == self.function

    def _digit(self) -> int:
        """The range in the status word: in autorange the one in use, or 0 (p. 4-7)."""
        if self.shared_button and (self.function, self.range) == (OHM, 5):
            return max(5, self.used)
        return self.range or (self.used if self.range_in_use else 0)

    def _word(self) -> str:
        """The status word (Figure 4-1, p. 4-7). A 175's lacks the logger's digit (1753
        p. 3-12)."""
        now = f"{self.function}{self._digit()}{self.relative:d}0{self.trigger}"
        logger = "0" if self.model == "197" else ""
        return (self.model if self.prefix else "") + now + logger + "0000:"

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        if self.sends:
            message = self.sends.pop(0)
            return None if message is None else (0.0, message + b"\r\n", True)
        if self.frozen:
            return None
        self.frozen = self._last_one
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
            return 0.0, f"{self._word()}\r\n".encode("latin-1"), True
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


class SimKeithley195(SimKeithley197):
    """A 195A or 195 with the Model 1950 option. ``disturbed`` is whether a setting reached
    it in current, where one can open or close the circuit."""

    range_in_use = newest_waits = stored_is_zero = nines = shared_button = freezes = (
        False
    )

    commands = re.compile(  # Table 4-11, pp. 4-15 and 4-16
        rb"[ \r\n]|(?P<code>[FP][0-6]|[RT][0-7]|S\d|[ZKBA][01]|G[0-5]|U0|L1|H\d)"
        rb"|(?P<value>V[+-]?[\d.]+)"
    )

    def __init__(self, model: str = "195A", *, clock: Callable[[], float]) -> None:
        # What it wakes up with (Table 4-10, p. 4-13)
        self.speed, self.filter, self.source, self.multiplex = 2, 3, 0, 0
        self.disturbed = False
        self._settled_at = 0.0
        super().__init__(model, clock=clock)
        self.trigger = 6

    def _begin(self, at: float) -> None:
        """One that begins within 2 s of a change of function is wrong."""
        super()._begin(at)
        if self._now is not None and at < self._settled_at:
            self._now.value *= 0.9

    def _takes_s(self) -> float:
        """All the samples of the rate and of the filter (Tables 4-13 and 4-14), each as long
        as the specifications have it."""
        one = 0.017 if self.speed == 0 else 0.03 if self.speed < 6 else 0.114
        samples = (1, 1, 2, 4, 8, 16, 1, 2, 4, 8)[self.speed]
        return one * samples * (1, 64, 32, 8)[self.filter]

    def _tops(self, function: int) -> tuple[float, ...]:
        """Table 4-12, p. 4-17."""
        return {
            DCV: (0.02, 0.2, 2, 20, 200, 1000, 1000),
            ACV: (0.2, 0.2, 2, 20, 200, 700, 700),
            OHM: (20, 200, 2e3, 2e4, 2e5, 2e6, 2e7),
        }.get(function, (2e-5, 2e-4, 2e-3, 0.02, 0.2, 2, 2))

    def _carry_out(self, string: bytes) -> None:
        in_current = self.function in (DCA, ACA)
        if in_current and string.strip() != b"U0":
            self.disturbed = True
        super()._carry_out(string)

    def _set(self, letter: str, digit: int) -> None:
        if letter == "F":
            now = (DCV, ACV, OHM, DCA, ACA)[digit]
            if now != self.function:
                self._settled_at = self._clock() + 2.0
            # Each function has a rate and a filter of its own at the panel (p. 2-5).
            self.function, self.speed, self.filter = now, 6 if now == ACV else 2, 2
        elif letter == "R":
            self.range = digit
        elif letter in "SPBA":
            name = {"S": "speed", "P": "filter", "B": "source", "A": "multiplex"}[
                letter
            ]
            setattr(self, name, digit)
        elif letter == "Z" and digit:
            self.baseline = self.function, None
        elif letter != "G":  # the formats without a prefix aren't played
            super()._set(letter, digit)

    def _word(self) -> str:
        """Table 4-15, p. 4-20, with two bytes for the delay that are no digits."""
        function = (DCV, ACV, OHM, DCA, ACA).index(self.function)
        return (
            f"{self.model} {self.trigger}{function}{self._digit()}000{self.speed}0"
            f"{self.relative:d}\n\xff{self.multiplex}04{self.source}{self.filter}=:"
        )


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    meter: type[SimKeithley197] = SimKeithley197,
) -> SimGateway:
    """An adapter with this serial number, and ``meter`` at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: meter(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
