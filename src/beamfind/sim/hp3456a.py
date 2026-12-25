"""A pretend HP 3456A behind a pretend network adapter, for readings alone.

The pages are those of its Operating and Service Manual (03456-90006), as printed. What
it assumes beyond them is in ``tests/sim/assumptions/hp3456a.txt``.
"""

from collections.abc import Callable

from beamfind.sim.vxi11 import SimAnswerer, SimGateway


class Sim3456A:
    """The meter at the end of its link. ``shows`` is what a measurement gives, as it goes
    out but for its end, and one takes ``takes_s``. ``running`` is the internal trigger,
    and without it the meter is in Hold (p. 3-8)."""

    def __init__(self, *, clock: Callable[[], float], takes_s: float = 0.4) -> None:
        self._clock = clock
        self.takes_s = takes_s
        self.shows = b"+1.234567E+0"
        self.running = True
        self.written: list[bytes] = []
        self._waiting: bytes | None = None  # finished, and nobody has read it
        self._ends = clock() + takes_s  # of the measurement under way

    def panel(self, *, shows: bytes | None = None, running: bool | None = None) -> None:
        """Somebody changes the input, or the trigger."""
        self._measure()
        if shows is not None:
            self.shows = shows
        if running is not None:
            self.running, self._ends = running, self._clock() + self.takes_s

    def _measure(self) -> None:
        now = self._clock()
        if self.running and self._ends <= now:
            if self._waiting is None:
                self._waiting = self.shows
            missed = int((now - self._ends) / self.takes_s)
            self._ends += (missed + 1) * self.takes_s

    def hear(self, data: bytes, end: bool) -> int:
        self.written.append(data)
        return 0

    def say(self, size: int, wait_s: float) -> tuple[float, bytes, bool] | None:
        self._measure()
        reading, after = self._waiting, 0.0
        if reading is None:
            after = self._ends - self._clock()
            if not self.running or after > wait_s:
                return None
            reading = self.shows
            self._ends += self.takes_s
        self._waiting = None
        return after, reading + b"\r\n", True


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
