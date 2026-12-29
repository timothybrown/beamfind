"""A pretend HP 3478A behind a pretend network adapter: its readings, its status and the
program codes that Beamfind sends.

OM is its Operator's Manual (03478-90000) and SM its Service Manual (03478-90001), with the
pages as printed. What it assumes beyond them is in ``tests/sim/assumptions/hp3478a.txt``.
"""

import re
from collections.abc import Callable

from beamfind.sim.vxi11 import SimAnswerer, SimGateway

DCV, ACV, OHM2, OHM4, DCA, ACA = range(1, 7)  # OM 59
# The lowest and highest range code of each function (OM 59). The range of code n goes up to
# 3.03099 times 10 to the n, in volts, amps or ohms (SM 1-2 to 1-4).
_RANGES = dict(
    zip(range(1, 7), ((-2, 2), (-1, 2), (1, 7), (1, 7), (-1, 0), (-1, 0)), strict=True)
)
_TOP = 303_099  # counts at 5½ digits
_DOWN = 27_000  # autorange goes lower at this many or fewer (SM 3-5)
# Readings a second in DC volts by digits, at 60 and 50 Hz, without and with autozero (SM 1-2).
_RATES = {
    (False, False): {3: 90, 4: 35, 5: 4.4},
    (False, True): {3: 60, 4: 20, 5: 2.3},
    (True, False): {3: 85, 4: 30, 5: 3.7},
    (True, True): {3: 50, 4: 17, 5: 1.9},
}
_AC_RATES = {3: 1.4, 4: 1.4, 5: 1.0}  # SM 1-3
_AC_RANGE_S = 0.6  # more for each change of range (SM 1-3)
_SETTLES_S = {6: 0.03, 7: 0.3}  # the two highest ranges of ohms (SM 1-3)

# Lower case, spaces, commas, semicolons and these control characters mean nothing (SM 3-11).
_NOTHING = re.compile(rb"[a-z ,;\0\t\n\v\f\r]")
_CODE = re.compile(
    rb"(?P<never>[CWX])|(?P<other>H[0-7]|F7|T[25]|D[1-3]|M[0-7]{2}|R-3|[KES])"
    rb"|B|F[1-6]|R(?:-[12]|[0-7A])|N[3-5]|Z[01]|T[134]"
)


class Sim3478A:
    """The meter at the end of its link.

    ``inputs`` is what each function sees at the front terminals, by its code, and ``rear``
    at the rear ones. ``front``, ``cal_enabled`` and ``hz50`` are its switches, and ``dac`` and
    ``mask`` two bytes of its status. ``errors`` is its error register, and ``spoilt`` the
    ranges with a wrong checksum, as function and range code.

    ``loses`` are codes that never arrive. ``before`` is called with each message before it's
    carried out, and with None before the meter is asked to talk, so a test can press keys
    just there. ``written`` is every message."""

    def __init__(self, *, clock: Callable[[], float]) -> None:
        self._clock = clock
        self.inputs = {DCV: 1.23456, ACV: 0.5, OHM2: 1500.0, OHM4: 1500.0}
        self.inputs |= {DCA: 0.0123, ACA: 0.001}
        self.rear: dict[int, float] = {}
        self.front, self.cal_enabled, self.hz50 = True, False, False
        self.dac, self.mask, self.errors = 10, 0, 0  # a DAC value that's a line feed
        self.spoilt: set[tuple[int, int]] = set()
        self.loses: set[bytes] = set()
        self.before: Callable[[bytes | None], None] = lambda message: None
        self.written: list[bytes] = []
        self.remote = False
        self.calibration_reached = False
        # As it wakes up (SM 3-1)
        self.function, self.range, self.digits = DCV, 0, 5
        self.autorange = self.autozero = True
        self.trigger = 1
        self._was_front = True  # at the last measurement (OM 62)
        self._message = b""
        self._sending = b""  # what's left of the message that goes out
        self._waiting: bytes | None = None  # a finished reading that nobody has fetched
        self._ends: float | None = None  # when the measurement under way is finished
        self._start()

    def press(self, *codes: str) -> None:
        """Somebody presses LOCAL and then the keys that do what these codes do. T2 stands for
        SGL TRIG: one measurement, and then one for each pulse or press (SM 3-6)."""
        self._measure()
        self.remote = False
        for code in codes:
            self._set(code[0], code[1:])

    # Measuring

    def _start(self) -> None:
        self._ends = self._clock() + self._takes_s()

    def _input(self) -> float:
        """Nothing is connected at the rear if ``rear`` doesn't say so."""
        if self.front:
            return self.inputs[self.function]
        open_leads = float("inf") if self.function in (OHM2, OHM4) else 0.0
        return self.rear.get(self.function, open_leads)

    def _passes(self) -> list[int]:
        """The ranges that this measurement goes through, the last one its own."""
        (low, high), size = _RANGES[self.function], abs(self._input())
        ranges = [self.range]
        while self.autorange and size > _TOP * 10.0 ** (ranges[-1] - 5):
            if ranges[-1] == high:
                break
            ranges.append(ranges[-1] + 1)
        while self.autorange and size <= _DOWN * 10.0 ** (ranges[-1] - 5):
            if ranges[-1] == low:
                break
            ranges.append(ranges[-1] - 1)
        return ranges

    def _takes_s(self) -> float:
        ranges = self._passes()
        if self.function in (ACV, ACA):
            return 1 / _AC_RATES[self.digits] + _AC_RANGE_S * (len(ranges) - 1)
        one = 1 / _RATES[self.hz50, self.autozero][self.digits]
        return sum(one + _SETTLES_S.get(code, 0) for code in ranges)

    def _finish(self) -> bytes:
        ranges = self._passes()
        self.range = ranges[-1]
        self._was_front = self.front
        self.errors |= any((self.function, code) in self.spoilt for code in ranges)
        assert self._ends is not None
        self._ends = self._ends + self._takes_s() if self.trigger == 1 else None
        return self._text()

    def _text(self) -> bytes:
        """13 characters (SM 3-13), with a zero for each digit that isn't measured."""
        value, zeros = self._input(), 5 - self.digits
        if self.function in (ACV, ACA):
            value = abs(value)
        if abs(value) > _TOP * 10.0 ** (self.range - 5):
            number, exponent = "+9.99999", 9
        else:
            exponent = self.range // 3 * 3
            places = 5 - self.range + exponent
            number = f"{round(value / 10.0**exponent, places - zeros):+08.{places}f}"
        number = number[: len(number) - zeros] + "0" * zeros
        return f"{number}E{exponent:+d}\r\n".encode()

    def _measure(self) -> None:
        while self._ends is not None and self._ends <= self._clock():
            self._waiting = self._finish()

    # The bus

    def _check(self) -> None:
        assert not self.calibration_reached, "C, W or X reached the meter's calibration"

    def hear(self, data: bytes, end: bool) -> int:
        self._message += data
        if end:
            message, self._message = self._message, b""
            self.written.append(message)
            self.before(message)
            self._measure()
            self.remote = True
            self._carry_out(_NOTHING.sub(b"", bytes(byte & 0x7F for byte in message)))
        return 0

    def _carry_out(self, message: bytes) -> None:
        """One code after the other, as they come (OM 39). What's no code is left out, and the
        next character may begin one (OM 40)."""
        at = 0
        while at < len(message):
            code = _CODE.match(message, at)
            at = code.end() if code else at + 1
            if code is None or code[0] in self.loses:
                continue
            self.calibration_reached |= bool(code["never"])
            self._check()
            assert not code["other"], f"{code[0]!r} isn't simulated: nothing sends it"
            if code[0] == b"B":
                self._waiting, self._sending = None, self._status()
                self.errors = 0
            else:
                self._set(chr(code[0][0]), code[0][1:].decode())

    def _set(self, letter: str, value: str) -> None:
        """A setting drops a reading that waits or is on its way (SM 3-13), and a measurement
        begins anew with it. Only the internal trigger or T3 then starts one."""
        self._waiting, self._sending, self._ends = None, b"", None
        if letter == "R":
            self.autorange = value == "A"
            self.range = self.range if value == "A" else int(value)
        elif letter == "F":
            self.function = int(value)
        elif letter == "N":
            self.digits = int(value)
        elif letter == "Z":
            self.autozero = value == "1"
        else:
            self.trigger = int(value)
        low, high = _RANGES[self.function]
        self.range = min(max(self.range, low), high)  # OM 59, SM 3-5
        if self.trigger == 1 or (letter == "T" and self.trigger != 4):
            self._start()

    def _status(self) -> bytes:
        """The five bytes (OM 61 and 62)."""
        lowest = _RANGES[self.function][0]
        settings = self.function << 5 | self.range - lowest + 1 << 2 | 6 - self.digits
        switches = (
            (self.trigger == 1)
            | self.autorange << 1
            | self.autozero << 2
            | self.hz50 << 3
            | self._was_front << 4
            | self.cal_enabled << 5
            | (self.trigger == 2) << 6
        )
        return bytes((settings, switches, self.mask, self.errors, self.dac))

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        self._check()
        self.before(None)
        self._measure()
        after = 0.0
        if not self._sending:
            if self._waiting is None:
                if self._ends is None or self._ends - self._clock() > wait_s:
                    return None
                after = self._ends - self._clock()
                self._waiting = self._finish()
            self._sending, self._waiting = self._waiting, None
        data, self._sending = self._sending[:size], self._sending[size:]
        return after, data, not self._sending


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the meter at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    devices = {"inst0": says, link: Sim3478A(clock=clock)}
    return SimGateway(devices, clock=clock, sleep=sleep)
