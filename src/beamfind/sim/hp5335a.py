"""A pretend HP 5335A with Option 040 behind a pretend network adapter: the readings, and
the device commands that Beamfind sends, on either firmware.

The pages are those of its Operating and Service Manual (05335-90021), as printed, and "add.
p." those of the addendum for firmware 1.1. What it assumes beyond them is in
``tests/sim/assumptions/hp5335a.txt``.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass

from beamfind.sim.vxi11 import SimAnswerer, SimGateway

# What separates commands; two letters and a number; or two letters alone (pp. 3-26, 3-30).
_TOKEN = re.compile(
    rb"[ ,;\r\n]|(?P<name>GA|AT|BT) *(?P<number>[+-]?\d*\.?\d*)|(?P<terse>PQ|RE)"
    rb"|(?P<code>FN|GM|CY|WA|SR|SO|DR|MD|SD|SM|SS|RH|XE|CO|AU|TR|[AB][PSAXFZ])(?P<digit>\d+)"
)
FREQ_A, TOTAL, PERIOD, LEVELS, FREQ_B = 1, 3, 9, 14, 17
_LETTER = {FREQ_A: b"F", FREQ_B: b"F", PERIOD: b"S", TOTAL: b"T"}
COMMAND_S = 0.045  # what one takes (p. 3-33)
AUTO_S = 3.0  # until auto trigger has found the signal (p. 3-36)


@dataclass
class Signal:
    """What is connected to an input: its frequency, its lowest and its highest voltage."""

    hz: float
    low: float
    high: float


def _format(letter: bytes, value: float, firmware: str) -> bytes:
    """One reading as it goes out (p. 3-32), with an exponent that's a multiple of 3."""
    exponent = 0
    while abs(value) >= 1000:
        value, exponent = value / 1000, exponent + 3
    while value and abs(value) < 0.1:
        value, exponent = value * 1000, exponent - 3
    text = f"{value:+.6f}"
    if firmware == "1.0" and text[1] == "0":  # add. p. 6
        text = text[0] + text[2:]
    return letter + f"{text:>14}E{exponent:+03d}".encode() + b"\r\n"


class Sim5335A:
    """The counter at the end of its link. ``signals`` is what each input gets, or None.
    ``refuses`` are commands that this counter doesn't take, ``error`` is whether its display
    shows one, ``damaged`` whether an input at 50 ohms got more than 5 V, and ``hung`` whether
    somebody listened before it had done its commands."""

    def __init__(self, *, clock: Callable[[], float], firmware: str = "1.0") -> None:
        self._clock = clock
        self.firmware = firmware
        self.signals: dict[str, Signal | None] = {"A": Signal(1000, -1, 3.3), "B": None}
        self.refuses: set[bytes] = set()
        self.error = self.damaged = self.hung = False
        self.settings: dict[str, float] = {
            "FN": FREQ_A,
            "GA": 0.25,  # the panel's knob, until a program sets it
            "CY": 1,
            **dict.fromkeys(("GM", "WA", "AU", "TR", "MD", "AT", "BT"), 0),
            **{x + key: 0 for x in "AB" for key in "PSAXFZ"},
        }
        self.written: list[bytes] = []
        self._message = b""
        self._waiting: list[bytes] = []  # done, and kept for somebody to listen
        self._before = b""  # the letter of the last reading
        self._busy_until = self._auto_at = 0.0
        self._start()

    def panel(self, **settings: float) -> None:
        """Somebody changes settings after LOCAL. What's under way goes on."""
        self._measure()
        self.settings |= settings
        if "FN" in settings:
            self._start()

    def connect(self, name: str, signal: Signal | None) -> None:
        self._measure()
        self.signals[name] = signal
        self._check_damage()
        self._start()

    def _check_damage(self) -> None:
        for name, signal in self.signals.items():
            if signal and self.settings[name + "Z"]:
                self.damaged |= max(abs(signal.low), abs(signal.high)) > 5

    def _start(self, at: float | None = None) -> None:
        """Begin a measurement, in the settings and with the signals of this moment."""
        began = self._clock() if at is None else at
        self._under_way = dict(self.settings), dict(self.signals), began
        gate = self.settings["GA"] + (0.0015 if self.firmware == "1.0" else 0.0002)
        self._ends: float | None = began + gate

    def _level(self, name: str, settings: dict, signal: Signal | None) -> float:
        """The level that an input triggers at, before its attenuator (p. 3-7)."""
        if settings["AU"] and not settings["TR"]:  # add. p. 5
            return (signal.low + signal.high) / 2 if signal else 0.0
        tenfold = 10 if settings[name + "X"] else 1
        return settings[name + "T"] * tenfold if settings["TR"] else 0.0

    def _result(self) -> list[bytes] | None:
        """What the measurement under way gives, or None if it never ends."""
        settings, signals, began = self._under_way
        function = int(settings["FN"])
        if function == LEVELS:
            levels = {n: self._level(n, settings, signals[n]) for n in "AB"}
            return [self._say(n.encode(), level) for n, level in levels.items()]
        name = "B" if function == FREQ_B else "A"
        signal = signals[name]
        if signal is not None and settings[name + "A"]:  # AC: without its middle
            half = (signal.high - signal.low) / 2
            signal = Signal(signal.hz, -half, half)
        counts = signal is not None
        if signal is not None:
            counts = signal.low < self._level(name, settings, signal) < signal.high
        if name == "B" and settings["AU"] and not settings["TR"]:
            counts = counts and signals["A"] is not None
        if not counts:
            empty = function == TOTAL and self.firmware != "1.0"  # add. p. 4
            return [self._say(b"T", 0)] if empty else None
        assert signal is not None
        hz = signal.hz + 123 * settings["MD"]
        if settings["AU"] and began < self._auto_at:
            hz *= 1.5  # the level wasn't found yet
        assert self._ends is not None
        value = {PERIOD: 1 / hz, TOTAL: round(hz * (self._ends - began))}.get(
            function, hz
        )
        if function == TOTAL and self.firmware == "1.0" and settings["CY"] != 3:
            value += 7  # add. p. 4
        return [self._say(_LETTER[function], value)]

    def _say(self, letter: bytes, value: float) -> bytes:
        """One reading. Firmware 1.1 may send the last one's letter first (add. p. 7)."""
        old, self._before = self._before, letter
        extra = old if self.firmware != "1.0" and old != letter else b""
        return extra + _format(letter, value, self.firmware)

    def _measure(self) -> None:
        """Finish what is done by now. Nobody listens."""
        now = self._clock()
        while self._ends is not None and self._ends <= now:
            done, at = self._result(), self._ends
            if done is None:
                self._ends = None
            elif self.settings["WA"]:  # it waits, and measures no more (p. 3-34)
                self._waiting, self._ends = done, None
            else:
                self._go_on(at)

    def _go_on(self, at: float) -> None:
        """What comes after a reading (p. 3-5)."""
        self._ends = None
        if self.settings["CY"] != 3:
            self._start(at + 0.25)

    def hear(self, data: bytes, end: bool) -> int:
        self.written.append(data)
        self._message += data
        if end:
            message, self._message = self._message, b""
            self._measure()
            self._carry_out(message)
            self._check_damage()
        return 0

    def _carry_out(self, message: bytes) -> None:
        """Do what the commands say, one after the other, up to one that's invalid."""
        at, self.error = 0, False
        while at < len(message):
            token = _TOKEN.match(message, at)
            if token is None or token[0] in self.refuses:
                self.error, self._ends = True, None
                self._waiting = []
                return
            at = token.end()
            if not token[0].strip(b" ,;\r\n"):
                continue
            self._busy_until = max(self._busy_until, self._clock()) + COMMAND_S
            self._waiting = []  # a command ends the wait (p. 3-34)
            if token["terse"] == b"PQ":
                over = b"" if self.firmware == "1.0" else b"0"  # add. p. 6
                before = self._before
                if self._ends is None or self._result() is None:
                    self._waiting = [over + bytes(range(30))]
                self._before = before
            elif token["terse"]:
                self._start()
            elif token["name"]:
                self.settings[token["name"].decode()] = float(token["number"])
            else:
                self._set(token["code"].decode(), int(token["digit"]))

    def _set(self, code: str, digit: int) -> None:
        self.settings[code] = digit
        if code == "AU" and digit:
            self._auto_at = self._busy_until + AUTO_S
        if code == "FN":
            self._start()

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        now = self._clock()
        if now < self._busy_until:
            self.hung = True
        if self.hung:
            return None
        self._measure()
        if not self._waiting:
            if self._ends is None or self._ends - now > wait_s:
                return None
            after, done, at = self._ends - now, self._result(), self._ends
            if done is None:
                self._ends = None
                return None
            if done[1:] and self.settings["WA"]:
                self._waiting, self._ends = done[1:], None
            else:
                self._go_on(at)
            return after, done[0], False
        reading = self._waiting.pop(0)
        if not self._waiting and self._ends is None:
            self._go_on(now)
        return 0.0, reading, not reading.endswith(b"\n")


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the counter at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: Sim5335A(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
