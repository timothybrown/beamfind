"""A pretend HP 3456A behind a pretend network adapter: its readings, and the program
codes that Beamfind sends.

The pages are those of its Operating and Service Manual (03456-90006), as printed. What
it assumes beyond them is in ``tests/sim/assumptions/hp3456a.txt``.
"""

import re
from collections.abc import Callable

from beamfind.sim.vxi11 import SimAnswerer, SimGateway

# W, a space, CR, LF or a small letter, which mean nothing (p. 3-29); a code; or a number
# and the register it goes to (pp. 3-23 and 3-24).
_TOKEN = re.compile(
    rb"[W \r\na-df-z]|(?P<code>FL|RS|SO|SW|[FRSTZMPO])(?P<digit>\d)"
    rb"|(?P<number>[+-]?\d*\.?\d+)ST(?P<register>[NIDG])"
)
# The highest and lowest range codes of volts DC, volts AC twice, and ohms twice (p. 3-5).
_RANGES = {1: (2, 6), 2: (3, 6), 3: (3, 6), 4: (2, 9), 5: (2, 9)}

# After settings with Hold and no trigger it sends its last reading once more (bench).
REPEATS_AFTER_S = 0.096
# An overload on a set range comes this soon after its trigger (bench).
OVERLOAD_S = 0.009


class Sim3456A:
    """The meter at the end of its link. ``shows`` is what a measurement gives, as it goes
    out but for its end, and ``gives`` has others by function code. One takes ``takes_s``
    at 10 power line cycles, but an overload on a set range 9 ms. Without ``restarts`` it ignores a single trigger while it
    measures. ``refuses`` are codes that this meter doesn't take, and
    ``error`` is whether its display shows one. ``front`` is its FRONT/REAR switch."""

    def __init__(self, *, clock: Callable[[], float], takes_s: float = 0.4) -> None:
        self._clock = clock
        self.takes_s = takes_s
        self.shows = b"+1.234567E+0"
        self.gives: dict[int, bytes] = {}
        self.restarts = True
        self.refuses: set[bytes] = set()
        self.error = False
        self.front = True
        self.spoils = b"7"  # what a digit becomes in a reading that a message meets
        self.settings: dict[str, float] = {
            **dict.fromkeys(("S", "M", "FL", "RS", "SO", "P"), 0),
            **dict.fromkeys(("F", "R", "Z", "O", "T", "N"), 1),
            "I": 10,
            "D": -1,
            "G": 5,
        }
        self.written: list[bytes] = []
        self._message = b""
        self._waiting: bytes | None = None  # finished, and nobody has read it
        self._switch: bytes | None = None  # the answer to SW1
        # What it sent last, and when it sends that once more after settings with Hold.
        self._last: bytes | None = None
        self._again: float | None = None
        self._start()

    def panel(
        self, *, shows: bytes | None = None, running: bool | None = None, **keys: float
    ) -> None:
        """Somebody changes the input, the trigger, or other settings after LOCAL."""
        self._measure()
        if shows is not None:
            self.shows = shows
        self.settings |= keys
        if self.settings["S"]:
            self.settings["Z"] = 1  # it turns autozero on by itself (p. 3-6)
        if running is False:
            self.settings["T"], self._ends = 4, None
        elif running or keys:
            self.settings["T"] = 1
            self._start()

    def _start(self) -> None:
        """Begin a measurement, in the settings of this moment."""
        self._under_way = dict(self.settings)
        self._ends: float | None = self._clock() + self._takes()

    def _takes(self) -> float:
        if self.settings["R"] != 1 and b"1999999" in self._sees(self.settings):
            return OVERLOAD_S
        return self.takes_s * max(1.0, self.settings["I"] / 10)

    def _sees(self, settings: dict[str, float]) -> bytes:
        return self.gives.get(int(settings["F"]), self.shows)

    def _finish(self) -> bytes:
        done = self._under_way
        reading = self._sees(done)
        if done["S"] or done["M"]:  # a ratio, or the result of its math
            reading = b"+0.500000E+0"
        if self.settings["T"] == 1:
            self._under_way = dict(self.settings)
            assert self._ends is not None
            self._ends += self._takes()
        else:
            self._ends = None
        return b",".join([reading] * int(done["N"]))

    def _measure(self) -> None:
        while self._ends is not None and self._ends <= self._clock():
            self._waiting = self._finish()

    def hear(self, data: bytes, end: bool) -> int:
        self.written.append(data)
        self._message += data
        if end:
            message, self._message = self._message, b""
            self._measure()
            if self._waiting is not None:  # spoilt: one digit has become another
                self._waiting = self._waiting[:4] + self.spoils + self._waiting[5:]
            self._again = None
            self._carry_out(message)
            if self.settings["T"] == 4 and self._last and b"SW" not in message:
                self._again = self._clock() + REPEATS_AFTER_S
        return 0

    def _carry_out(self, message: bytes) -> None:
        """Do what the codes say, one after the other, up to one that's invalid."""
        at, self.error = 0, False
        while at < len(message):
            token = _TOKEN.match(message, at)
            if token is None or token[0] in self.refuses:
                self._fail()
                return
            at = token.end()
            if token["register"]:
                self.settings[token["register"].decode()] = float(token["number"])
            elif token["code"]:
                self._code(token["code"].decode(), int(token["digit"]))
            low, high = _RANGES[int(self.settings["F"])]
            wrong_range = not low <= self.settings["R"] <= high
            wrong_range = wrong_range and self.settings["R"] != 1
            filters_ohms = self.settings["F"] > 3 and self.settings["FL"]
            no_zero = self.settings["S"] and not self.settings["Z"]
            if wrong_range or filters_ohms or no_zero:
                self._fail()  # errors 3, 2 and 1 (p. 3-4)
                return

    def _fail(self) -> None:
        self.error, self._ends = True, None

    def _code(self, code: str, digit: int) -> None:
        if code == "SW":
            self._switch = b"1" if self.front else b"0"
            return
        self.settings[code] = digit
        if code == "T" and digit == 3 and self._ends is not None and not self.restarts:
            return
        if code == "T" and digit in (1, 3):
            self._start()

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        self._measure()
        now = self._clock()
        after, message = 0.0, self._waiting
        if message is None and self._switch is not None:
            message, self._switch = self._switch, None
            return after, message + b"\r\n", True
        if message is not None:
            self._waiting = None
        elif self._again is not None and self._again - now <= wait_s:
            after, message, self._again = max(0.0, self._again - now), self._last, None
        elif self._ends is None or self._ends - now > wait_s:
            return None
        else:
            after = self._ends - now
            message = self._finish()
        assert message is not None
        self._last = message
        return after, message + b"\r\n", True


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the meter at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: Sim3456A(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
