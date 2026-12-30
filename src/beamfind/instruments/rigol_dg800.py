"""Rigol's DG800 and DG900 generators: the DG811 to DG832 and the DG952, DG972 and DG992.
Nobody on the project owns one.

They take the DG1000Z's commands, so the driver is that one with what differs here. Every
command is from Rigol's DG800 Programming Guide, PGB11100-1110 (PG). The DG900's, PGB10100-1110,
has the same ones. What holds at the panel is from the DG800 User's Guide, UGB11102-1110 (UG),
and the figures are from the two data sheets (DS).

An output can't be gated here (PG p. 2-43, UG p. 2-81), so its switch alone says whether it's
off.

An advanced waveform (Sequence, PRBS or RS232) on one channel puts the other channel on it as
well (UG p. 2-30). So nothing is set or turned on while either has one.

The DG811, DG821 and DG831 have one channel, and an option adds the second (PG p. 2-24)."""

import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from math import inf
from typing import Any, Final

from beamfind.config import UnitConfig
from beamfind.generator.levels import Load, Setting, Settings, at_load
from beamfind.instruments.base import IdentitySequence
from beamfind.instruments.rigol_dg1000z import DG1000ZRow, RigolDG1000Z
from beamfind.sim.rigol_dg800 import SimRigolDG800
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

_SWITCH: Final = {"ON": "ON", "OFF": "OFF"}
_TRACKS: Final = _SWITCH | {"INV": "ON", "INVERTED": "ON"}
_COUPLED: Final = ("frequency coupling", "phase coupling", "amplitude coupling")
# What :FUNCtion? may say with each name that :APPLy? gives.
_NAMED: Final = {
    "SIN": ("SIN", "HARM"),
    "SQU": ("SQU",),
    "RAMP": ("RAMP",),
    "DC": ("DC",),
}
_NAMED |= {"PULSE": ("PULS", "PULSE"), "NOISE": ("NOIS", "NOISE")}
_WIDTHS: Final = {"pulse_width", "pulse_duty"}
_EDGES: Final = {"pulse_leading", "pulse_trailing"}


@dataclass(frozen=True)
class DG800Row(DG1000ZRow):
    # untested: dg800-1mv
    def minimum_amplitude(self, load: Load) -> float:
        """DS p. 8, at 50 ohms. PG p. 2-138 has 2 mVpp and names no load."""
        return at_load(self, 0.002, "high_z", load)


# PG p. 2-50 for the frequencies, DS p. 8 for the levels, DS p. 9 for a burst, and PG pp. 2-125
# and 2-126 for a pulse. The guide has the DG1000Z's USB ID (UG p. 3-2).
# untested: dg800-usb-id
_ROWS = tuple(
    DG800Row(
        idn_maker="Rigol Technologies",
        idn_model=model,
        pid="0643",  # by five owners
        name_seen=model in ("DG811", "DG992"),
        bench_checked=frozenset(),
        channels=("CH1",) if model[-1] == "1" else ("CH1", "CH2"),
        added=("CH2",) if model[-1] == "1" else (),
        source_ohms=50,
        open_peak_v=10,
        load_range=(1, 10000),
        resolution_v=0.0001,
        profile=f"{model[:3].lower()}00",
        from_manual=True,
        shape_max_hz={"sine": sine, "square": square, "ramp": ramp, "pulse": square},
        steps=((10e6, 10.0), (30e6, 5.0), (60e6, 2.0)),
        min_pulse_s=16e-9,
        min_edge_s=8e-9,
        fm_max_hz=1e6,
        burst_max_hz=burst,
    )
    for models, sine, square, ramp, burst in (
        ("DG811 DG812", 10e6, 5e6, 200e3, inf),
        ("DG821 DG822", 25e6, 10e6, 500e3, inf),
        ("DG831 DG832", 35e6, 10e6, 1e6, inf),
        ("DG952", 50e6, 15e6, 1.5e6, 10e6),
        ("DG972", 70e6, 20e6, 1.5e6, 20e6),
        ("DG992", 100e6, 25e6, 2e6, 30e6),
    )
    for model in models.split()
)

_SECOND: Final = {
    True: "CH2 of {}, which an option has added. Its entry in the bench file lacks it, so"
    " Beamfind doesn't switch it.",
    None: "CH2 of {}, if Rigol's option for it is there, which Beamfind hasn't asked yet. It"
    " doesn't switch it.",
}
_MOD_KEY = "Choose a waveform under Menu > Continuous at the generator."

_NOT_PEAKS: Final = {
    # untested: dg800-advanced-waveforms
    "advanced_waveform": "it's on Sequence, PRBS or RS232, or its two answers about its"
    f" waveform don't agree. {_MOD_KEY}",
    "modulation": "modulation is on, and AM may go past the levels that are shown."
    f" {_MOD_KEY}",
    "sweep": f"a sweep is on that a signal at the rear panel starts. {_MOD_KEY}",
    "gated_burst": f"a burst is on that lasts as long as a gate is open. {_MOD_KEY}",
    "endless_burst": f"a burst is on that never ends. {_MOD_KEY}",
    "burst": f"a burst is on that a signal at the rear panel starts. {_MOD_KEY}",
    "harmonics": "harmonics are on, and they come on top of the levels that are shown."
    f" {_MOD_KEY}",
    "sum": "another waveform is added on top of this one. Turn that off under CombineSet"
    " in the channel's settings at the generator.",
}


class RigolDG800(RigolDG1000Z):
    model = "rigol_dg800"
    # untested: dg800-usb-lan
    reached_by = (Usbtmc(untried=True), Vxi11(untried=True))
    models = _ROWS
    other_ids = ("1ab1:0642",)
    catalog_file = "rigol_dg800.json"
    family_label = "Rigol DG800/DG900"
    unsure = (
        "whether it takes a turn-off right behind a new waveform, and what it answers with an"
        " advanced waveform"
    )
    bench_sheet = "rigol-dg800"
    has_gate = has_range = says_pulse_hold = False
    jumped = "as an owner's did, whose output dropped out at each change of its range"
    menus = ("CoupleSet, with Track Mode", "Menu > Advanced")
    not_peaks = _NOT_PEAKS
    approval_caveat = (
        "Leave both channels' waveforms alone at the panel while one is on: Sequence, PRBS or"
        " RS232 on one switches the other to it too. Beamfind doesn't use the generator's own"
        " level limit. If the generator's own protection turns the output off, Beamfind sees"
        " that it's off, but not why."
    )
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DG800 or DG900 but a stop's last"
        " resort, since nobody has seen what one does there"
    )
    _has_second = None  # a CH2 that the bench file lacks, None until that's asked

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimRigolDG800:
        model = "DG822" if len(unit.limits) > 1 else "DG811"
        return SimRigolDG800(model, serial=unit.instrument_serial, clock=clock)

    # What one channel does to the other

    # untested: dg800-second-channel
    def coupling(self, ctx: SequenceContext) -> str | None:
        """PG pp. 2-17, 2-18, 2-137 and 2-144. With one channel there's nothing to couple."""
        if self._row.added:
            count, name = self._ask(ctx, "system.channels", "[12]"), self.unit.name
            if count is None:
                return f"Beamfind couldn't read how many channels {name} has."
            self._has_second = int(count[0]) > len(self.unit.limits)
            if self._has_second:
                return (
                    f"{name} has a second channel, which its entry in the bench file lacks, and"
                    " each can change the other. Give CH2 limits there as well."
                )
            if count[0] == "1":
                return None
        found = [self._couples(ctx, channel) for channel in self.unit.limits]
        return self.depend(
            {what: _either(one[what] for one in found) for what in found[0]}
        )

    def _couples(self, ctx: SequenceContext, channel: str) -> dict[str, str | None]:
        three = "FREQ:(ON|OFF),PHASE:(ON|OFF),AMPL:(ON|OFF)"
        said = self._ask(ctx, "coupling", three, channel)
        states = dict(zip(_COUPLED, said.groups() if said else (None,) * 3))
        states["trigger coupling"] = self._word(
            ctx, "coupling.trigger", _SWITCH, channel
        )
        states["tracking"] = self._word(ctx, "source.track", _TRACKS, channel)
        plain = self._ordinary(ctx, channel)
        states["an advanced waveform"] = {True: "OFF", False: "ON"}.get(plain)
        return states

    # untested: dg800-advanced-waveforms
    def _ordinary(self, ctx: SequenceContext, channel: str) -> bool | None:
        """Whether both questions name the same plain waveform, or None if one can't be read.
        The guide doesn't say what they answer in PRBS or RS232 (PG pp. 2-51, 2-87)."""
        sequence = self._word(ctx, "source.sequence", _SWITCH, channel)
        applied = self._ask(ctx, "source.apply", r'"(\w+),.*"', channel)
        name = self._ask(ctx, "source.function", "[A-Z][A-Z0-9]*", channel)
        if sequence is None or applied is None or name is None:
            return None
        if sequence == "ON":
            return False
        if applied[1] == "USER":  # a stored one has a name of its own
            return not re.match("PRB|RS|SEQ", name[0])
        return name[0] in _NAMED.get(applied[1], ())

    def _wave(self, ctx: SequenceContext, channel: str) -> Settings:
        """No levels unless every channel has a plain waveform."""
        found = super()._wave(ctx, channel)
        plain = {self._ordinary(ctx, ch) for ch in self.unit.limits}
        if plain == {True}:
            return found | {"advanced_waveform": False}
        nothing = dict.fromkeys(("shape", "frequency", "amplitude", "offset"))
        return nothing | {"advanced_waveform": True if False in plain else None}

    def _word(
        self,
        ctx: SequenceContext,
        entry: str,
        words: Mapping[str, Any],
        channel: str | None = None,
    ) -> Any:
        if entry == "source.fm.shape":  # PG p. 2-104
            words = {**words, "NRAM": "negative_ramp"}
        return super()._word(ctx, entry, words, channel)

    def fixed_outputs(self) -> dict[str, str]:
        found = super().fixed_outputs()
        alone = self._row.added and len(self.unit.limits) == 1
        if alone and self._has_second is not False:
            found["CH2"] = _SECOND[self._has_second].format(self.unit.name)
        return found

    # A pulse, which doesn't say what it keeps as its frequency changes

    def comes_first(self, changes: dict[str, Setting], current: Settings) -> str | None:
        """New edges have to fit the width that a new frequency leaves."""
        first, asked = super().comes_first(changes, current), changes.keys()
        if first or current["shape"] != "pulse" or "frequency" not in asked:
            return first
        return "frequency" if asked & _EDGES and not asked & _WIDTHS else None

    # untested: dg800-pulse-hold
    def setting_order(
        self, changes: dict[str, Setting], current: Settings
    ) -> list[str]:
        """Its width or duty cycle goes out behind the frequency, which moves one of them."""
        order = super().setting_order(changes, current)
        if "frequency" in order:
            late = [name for name in order if name in _WIDTHS]
            order = [name for name in order if name not in _WIDTHS]
            behind = order.index("frequency") + 1
            order[behind:behind] = late
        return order

    def _pulse_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """A frequency without either fits while the channel is off: the generator makes the
        pulse fit, and the result shows it. New edges are judged once it's read."""
        if "frequency" in changes and not changes.keys() & _WIDTHS:
            return None
        return super()._pulse_problem(changes, settings)

    def live_problem(
        self, channel: str, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """While it's on, a new frequency has to fit with either one kept."""
        moves = settings["shape"] == "pulse" and "frequency" in changes
        if moves and changes.keys() & _WIDTHS:
            return (
                "In between, the pulse could be too long or too short, since this generator"
                " doesn't say which of the two it keeps. Give the frequency by itself, or turn"
                f" {channel} off first."
            )
        problem = super().live_problem(channel, changes, settings)
        if problem or not moves:
            return problem
        for held in ("width", "duty"):
            kept = settings | {"pulse_hold": held}
            if problem := super()._pulse_problem(changes, kept):
                return f"{problem} Turn {channel} off for that."
        return None

    def panel_stop(self) -> str:
        """UG pp. 1-4 and 3-1."""
        return (
            "If the keys do nothing, press Help/Local once, which gives the panel back. Then"
            " press a channel's Output key only if it's lit: it toggles, and dark means OFF."
            " If unsure, switch off the generator."
        )


def _either(states: Iterable[str | None]) -> str | None:
    found = {*states}
    return "ON" if "ON" in found else "OFF" if found == {"OFF"} else None
