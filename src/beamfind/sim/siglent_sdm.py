"""Siglent's SDM3045X, SDM3055, SDM3065X, SDM4055A and SDM4065A multimeters, simulated from
their guides alone.

Siglent took over the 34461A's commands, so it's that meter's simulator
(``sim/keysight34461a.py``) with what the SDM Series Programming Guide EN02A gives
otherwise, and the SDM4000A Remote Manual EN01A for the last two. Nobody has checked any of this on a bench. Where the guide is silent, the guess
is the one that's harder for a driver. ``SIM_ASSUMPTIONS`` is the list of them, in
``tests/sim/assumptions/siglent_sdm.txt``."""

import time
from collections.abc import Callable
from typing import Any, ClassVar

from beamfind.sim.keysight34461a import (
    _KEEPS,
    _SHARED,
    _SWITCH,
    OVERLOAD,
    SETTINGS,
    UNITS,
    Sim34461A,
    _group,
    _null,
    _shown,
)

_VOLTS = (0.2, 2.0, 20.0, 200.0, 1000.0)
_AMPS = (2e-4, 2e-3, 0.02, 0.2, 2.0)
_OHMS = (200.0, 2e3, 2e4, 2e5)
_FARADS = (2e-9, 2e-8, 2e-7, 2e-6, 2e-5, 2e-4)
_SPEEDS = (0.3, 1.0, 10.0)
# The ranges of volts, ohms, amps and farads, and the speeds, of each model.
_MODELS = {
    "SDM3045X": (
        (0.6, 6.0, 60.0, 600.0, 1000.0),
        (600.0, 6e3, 6e4, 6e5, 6e6, 6e7, 1e8),
        (6e-4, 6e-3, 0.06, 0.6, 6.0),
        (*_FARADS, 0.01),
        _SPEEDS,
    ),
    "SDM3055": (_VOLTS, (*_OHMS, 2e6, 1e7, 1e8), _AMPS, (*_FARADS, 0.01), _SPEEDS),
    "SDM3065X": (
        _VOLTS,
        (*_OHMS, 1e6, 1e7, 1e8),
        _AMPS,
        (*_FARADS, 2e-3, 0.02, 0.1),
        (0.005, 0.05, 0.5, 1.0, 10.0, 100.0),
    ),
    "SDM4055A": (
        _VOLTS,
        (*_OHMS, 2e6, 1e7, 1e8),
        (*_AMPS, 10.0),
        (*_FARADS, 0.01),
        (0.01, 1.0, 10.0),
    ),
    "SDM4065A": (
        _VOLTS,
        (*_OHMS, 1e6, 1e7, 1e8),
        (*_AMPS, 10.0),
        (*_FARADS, 2e-3, 0.02, 0.1),
        (0.001, 0.01, 0.1, 1.0, 10.0, 100.0),
    ),
}
_AT_60_HZ = {0.005: 0.006, 0.05: 0.06, 0.5: 0.6}
# What the 34461A has and the guide doesn't.
_NOT_HERE = ("FREQ:RANG:LOW", "VOLT:IMP:AUTO", "CURR:TERM", "CURR:AC:TERM")


def _settings(model: str) -> dict[str, tuple[Any, tuple]]:
    model = model.removesuffix("-SC")
    volts, ohms, amps, farads, speeds = _MODELS[model]
    ac, amps_ac = (*volts[:-1], 750.0), amps if model == "SDM4065A" else amps[2:]
    found = {k: v for k, v in SETTINGS.items() if k not in _NOT_HERE}
    found |= {
        **_group("VOLT", volts, 1000.0, speed=True),
        **_group("VOLT:AC", ac, volts[2], speed=False),
        **_group("RES", ohms, ohms[1], speed=True),
        **_group("FREQ:VOLT", ac, volts[2], speed=False),
        **_group("CURR", amps, amps[4], speed=True),
        **_group("CURR:AC", amps_ac, amps[4], speed=False),
        **_group("CAP", farads, 2e-6, speed=False),
        **_null("CAP"),
        **{f"{name}:NPLC": (10.0, speeds) for name in ("VOLT", "RES", "CURR")},
        "VOLT:IMP": ("10M", ("10M", "10G")),
        "CONT:THR:VAL": (50.0, (0.0, 2000.0)),
        "SYST:BEEP": (True, _SWITCH),
        "CALC:AVER": (False, _SWITCH),
        "CALC:SCAL:DBM:REF": (600.0, (50.0, 8000.0)),
        "TEMP:TRAN": ("KITS90", ("KITS90",)),
    }
    if len(speeds) == 3:  # the smaller of each series
        del found["VOLT:AC:BAND"], found["CURR:AC:BAND"], found["FREQ:APER"]
    else:
        found |= {f"{name}:AZ": (True, _SWITCH) for name in ("VOLT", "RES", "CURR")}
    if speeds is _SPEEDS:
        return found | {f"{name}:FILT": (False, _SWITCH) for name in ("VOLT", "CURR")}
    return found | {"FREQ:APER": (0.1, (0.001, 0.01, 0.1, 1.0))}


class SimSiglentSDM(Sim34461A):
    """``model`` is what it calls itself. ``threshold`` is the diode test's. ``scanning`` says
    whether the scanner card is on, and ``channel`` what it then measures. ``stored`` are
    the readings that an old firmware gives for ``READ?`` in place of a new one."""

    keeps: ClassVar = {k: v for k, v in _KEEPS.items() if k != "VOLT:RAT"} | {
        "PER": ("FREQ:VOLT", "FREQ"),
        "CAP": ("CAP", "CAP"),
    }
    shared: ClassVar = _SHARED | {"PER:NULL": "FREQ:NULL"}
    units: ClassVar = UNITS | {"CAP": "F"}

    def __init__(
        self,
        model: str = "SDM3055",
        *,
        clock: Callable[[], float] = time.monotonic,
        serial: str = "1234567",
    ) -> None:
        self.settings = _settings(model)
        super().__init__(clock, serial)
        self.identity = f"Siglent Technologies,{model},{serial},1.01.01.25"
        self.card, self.newer = model.endswith("-SC"), model.startswith("SDM40")
        self.hertz, self.threshold = 50, 2.0
        self.scanning, self.channel = False, 0.0
        self.stored: list[float] = []

    def _error(self, code: int, words: str) -> None:
        """It says nothing of an error, and no question asks for one."""

    def _set(self, header: str, argument: str, text: str) -> None:
        if self.newer or header != "SYST:LOC":
            super()._set(header, argument, text)

    def _answer(self, header: str, text: str) -> tuple[str, float]:
        if header in ("SYST:ERR", "SYST:LFR", "ROUT:TERM"):
            raise self._refuse(-113, "Undefined header")
        if header == "CONF":
            group = self.keeps[self.function][0]
            reach = f" {_shown(self.values[f'{group}:RANG'])}" if group else ""
            return f'"{self.function}{reach}"', 0
        if self.card and header in ("ROUT", "ROUT:SCAN"):  # ROUT:STAT without its STAT
            return "ON" if self.scanning or header == "ROUT" else "OFF", 0
        reply, wait = super()._answer(header, text)
        if header.endswith(":NPLC") and self.hertz == 60:
            cycles = self.values[header]
            reply = _shown(_AT_60_HZ.get(cycles, cycles))
        return reply, wait

    def _delay(self) -> float:
        group = self.keeps[self.function][0]
        return self.values[f"{group}:RANG"] * 1e-6 if group else 0.0

    def _measure(self) -> float:
        most = {"DIOD": self.threshold, "CONT": 2000.0}.get(self.function)
        if most is None:
            return super()._measure()
        self.pulses += 1
        value = self.signal[self.function]
        return OVERLOAD if value > most else value

    def _read(self, text: str) -> tuple[str, float]:
        if self.stored:
            old, self.stored = self.stored, []
            return ",".join(map(_shown, old)), 0
        reply = super()._read(text)
        return (_shown(self.channel), 0) if self.scanning else reply
