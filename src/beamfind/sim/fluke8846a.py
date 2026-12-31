"""Fluke's 8846A, simulated from its manuals alone, as the 34401A with what differs.

``SIM_ASSUMPTIONS`` (``tests/sim/assumptions/fluke8846a.txt``) says what is the manuals' and
what's a guess.
"""

import time
from collections.abc import Callable
from typing import Any, ClassVar

from beamfind.sim.hp34401a import (
    _SWITCH,
    FUNCTIONS,
    SETTINGS,
    Sim34401A,
    SimLine34401A,
)
from beamfind.sim.keysight34461a import _group
from beamfind.transports.serial import LineSettings

_VOLTS = (0.1, 1.0, 10.0, 100.0, 1000.0)
_OHMS = tuple(10.0**n for n in range(1, 10))
_AMPS = (1e-4, 1e-3, 0.01, 0.1, 0.4, 1.0, 3.0, 10.0)
_KMATH = "CALC:KMAT:"


class Sim8846A(Sim34401A):
    """``lead`` is the amps jack that the circuit is on: on the other one the meter finds
    nothing. ``second`` is whether the second display is on, which keeps the function as it
    is."""

    settings: ClassVar[dict[str, tuple[Any, tuple]]] = SETTINGS | {
        **_group("VOLT:AC", _VOLTS, 10.0, speed=False),
        **_group("FREQ:VOLT", _VOLTS, 10.0, speed=False),
        **_group("PER:VOLT", _VOLTS, 10.0, speed=False),
        **_group("RES", _OHMS, 1000.0, speed=True),
        **_group("FRES", _OHMS, 1000.0, speed=True),
        **_group("CAP", (1e-9, 1e-6, 1e-3), 1e-6, speed=False),
        **_group("CURR:DC", _AMPS, 0.1, speed=True),
        **_group("CURR:AC", _AMPS, 0.1, speed=False),
        f"{_KMATH}STAT": (False, _SWITCH),
        f"{_KMATH}MMF": (1.0, (-1000.0, 1000.0)),
        f"{_KMATH}MBF": (0.0, (-1000.0, 1000.0)),
        "UNIT:TEMP": ("C", ("C", "F", "K")),
    }
    functions = (*FUNCTIONS, "CAP", "TEMP:RTD", "TEMP:FRTD")
    errors_kept = 16
    tops: ClassVar[dict[str, float]] = Sim34401A.tops | {"DIOD": 5.0}
    lead, second = "400mA", False

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *more: Any,
        serial: str = "1234567",
        model: str = "8846A",
    ) -> None:
        super().__init__(clock, *more)
        maker = "TEKTRONIX" if model.startswith("DMM") else "FLUKE"
        self.identity = f"{maker},{model},{serial},08/02/10-11:53"

    def _select(self, function: str) -> None:
        """Math stays on where the new function allows it (p. 51)."""
        if self.second and function != self.function:
            raise self._refuse(223, "Function/2nd func mismatch")
        self.function = function
        if function in ("CONT", "DIOD"):
            self.values["CALC:STAT"] = False

    def _store(self, header: str, argument: str) -> None:
        """A fixed range leaves the automatic one on: the manual doesn't say."""
        auto = f"{header}:AUTO" if header.endswith("RANG") else ""
        before = self.values.get(auto)
        super()._store(header, argument)
        if before is not None:
            self.values[auto] = before

    def _measure(self) -> float:
        kept = self.signal[self.function]
        jack = "400mA" if self.values.get(f"{self.function}:RANG", 0) <= 0.4 else "10A"
        if self.current and not self.values[f"{self.function}:RANG:AUTO"]:
            self.signal[self.function] = kept if jack == self.lead else 0.0
        value = kept if "TEMP" in self.function else super()._measure()
        self.signal[self.function] = kept
        if self.values[f"{_KMATH}STAT"]:
            value = value * self.values[f"{_KMATH}MMF"] + self.values[f"{_KMATH}MBF"]
        return value


class SimLine8846A(Sim8846A, SimLine34401A):
    """The same on RS-232."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        line_settings: LineSettings | None = None,
        **who: str,
    ) -> None:
        super().__init__(clock, line_settings, **who)
