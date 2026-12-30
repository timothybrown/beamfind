"""Rigol's MSO5000 oscilloscopes over USBTMC, simulated from Rigol's guides and from what
owners have published. None has been on the bench.

It's the DHO800's simulator (``sim/rigol_dho800.py``) with this family's commands, points of
one byte, a BMP for a picture and a generator with two outputs. ``SIM_ASSUMPTIONS`` is in
``tests/sim/assumptions/rigol_mso5000.txt``."""

import re
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from math import inf
from typing import Any, ClassVar

from beamfind.sim._scope_records import Acquisition, words
from beamfind.sim.rigol_dho800 import _COMMANDS as _DHO800
from beamfind.sim.rigol_dho800 import (
    SCREEN,
    Channel,
    Settings,
    SimRigolDHO800,
    _header,
    _Refused,
)
from beamfind.sim.rigol_dho800 import Answers as DHOAnswers

MODELS = {f"MSO{n}": n % 10 for n in (5072, 5074, 5102, 5104, 5204, 5354)}
FASTEST_S = {"MSO5204": 2e-9, "MSO5354": 1e-9}  # a division, p. 2-173
BANDS = {"MSO5204": "20M 100M OFF", "MSO5354": "20M 100M 200M OFF"}  # p. 2-46
LEVELS = 25  # codes a division, p. 2-248
DEPTHS = {"1K": 1000, "10K": 10_000, "100K": 100_000, "1M": 1_000_000}
DEPTHS |= {f"{n}M": n * 1_000_000 for n in (10, 25, 50, 100, 200)}
LONGEST = {1: 200_000_000, 2: 100_000_000, 4: 50_000_000}  # by the channels on, p. 2-4
FASTEST = 8e9  # samples a second with one channel on, data sheet


@dataclass
class Answers(DHOAnswers):
    """The DHO800's questions, and these. All are as owners found them.

    - ``hidden``: a channel that's off ``ignores`` its scale and offset, or ``takes`` them.
    - ``stopped``: a stopped scope does so with its depth and acquisition mode.
    """

    breaks_over: float = 4096
    clear_loses: bool = False
    hidden: str = "ignores"
    stopped: str = "ignores"


@dataclass(frozen=True)
class MSOChannel(Channel):
    """``gain`` is how much the scale that it really has differs from the one it shows."""

    middle: int = 128
    gain: float = 1.0

    @property
    def most_offset(self) -> float:
        volts = self.scale / self.probe
        ranges = ((0.0505, 1), (0.2625, 30), (inf, 100))
        return next(most for up_to, most in ranges if volts <= up_to) * self.probe

    def numbers(self, own: bool) -> tuple[float, int, int]:
        step = self.scale * self.gain / LEVELS
        return step, round(self.offset / step), self.middle


@dataclass(frozen=True)
class MSOSettings(Settings):
    channels: tuple[Channel, ...] = (
        *(MSOChannel(on=True), MSOChannel(), MSOChannel(), MSOChannel()),
    )

    @property
    def rolls(self) -> bool:
        return self.time_mode == "ROLL"

    @property
    def share(self) -> int:
        """CH1 and CH2 share one half, and CH3 and CH4 the other (UG p. 4-8)."""
        pairs = {"CHAN1", "CHAN2"}, {"CHAN3", "CHAN4"}
        return 4 if any(pair <= {*self.names} for pair in pairs) else super().share

    @property
    def most(self) -> int:
        return min(self.depth or inf, LONGEST[self.share])

    @property
    def points(self) -> int:
        fastest = FASTEST / self.share * self.divisions * self.time_scale
        return min(self.most, round(fastest))


_NOT_HERE = (":TIMEBASE:XY:ENABLE", ":TIMEBASE:ROLL", ":TRIGGER:POSITION")
_TYPES = "EDGE PULSe SLOPe VIDeo PATTern DURation TIMeout RUNT WINDow DELay SETup NEDGe"
_MINE = tuple(
    (pattern, ("_s_setting", name, names), ("_q_setting", name))
    for pattern, name, names in (
        (":TIMebase:MODE", "time_mode", words("MAIN XY ROLL")),
        (":ACQuire:TYPE", "type", words("NORMal PEAK AVERages HRESolution")),
        (":TRIGger:MODE", "trigger_type", words(_TYPES + " RS232 IIC SPI CAN LIN IIS")),
        (
            ":TRIGger:EDGE:SOURce",
            "source",
            words("CHANnel1 CHANnel2 CHANnel3 CHANnel4 ACLine"),
        ),
        (":CHANnel<n>:BWLimit", "bandwidth", words("20M 100M 200M OFF")),
    )
) + (
    (":ACQuire:MDEPth", ("_s_setting", "depth", DEPTHS | {"AUTO": None}), ("_q_depth",)),
    (":SYSTem:RAMount", None, ("_q_channels",)),
)  # fmt: skip
_COMMANDS = tuple((_header(pattern), *how) for pattern, *how in _MINE) + tuple(
    row for row in _DHO800 if not any(row[0].fullmatch(name) for name in _NOT_HERE)
)


class SimRigolMSO5000(SimRigolDHO800):
    """``generator`` and ``four`` are the options for the generator and for channels 3 and 4
    of a two-channel model. See ``SimRigolDHO800`` for the rest."""

    family = "MSO5000"
    mains = "ACL"  # which has a sine of 50 Hz on it here
    commands = _COMMANDS
    probes = tuple(float(f"{s}e{p}") for p in range(-4, 5) for s in (1, 2, 5))
    points_as = "BYTE"
    slowest_s = 1000
    longest: ClassVar[Mapping[int, int]] = LONGEST
    generator_outputs = (1, 2)
    generator_command = re.compile(
        _header(":SOURce<n>:OUTPut[:STATe]").pattern.replace(r"\d*", "[12]")
    )
    bode_command = _header(":BODeplot:ENABle")
    factory = MSOSettings
    acquisition = Acquisition

    def __init__(
        self,
        model: str = "MSO5074",
        *,
        generator: bool = True,
        four: bool = False,
        firmware: str = "00.01.03",
        answers: Answers | None = None,
        **how: Any,
    ) -> None:
        self.models = MODELS | ({model: 4} if four else {})
        self.fastest_s, self._generator = FASTEST_S.get(model, 5e-9), generator
        super().__init__(model, firmware=firmware, answers=answers or Answers(), **how)

    @property
    def has_generator(self) -> bool:
        return self._generator

    def _assign(self, name: str, value: Any, channel: str | None = None) -> None:
        now, how = self.settings, self.answers
        hidden = channel and not now.channel(channel).on and name in ("scale", "offset")
        if hidden and how.hidden == "ignores":
            return
        if name in ("depth", "type") and not self.running and how.stopped == "ignores":
            return
        if (
            name == "bandwidth"
            and value not in BANDS.get(self.model, "20M OFF").split()
        ):
            raise _Refused(-224)
        super()._assign(name, value, channel)

    def _q_channels(self, args: list[str]) -> str:
        self._none(args)
        return str(len(self.channels))

    def _q_depth(self, args: list[str]) -> str:
        self._none(args)
        return f"{self.settings.most:.4E}"

    def _q_screen(self, args: list[str]) -> bytes:
        """24 bits a point, the lowest line first, which is what makes 1.8 MB (an owner)."""
        self._none(args)
        wide, high = SCREEN
        size = 3 * wide * high
        about = struct.pack("<IiiHHIIiiII", 40, wide, high, 1, 24, 0, size, 0, 0, 0, 0)
        head = b"BM" + struct.pack("<IHHI", 54 + size, 0, 0, 54) + about
        blue, red = b"\xff\x00\x00" * wide, b"\x00\x00\xff" * wide
        return self._block(head + blue * (high - 1) + red)
