"""Rigol's DG800 and DG900 generators, simulated from Rigol's guides and what owners say.
Nobody on the project has one.

It's the DG1000Z's simulator (``sim/rigol_dg1000z.py``) without its gate, its range hold and
the question for what a pulse keeps, and with the second channel's option and the advanced
waveforms. ``SIM_ASSUMPTIONS`` is in ``tests/sim/assumptions/rigol_dg800.txt``."""

from math import inf
from typing import Any, ClassVar

from beamfind.sim.rigol_dg1000z import (
    _COMMANDS,
    _SOUR,
    RigolChannel,
    SimRigolDG1000Z,
    _header,
    _shown,
)
from beamfind.sim.siglent_sdg import _Model

# The highest sine, square, ramp and pulse, and the highest signal of a burst.
_TOPS = {
    "DG811 DG812": (10e6, 5e6, 200e3, 5e6, inf),
    "DG821 DG822": (25e6, 10e6, 500e3, 10e6, inf),
    "DG831 DG832": (35e6, 10e6, 1e6, 10e6, inf),
    "DG952": (50e6, 15e6, 1.5e6, 15e6, 10e6),
    "DG972": (70e6, 20e6, 1.5e6, 20e6, 20e6),
    "DG992": (100e6, 25e6, 2e6, 25e6, 30e6),
}
MODELS = {
    name: _Model(*tops, inf, 16e-9, 8e-9, False, "00.02.06.00.01")
    for names, (*tops, _) in _TOPS.items()
    for name in names.split()
}
BURSTS = {name: tops[-1] for names, tops in _TOPS.items() for name in names.split()}
_LACKS = {"gated", "held", "hold", "amplifier"}
_COMMANDS = {k: v for k, v in _COMMANDS.items() if k not in _LACKS} | {
    "coupled": ":COUPling[<n>][:STATe]",
    "triggers": ":COUPling[<n>]:TRIgger[:STATe]",
    "channels": ":SYSTem:CHANnel:NUMber",
    "sequence": f"{_SOUR}:FUNCtion:SEQuence[:STATe]",
}
# Where a word is shorter than the DG1000Z's.
_SHORTER = {"NORMAL": "NORM", "INVERTED": "INV", "NRAMP": "NRAM"}


class SimRigolDG800(SimRigolDG1000Z):
    """``second`` is the option for CH2 on a DG811, DG821 or DG831, ``advanced`` SEQ, PRBS or
    RS232, which holds for both channels, and ``triggers_both`` the trigger coupling."""

    models: ClassVar = MODELS
    spelt: ClassVar = [(_header(pattern), key) for key, pattern in _COMMANDS.items()]
    steps: ClassVar = (*SimRigolDG1000Z.steps, (60e6, 2.0))

    def __init__(self, model: str = "DG822", second: bool = False, **how: Any) -> None:
        self.second = second
        super().__init__(model, **how)

    def _defaults(self) -> None:
        super()._defaults()
        self.advanced: str | None = None

    @property
    def count(self) -> int:
        return 1 if self.model[-1] == "1" and not self.second else 2

    def _spelt(self, header: str) -> tuple[str | None, str]:
        key, name = super()._spelt(header)
        return (key if name[2:] <= str(self.count) else None), name

    def _reply(self, text: str) -> str | None:
        key = self._spelt(text.removesuffix("?"))[0]
        if key == "channels":
            return str(self.count)
        if key == "triggers":
            return _shown(self.triggers_both)
        if key == "sequence":
            return _shown(self.advanced == "SEQ")
        if key == "shape" and self.advanced in ("PRBS", "RS232"):
            return self.advanced
        said = super()._reply(text)
        return _SHORTER.get(said, said)

    def _take(self, text: str) -> float:
        if self._spelt(text.partition(" ")[0])[0] == "shape":
            self.advanced = None
        return super()._take(text)

    def _fit(self, channel: RigolChannel) -> None:
        if channel.mode == "BURS":
            channel.frequency = min(channel.frequency, BURSTS[self.model])
        super()._fit(channel)
