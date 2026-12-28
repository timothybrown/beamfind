"""The Tektronix AFG3021B generator, simulated from its manuals.

It's the AFG2021's simulator (``sim/tek_afg.py``) with what the manuals give differently:
the ranges, the name and how a reply spells edit memory. ``SIM_ASSUMPTIONS`` is in
``tests/sim/assumptions/tek_afg3000.txt``. Nobody has checked any of it on a bench."""

import copy
import math
from collections.abc import Callable
from decimal import Decimal
from typing import ClassVar, Literal

from beamfind.sim.tek_afg import (
    PULSE_LEAD,
    PULSE_PERIOD,
    PULSE_TRAIL,
    PULSE_WIDTH,
    USER_SLOTS,
    SimTekAFG,
    _Setting,
    _Unit,
)

STORED = {"EMEM", *USER_SLOTS}
MAX_FREQ = {
    **dict.fromkeys(("SIN", "PRN", "DC"), 25e6),
    **dict.fromkeys(("SQU", "PULS", *STORED), 12.5e6),
}
SWEEP_TIMES = {"SWEep:TIME": 10e-3, "SWEep:HTIMe": 0.0, "SWEep:RTIMe": 1e-3}


class SimAFG3021B(SimTekAFG):
    """``recovers_by`` is what puts the link in step again after a query that got no
    reply: a USBTMC clear or nothing. ``lock_reads`` is how the panel's lock answers,
    unlocked and locked."""

    name = "TEKTRONIX,AFG3021B"
    phase_max = math.pi
    edit_memory = "EMEM1"
    ranges: ClassVar = {
        PULSE_PERIOD: (80e-9, 1000),
        PULSE_WIDTH: (16e-9, 999.99),
        PULSE_LEAD: (18e-9, 625),
        PULSE_TRAIL: (18e-9, 625),
        "FM[:DEViation]": (0, 12.5e6),
        "FSKey[:FREQuency]": (1e-6, 25e6),
        "FSKey:INTernal:RATE": (2e-3, 1e6),
    }

    def __init__(
        self, clock: Callable[[], float], serial: str = "1234567", firmware: str = "2.0"
    ) -> None:
        super().__init__(clock=clock, serial=serial, firmware=firmware)
        self.recovers_by: Literal["clear", "nothing"] = "clear"
        self.lock_reads = "0", "1"

    def clear(self) -> None:
        with self._lock:
            super().clear()
            if self.recovers_by == "clear":
                self._requests.clear()
                self._endpoint.clear()
                self._reply = None

    def _q_klock(self, unit: _Unit) -> str:
        return self.lock_reads[int(super()._q_klock(unit))]

    def _max_frequency(self, shape: str) -> float:
        top = MAX_FREQ.get(shape, 250e3)
        halved = self.setup.mode == "BURST" and shape in {"SIN", *STORED}
        return top / 2 if halved else top

    def _min_frequency(self, shape: str) -> float:
        return 1e-3 if shape in {"PULS", *STORED} else 1e-6

    def _sweep_top(self) -> float:
        return MAX_FREQ.get(self.setup.shape, 250e3)

    def _switch_mode(self, unit: _Unit, mode: str, on: bool) -> None:
        before = self.setup.mode
        super()._switch_mode(unit, mode, on)
        if self.setup.frequency > self._max_frequency(self.setup.shape):
            self.setup.mode = before
            raise unit.refuse(-221)

    def _pulse_bounds(self, setting: _Setting) -> tuple[float, float]:
        low, high = super()._pulse_bounds(setting)
        if setting.pattern in (PULSE_LEAD, PULSE_TRAIL):
            period = self._pulse_value(PULSE_PERIOD)
            high = min(high, float(Decimal("0.625") * period))
        return low, high

    def _s_other(self, unit: _Unit) -> None:
        before = copy.copy(self.setup.other)
        super()._s_other(unit)
        given = (self.setup.other.get(k, v) for k, v in SWEEP_TIMES.items())
        if sum(given) > 300:
            self.setup.other = before
            raise unit.refuse(-222)
