"""Keithley's 2000 multimeter on a GPIB bus or a serial line, simulated from its manual alone.

The manual is the User's Manual (2000-900-01 Rev. F). Nobody has checked any of this on a
bench. ``SIM_ASSUMPTIONS`` (``tests/sim/assumptions/keithley2000.txt``) says what is the
manual's and what's a guess. ``Sim2000`` takes its link, its errors and its settings from the
simulated 34401A. Unlike that one it measures by itself all the time, and so a reading may
be older than the question for it.

``moved`` is each command that could work a relay of the scanner card."""

import math
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from beamfind.sim.hp34401a import Sim34401A, SimLine34401A
from beamfind.sim.keysight34461a import OVERLOAD, _shown
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.transports.serial import LineSettings

IDENTITY = "KEITHLEY INSTRUMENTS INC.,MODEL 2000,1234567,B15  /A02  "
_VOLTS = (0.1, 1.0, 10.0, 100.0, 1000.0)
_AC_VOLTS = (*_VOLTS[:4], 750.0)
_OHMS = tuple(10.0**n for n in range(2, 9))
_SWITCH = (False, True)
_ANY = (-1e9, 1e9)
_BANDS = (3.0, 30.0, 300.0)
_AC_S = {3.0: 2.0, 30.0: 0.7, 300.0: 0.45}  # one measurement (p. A-4)
_ENOUGH = 300  # measurements, to know the latest one


def _group(name: str, ranges: tuple[float, ...] = (), *, filtered: bool = True) -> dict:
    """As it leaves the factory (pp. 2-13 to 2-15)."""
    group: dict[str, tuple[Any, tuple]] = {
        "REF": (0.0, _ANY),
        "REF:STAT": (False, _SWITCH),
    }
    if ranges:
        group |= {"RANG": (ranges[-1], ranges), "RANG:AUTO": (True, _SWITCH)}
    if filtered:
        group |= {
            "NPLC": (1.0, (0.01, 10.0)),
            "AVER:STAT": (True, _SWITCH),
            "AVER:TCON": ("MOV", ("MOV", "REP")),
            "AVER:COUN": (10, (1, 100)),
        }
    else:
        group |= {"THR:VOLT:RANG": (10.0, _AC_VOLTS), "APER": (1.0, (0.01, 1.0))}
    return {f"{name}:{key}": value for key, value in group.items()}


def _volts(name: str) -> dict:
    return {
        f"UNIT:VOLT:{name}": ("V", ("V", "DB", "DBM")),
        f"UNIT:VOLT:{name}:DB:REF": (1.0, (1e-7, 1000.0)),
        f"UNIT:VOLT:{name}:DBM:IMP": (75, (1, 9999)),
    }


# Each setting by the short form of the manual's header: its value from the factory, and
# what it takes: these values, or for a pair of numbers anything between them.
SETTINGS: dict[str, tuple[Any, tuple]] = {
    **_group("VOLT:DC", _VOLTS),
    **_group("VOLT:AC", _AC_VOLTS),
    **_group("RES", _OHMS),
    **_group("FRES", _OHMS),
    **_group("TEMP"),
    **_group("FREQ", filtered=False),
    **_group("PER", filtered=False),
    **_group("CURR:DC", (0.01, 0.1, 1.0, 3.0)),
    **_group("CURR:AC", (1.0, 3.0)),
    **_volts("DC"),
    **_volts("AC"),
    "VOLT:AC:DET:BAND": (30.0, _BANDS),
    "CURR:AC:DET:BAND": (30.0, _BANDS),
    "UNIT:TEMP": ("C", ("C", "F", "K")),
    "TEMP:TCO:TYPE": ("J", ("J", "K", "T")),
    "DIOD:CURR:RANG": (1e-3, (1e-5, 1e-4, 1e-3)),
    "CONT:THR": (10.0, (1.0, 1000.0)),
    "HOLD:STAT": (False, _SWITCH),
    "CALC:STAT": (False, _SWITCH),
    "CALC:FORM": ("PERC", ("NONE", "MXB", "PERC")),
    "INIT:CONT": (True, _SWITCH),
    "TRIG:SOUR": ("IMM", ("IMM", "EXT", "TIM", "MAN", "BUS")),
    "TRIG:COUN": (OVERLOAD, (1.0, OVERLOAD)),
    "TRIG:DEL": (0.0, (0.0, 999999.999)),
    "TRIG:DEL:AUTO": (True, _SWITCH),
    "SAMP:COUN": (1, (1, 1024)),
    "SYST:BEEP:STAT": (True, _SWITCH),
    "SYST:AZER:STAT": (True, _SWITCH),
    "FORM:ELEM": ("READ", ("READ", "READ,UNIT", "READ,CHAN,UNIT")),
}
UNITS = {
    "VOLT:DC": "VDC",
    "VOLT:AC": "VAC",
    "CURR:DC": "ADC",
    "CURR:AC": "AAC",
    "RES": "OHM",
    "FRES": "OHM4W",
    "FREQ": "HZ",
    "TEMP": "C",
    "CONT": "OHM",
    "DIOD": "VDC",
    "PER": "S",
}


class _Inputs(dict[str, float]):
    """What the terminals give in each function. The meter measures up to now before one
    changes."""

    def __init__(self, sim: Sim2000, start: dict[str, float]) -> None:
        super().__init__(start)
        self._sim = sim

    def __setitem__(self, name: str, value: float) -> None:
        self._sim.run()
        super().__setitem__(name, value)


class Sim2000(Sim34401A):
    """``card`` says whether it has a scanner card, ``closed`` which channels of it are, and
    ``scan`` what ``LSELect`` is at. ``fresh_known`` says whether it takes ``DATA:FRESh?``."""

    settings, functions, errors_kept = SETTINGS, tuple(UNITS), 10

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(clock)
        self.identity = IDENTITY
        self.running, self.unread = False, "gone"
        self.signal = _Inputs(self, self.signal)
        self.card, self.scan, self.fresh_known = False, "NONE", True
        self.closed: set[int] = set()
        self.moved: list[str] = []
        self.latest: float | None = None
        self._new = False  # whether nobody has asked for the latest yet
        self._stack: deque[float] = deque()
        self._begin()

    def panel(self, **values: Any) -> None:
        self.run()
        super().panel(**values)
        self._begin()

    # Measuring by itself

    def _begin(self) -> None:
        """Start over, as after another function, range or filter."""
        self._stack.clear()
        self.latest, self._new = None, False
        values = self.values
        runs = values["INIT:CONT"] and values["TRIG:SOUR"] == "IMM"
        self._began = self.clock() if runs and not values["HOLD:STAT"] else math.inf
        self._under_way = self._measure()

    def run(self, until: float | None = None) -> None:
        """Measure up to now. ``until`` may be later."""
        until = self.clock() if until is None else until
        self._began = max(self._began, until - _ENOUGH * self._takes())
        while self._began + self._takes() <= until:
            self._finish()

    def _finish(self) -> None:
        """One measurement of what was there as it began, and the next begins."""
        self._began += self._takes()
        self._stack.append(self._under_way)
        self._under_way = self._measure()
        on, kind, count = (
            self.values.get(f"{self.function}:AVER:{key}")
            for key in ("STAT", "TCON", "COUN")
        )
        count = count if on else 1
        while len(self._stack) > count:
            self._stack.popleft()
        if on and kind == "REP" and len(self._stack) < count:
            return
        mean = sum(self._stack) / len(self._stack)
        self.latest, self._new = min(mean, OVERLOAD), True
        if max(self._stack) >= OVERLOAD:
            self.latest = OVERLOAD
        if kind == "REP":
            self._stack.clear()

    def _takes(self) -> float:
        """The time of one measurement (pp. 3-7, 3-9 and A-4)."""
        function, values = self.function, self.values
        if function.endswith(":AC"):
            return _AC_S[values.get(f"{function}:DET:BAND", 30.0)]
        if function in ("FREQ", "PER"):
            return values[f"{function}:APER"] + 0.1
        cycles = values.get(f"{function}:NPLC", 0.1 if function == "CONT" else 1.0)
        own = 0.25 if values.get(f"{function}:RANG", 0) > 1e6 else 0.005
        delay = own if values["TRIG:DEL:AUTO"] else values["TRIG:DEL"]
        return cycles / 50 * (2 if values["SYST:AZER:STAT"] else 1) + delay

    def _measure(self) -> float:
        """What's at the input now, or an overflow (pp. 3-3 and A-2)."""
        function, values = self.function, self.values
        value = self.signal[function]
        if self.current and self.rear:  # the AMPS jack is at the front (p. 2-22)
            value = 0.0
        most = {"CONT": 1200.0, "DIOD": 10.0}.get(function, math.inf)
        if function == "DIOD" and values["DIOD:CURR:RANG"] == 1e-3:
            most = 3.0
        ranges = self.settings.get(f"{function}:RANG", (0, ()))[1]
        if ranges:
            reach = {r: r * 1.2 for r in ranges}
            if not function.endswith("RES"):
                reach[ranges[-1]] = ranges[-1]
            if values[f"{function}:RANG:AUTO"]:
                fits = (r for r in ranges if abs(value) <= reach[r])
                values[f"{function}:RANG"] = next(fits, ranges[-1])
            most = reach[values[f"{function}:RANG"]]
        return OVERLOAD if abs(value) > most else value

    def _given(self) -> str:
        """The latest reading with rel, dB or dBm, and what FORMat adds."""
        function, values, value = self.function, self.values, self.latest
        assert value is not None
        if value >= OVERLOAD:
            return "+9.9E37"  # with no unit (p. 5-28)
        if values.get(f"{function}:REF:STAT"):
            value -= values[f"{function}:REF"]
        unit = values.get(f"UNIT:{function}", "V")
        if unit == "DB":
            value = 20 * math.log10(
                max(abs(value), 1e-9) / values[f"UNIT:{function}:DB:REF"]
            )
        elif unit == "DBM":
            watts = max(value**2, 1e-18) / values[f"UNIT:{function}:DBM:IMP"]
            value = 10 * math.log10(watts / 1e-3)
        text, adds = _shown(float(value)), values["FORM:ELEM"]
        text += UNITS[function] if "UNIT" in adds else ""
        return text + (",0INTCHAN" if "CHAN" in adds else "")

    # The commands

    def _select(self, function: str) -> None:
        other = function != self.function and "FRES" in (function, self.function)
        if self.closed and other:  # a channel's partner is for 4-wire ohms alone
            self.moved.append(f"FUNC {function}")
        self.function = function

    def _set(self, header: str, argument: str, text: str) -> None:
        self.run()
        if header.startswith(("ROUT:", "ABOR", "*")) or header == "INIT":
            self.moved.append(text)
            return
        if self.scan != "NONE" and header == "INIT:CONT":
            self.moved.append(text)
        super()._set(header, argument, text)
        if not header.startswith(("UNIT", "SYST", "CALC", "CONT")):
            self._begin()

    def _answer(self, header: str, text: str) -> str:
        now = self._now()
        self.run(now)
        if header == "DATA:FRES" and self.fresh_known:
            while not self._new:
                if self._began == math.inf:  # it waits, until another question comes
                    self.late[header] = math.inf
                    return ""
                now = self._began + self._takes()
                self._finish()
            self._busy_until, self._new = now, False
            return self._given()
        if header in ("DATA", "FETC", "READ"):
            if header == "READ":
                self._error(-213, "Init ignored")
            if self.latest is None:
                raise self._refuse(-230, "Data corrupt or stale")
            return self._given()
        fixed = {
            "*IDN": self.identity,
            "*OPT": "200X-SCAN" if self.card else "0",
            "SYST:VERS": "1991.0",
            "SYST:FRSW": str(int(not self.rear)),
            "FUNC": f'"{self.function}"',
            "ROUT:SCAN:LSEL": self.scan,
        }
        if header == "SYST:ERR":
            return self.errors.popleft() if self.errors else "0, No error"
        if header.startswith("ROUT:") and header.endswith("CLOS:STAT"):
            if not self.card:
                raise self._refuse(-241, "Hardware missing")
            return f"(@{','.join(str(n) for n in sorted(self.closed))})"
        if header not in fixed and header not in self.settings:
            raise self._refuse(-113, "Undefined header")
        return fixed.get(header) or _shown(self.values[header])


class SimLine2000(Sim2000, SimLine34401A):
    """The same on RS-232, where the panel stays in use. It acts on a line at its CR, and
    loses none after a setting: it has an input queue (p. 4-7)."""

    ends = "\n"
    hears_at, after_setting_s = b"\r", 0.0

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        line_settings: LineSettings | None = None,
    ) -> None:
        super().__init__(clock)
        self.line_settings = line_settings

    def _handle(self, text: str) -> None:
        Sim34401A._handle(self, text)


def sim_adapter(
    link: str,
    serial: str,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> SimGateway:
    """An adapter with this serial number, and the meter at ``link``."""
    says = SimAnswerer({b"*IDN?\n": f"ACME,GPIB adapter,{serial},1.0\n".encode()})
    return SimGateway(
        {"inst0": says, link: Sim2000(clock=clock)}, clock=clock, sleep=sleep
    )
