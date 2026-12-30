"""Rigol's MHO900 oscilloscopes and the MHO98 over USBTMC, simulated from Rigol's guides and
from what owners have published. None has been on the bench.

It's the DHO800's simulator (``sim/rigol_dho800.py``) with other ranges, inputs that can be
at 50 ohms and a generator with two outputs. ``SIM_ASSUMPTIONS`` is in
``tests/sim/assumptions/rigol_mho900.txt``."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from math import inf
from typing import Any, ClassVar

import numpy as np

from beamfind.sim._scope_records import words
from beamfind.sim.rigol_dho800 import _COMMANDS as _DHO800
from beamfind.sim.rigol_dho800 import (
    CHANNELS,
    Channel,
    Record,
    Settings,
    SimRigolDHO800,
    _header,
    _Refused,
)
from beamfind.sim.rigol_dho800 import Answers as DHOAnswers

DEPTHS = {"1000": 1000, "10000": 10_000, "100000": 100_000, "1M": 1_000_000}
DEPTHS |= {f"{n}M": n * 1_000_000 for n in (10, 25, 50, 100, 125, 200, 250, 500)}
LONGEST = {1: 100_000_000, 2: 50_000_000, 4: 25_000_000}  # without the option, p. 18
FASTEST = 4e9  # samples a second with one channel on, an owner


@dataclass
class Answers(DHOAnswers):
    """The DHO800's questions, and ``mixes``: with the trigger on a channel that's off, each
    one above it gives the samples of the one before it, as an owner found."""

    mixes: bool = True


@dataclass(frozen=True)
class MHOChannel(Channel):
    impedance: str = "OMEG"

    @property
    def scales(self) -> tuple[float, float]:
        """P. 87."""
        low, high = (2e-4, 1) if self.impedance == "FIFT" else (1e-3, 10)
        return low * self.probe, high * self.probe

    @property
    def most_offset(self) -> float:
        """P. 84."""
        volts = self.scale / self.probe
        ranges = ((0.065, 1), (0.274, 10), (2.79, 20), (inf, 100))
        if self.impedance == "FIFT":
            ranges = ((0.136, 1), (inf, 4))
        return next(most for up_to, most in ranges if volts <= up_to) * self.probe


@dataclass(frozen=True)
class MHOSettings(Settings):
    fastest = FASTEST
    longest = LONGEST
    channels: tuple[Channel, ...] = (
        *(MHOChannel(on=True), MHOChannel(), MHOChannel(), MHOChannel()),
    )


class MHO98Settings(MHOSettings):
    """It has the long memory as standard (MHO98 PG p. 18)."""

    longest = {n: 5 * most for n, most in LONGEST.items()}  # noqa: RUF012


class MHORecord(Record):
    """An owner's overdriven input read 65495, a little below the last code."""

    ends = 48, 65488


_TYPES = "EDGE PULSe SLOPe VIDeo PATTern DURation TIMeout RUNT WINDow DELay SETup NEDGe"
_MINE = tuple(
    (_header(pattern), ("_s_setting", name, names), ("_q_setting", name))
    for pattern, name, names in (
        (":ACQuire:TYPE", "type", words("NORMal PEAK AVERages HRESolution")),
        (":TRIGger:MODE", "trigger_type", words(_TYPES + " RS232 IIC SPI CAN LIN IIS")),
        (
            ":TRIGger:EDGE:SOURce",
            "source",
            words("CHANnel1 CHANnel2 CHANnel3 CHANnel4"),
        ),
        (":CHANnel<n>:BWLimit", "bandwidth", words("20M 250M OFF")),
        (":CHANnel<n>:IMPedance", "impedance", words("OMEG FIFTy")),
    )
) + (
    (
        _header(":ACQuire:MDEPth"),
        ("_s_setting", "depth", DEPTHS | {"AUTO": None}),
        ("_q_depth",),
    ),
)


class SimRigolMHO900(SimRigolDHO800):
    """``generator`` is the option for the generator. See ``SimRigolDHO800`` for the rest."""

    family = "MHO900"
    mains = "none"
    models: ClassVar[Mapping[str, int]] = dict.fromkeys(
        ("MHO934", "MHO954", "MHO984", "MHO98"), 4
    )
    commands = (*_MINE, *_DHO800)
    fastest_s = 5e-10
    generator_outputs = (1, 2)
    generator_command = re.compile(
        _header(":SOURce<n>:OUTPut:STATe").pattern.replace(r"\d*", "[12]")
    )
    factory = MHOSettings
    acquisition = MHORecord

    def __init__(
        self,
        model: str = "MHO984",
        *,
        generator: bool = True,
        firmware: str = "00.01.00",
        answers: Answers | None = None,
        **how: Any,
    ) -> None:
        self._generator = generator
        if model == "MHO98":
            self.factory = MHO98Settings
        super().__init__(model, firmware=firmware, answers=answers or Answers(), **how)

    @property
    def has_generator(self) -> bool:
        return self._generator

    def _assign(self, name: str, value: Any, channel: str | None = None) -> None:
        if name == "probe":  # any of one's own, p. 88
            if not 0.001 <= float(value) <= 50_000:
                raise _Refused(-222)
            self._change(name, float(value), channel)
            return
        super()._assign(name, value, channel)

    def _shown(self, record: Record, name: str, points: np.ndarray) -> np.ndarray:
        now = record.settings
        source, off = now.source, not now.channel(now.source).on
        if self.answers.mixes and off and source < name:
            there = [ch for ch in CHANNELS if ch in now.names or ch == source]
            name = there[there.index(name) - 1]
        return super()._shown(record, name, points)
