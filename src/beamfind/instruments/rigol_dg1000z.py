"""Rigol's DG1022Z, DG1032Z and DG1062Z generators. Nobody on the project owns one.

Every command is from Rigol's DG1000Z Programming Guide, PGB09106-1110 (PG). What holds at
the panel, and the figures, are from the DG1000Z User's Guide (UG).

Nothing in an answer names its channel, so each one counts only for the question that it
follows, and only if it has the guide's whole form.

An output's mode can be Gated. Then a signal at the back lets the output's signal out or
stops it (PG p. 2-57), and with a negative gate that's so with nothing connected (PG p.
2-55). The guide doesn't say whether the switch wins. So the mode is asked with the switch,
and only an output that isn't gated reads off.

It takes the nearest that it can do to what's asked, without an error, and then an offset
can move with the amplitude (PG pp. 2-182 and 2-185). An owner's could jump while its output
was on and its level changed. So no level goes out then.

It sweeps and gives bursts, by itself or on request, and has FM by its inner source. Its other
modes are only read."""

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from math import radians
from typing import Any, ClassVar, Final

from beamfind.catalog.scpi import render
from beamfind.config import UnitConfig
from beamfind.generator.levels import Load, Setting, Settings, at_load, load_text
from beamfind.generator.types import InstrumentError
from beamfind.instruments._two_channels import (
    ENDS,
    MODES,
    MOVES,
    PARTS,
    SWING,
    TwoChannelGenerator,
    TwoChannelRow,
    with_modes,
)
from beamfind.instruments.base import IdentitySequence, OutputState, ToolError
from beamfind.sim.rigol_dg1000z import SimRigolDG1000Z
from beamfind.transports.base import AmbiguousIO
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.words import listed
from beamfind.workers import SequenceContext

# Seven digits and an exponent, on every page with a number. More digits pass too, but not
# fewer: 1.00000E+01 may be a 12 that lost its 2, and 1.000000E+0 a 10 that was cut. Only
# the load can have any count of digits, since its 9.9E+37 may come short.
_NUMBER = r"[+-]?\d\.\d{6,}[eE][+-]\d{2}"
_LOAD = r"\d+(?:\.\d+)?[eE][+-]\d{2}"
_HIGH_Z = 9.9e37  # PG p. 2-56
_SWITCH: Final = {"ON": True, "OFF": False}
# PG p. 2-72: the waveform, then its frequency, amplitude, offset and phase. An owner's
# program takes DC with the phase left out, so that one may have four fields.
_ALL = rf'"(\w+),({_NUMBER}|DEF),({_NUMBER}|DEF),({_NUMBER})(?:,({_NUMBER}|DEF))?"'
_SHAPES: Final = {
    "SIN": "sine",
    "SQU": "square",
    "RAMP": "ramp",
    "PULSE": "pulse",
    "DC": "dc",
    "NOISE": "noise",
    "USER": "arb",
}
_NO_PEAKS: Final = ("noise", "arb")
# What else a waveform has, each with its catalog entry.
_OWN: Final = {
    "square": {"square_duty": "source.square.duty"},
    "ramp": {"ramp_symmetry": "source.ramp.symmetry"},
    "pulse": {
        "pulse_width": "source.pulse.width",
        "pulse_duty": "source.pulse.duty",
        "pulse_leading": "source.pulse.rise",
        "pulse_trailing": "source.pulse.fall",
    },
}
_ALWAYS: Final = {"frequency", "amplitude", "offset", "high", "low", "phase"}
_HAS: Final = {
    shape: _ALWAYS | ({*_OWN.get(shape, ())} - {"square_duty"})
    for shape in ("sine", "square", "ramp", "pulse")
} | {"dc": {"offset"}}
_TAKES: Final = with_modes(_HAS, MODES)  # PG pp. 2-84, 2-131 and 2-167
# Each setting's catalog entry, and its argument's name there.
_SETTINGS: Final = {
    "shape": ("source.function", "shape"),
    "polarity": ("output.polarity", "polarity"),
    "ramp_symmetry": ("source.ramp.symmetry", "symmetry"),
    "pulse_width": ("source.pulse.width", "width"),
    "pulse_duty": ("source.pulse.duty", "duty"),
    "pulse_leading": ("source.pulse.rise", "rise"),
    "pulse_trailing": ("source.pulse.fall", "fall"),
    **{name: (f"source.{name}", name) for name in _ALWAYS},
    "sweep": ("source.sweep", "state"),
    "sweep_mode": ("source.sweep.source", "source"),
    **{
        f"sweep_{x}": (f"source.sweep.{x}", x)
        for x in ("start", "stop", "time", "spacing")
    },
    "burst": ("source.burst", "state"),
    "burst_mode": ("source.burst.mode", "mode"),
    "burst_cycles": ("source.burst.cycles", "cycles"),
    "burst_idle": ("source.burst.idle", "idle"),
    "trigger_source": ("source.burst.source", "source"),
    "trigger_timer": ("source.burst.period", "period"),
    **{name: (name.replace("fm_", "source.fm."), name[3:]) for name in PARTS["fm"]},
}
_WORDS: Final = {
    "shape": {"sine": "SINUSOID", "square": "SQUARE", "ramp": "RAMP"}
    | {"pulse": "PULSE", "dc": "DC"},
    "polarity": {"normal": "NORMAL", "inverted": "INVERTED"},
    "sweep_spacing": {"linear": "LINEAR", "logarithmic": "LOGARITHMIC"},
    "sweep_mode": {"auto": "INTERNAL", "manual": "MANUAL"},
    "burst_mode": {"triggered": "TRIGGERED"},
    "burst_idle": {"low": "BOTTOM", "center": "CENTER", "high": "TOP"},
    "trigger_source": {"timer": "INTERNAL", "manual": "MANUAL"},
    "fm_source": {"internal": "INTERNAL"},
    "fm_shape": {"sine": "SINUSOID", "square": "SQUARE", "triangle": "TRIANGLE"}
    | {"ramp": "RAMP", "negative_ramp": "NRAMP"},
}
_SPACINGS: Final = {"LIN": "linear", "LOG": "logarithmic", "STE": "step"}
_SOURCES: Final = {"INT": "internal", "EXT": "external", "MAN": "manual"}
_STARTS: Final = _SOURCES | {"INT": "timer"}  # of a burst
_KINDS: Final = {"TRIG": "triggered", "INF": "infinite", "GAT": "gated"}
_IDLES: Final = {"BOTTOM": "low", "CENTER": "center", "TOP": "high"}
_IDLES |= {"FPT": "first_point"}
# Of the second signal that FM goes by. Beamfind doesn't know the last two.
_FM_SHAPES: Final = {"SIN": "sine", "SQU": "square", "TRI": "triangle", "RAMP": "ramp"}
_FM_SHAPES |= {"NRAMP": "negative_ramp", "NOIS": None, "USER": None}
# What a mode can have from its last use: its name, its entry, what goes out against it if it
# reads as none of the next, and by which words that is, or as a number. A sweep can stay at its start or its
# stop for up to 500 s, and take as long from there back to the start (PG pp. 2-163 to 2-165).
_INNER: Final = {"source": "INTERNAL"}, ("internal",), _SOURCES
_ON_REQUEST: Final = {"source": "MANUAL"}, ("manual",), _STARTS
_COUNTED: Final = {"mode": "TRIGGERED"}, ("triggered",), _KINDS
_KNOWN: Final = tuple(filter(None, _FM_SHAPES.values()))
_AS_NEW: Final = {
    "sweep": (
        ("sweep_source", "source.sweep.source", *_INNER),
        *(
            (f"sweep_{x}", f"source.sweep.{x}", {x: 0}, (0.0,), None)
            for x in ("start_hold", "hold", "return")
        ),
    ),
    # A delay goes up to 100 s, and a phase to 360 degrees (PG pp. 2-85 and 2-87).
    "burst": (
        ("burst_mode", "source.burst.mode", *_COUNTED),
        ("trigger_source", "source.burst.source", *_ON_REQUEST),
        ("burst_delay", "source.burst.delay", {"delay": 0}, (0.0,), None),
        ("burst_phase", "source.burst.phase", {"phase": 0}, (0.0,), None),
    ),
    "fm": (
        ("fm_source", "source.fm.source", *_INNER),
        ("fm_shape", "source.fm.shape", {"shape": "SINUSOID"}, _KNOWN, _FM_SHAPES),
    ),
}
# A new amplitude can move the offset too (PG p. 2-185), and a sweep's ends say which way it
# goes.
_ENDS: Final = ("sweep_start", "sweep_stop")
_MOVES: Final = MOVES | {"amplitude": SWING}
_MOVES |= {end: MOVES[end] | {"sweep_direction"} for end in _ENDS}
_INSTEAD: Final = TwoChannelGenerator.instead | {
    "pulse_hold": "Choose Width or Duty for a pulse at its panel: the one that's highlighted"
    " there stays when the frequency changes.",
    "pulse_delay": "Give a pulse a phase.",
}
# With what on the levels that it shows aren't the signal's peaks.
_OUTPUT_SET = "Utility > Channel Set > Output Set"
_BURST_KEY = " Turn it off with the generator's Burst key."
_NOT_PEAKS: Final = {
    # untested: dg1000z-am-refused
    "modulation": "modulation is on, and AM may go past the levels that are shown. Turn"
    " it off with the generator's Mod key.",
    "sweep": "a sweep is on that a signal at the rear panel starts. Turn it off with the"
    " generator's Sweep key.",
    "gated_burst": f"a burst is on that lasts as long as a gate is open.{_BURST_KEY}",
    "endless_burst": f"a burst is on that never ends.{_BURST_KEY}",
    "burst": f"a burst is on that a signal at the rear panel starts.{_BURST_KEY}",
    "harmonics": "harmonics are on, and they come on top of the levels that are shown."
    " Turn them off under Sine > Harm at the generator.",
    "sum": "another waveform is added on top of this one. Turn that off under Utility >"
    " Channel Set > Sum Wforms at the generator.",
    "range_hold": "the range is on hold, and an owner's generator then went to -13 V for a"
    f" moment. Set it to Auto under {_OUTPUT_SET} at the generator.",
}
_COUPLED: Final = ("frequency coupling", "phase coupling", "amplitude coupling")
_MOST_ERRORS = 64  # the guide doesn't say how long the list is
_GATED = (
    "Its output mode is Gated, so a signal at the rear panel, or none, may let its signal"
    f" out while its switch is off. Set the mode to Normal under {_OUTPUT_SET}, then read"
    " it again."
)


@dataclass(frozen=True)
class DG1000ZRow(TwoChannelRow):
    profile: str
    names_modes: ClassVar[bool] = True
    levels_live: ClassVar[bool] = False
    sweeps_down: ClassVar[bool] = True  # PG p. 2-99
    # untested: dg1000z-burst-timer
    burst_gap_s: ClassVar[float] = 2e-6  # PG p. 2-83. UG p. 2-67 has 1 us.
    timer_cycles: ClassVar[int] = 500_000  # PG p. 2-85
    fm_rate_below: ClassVar[bool] = False  # PG p. 2-128
    digits: ClassVar[int] = 7
    hz_near: ClassVar[float] = 6e-7
    # The rated window is cut down to 0.1 mV there, so the highest level can lie past it.
    odd_load_v: ClassVar[str] = "0.0001"
    steps_halve_peak: ClassVar[bool] = False  # UG p. 5-3

    def minimum_amplitude(self, load: Load) -> float:
        """PG p. 2-182, which names no load. UG p. 5-3 has half of it at 50 ohms."""
        return 0.002

    def shortest_pulse(self, edges: list[float]) -> float:
        """PG p. 2-157 for the edges."""
        return max(self.min_pulse_s, max(edges) / 0.625)

    # untested: dg1000z-fast-pulse
    def shortest_gap(self, edges: list[float], period: float) -> float:
        """Twice the shortest pulse (PG p. 2-159). That leaves no room for any pulse at 25
        MHz, the highest for one (UG p. 5-1), so there it's what the shortest one leaves."""
        return min(2 * self.min_pulse_s, period - self.min_pulse_s)

    def load_problem(self, load: float) -> str | None:
        """PG p. 2-56, and p. 1-5 on a decimal for a whole number."""
        return "load must be whole ohms" if load % 1 else None


# UG pp. 5-1 to 5-3 for the ranges, UG p. 2-19 for the levels at High Z, PG p. 2-56 for the
# load and p. 2-128 for FM. Owners have seen the USB ID on a DG1022Z, and the guide has it for a DG1062Z (PG
# p. 2-197).
_ROWS = tuple(
    DG1000ZRow(
        idn_maker="Rigol Technologies",
        idn_model=model,
        pid="0642",
        name_seen=model == "DG1022Z",
        bench_checked=frozenset(),
        channels=("CH1", "CH2"),
        source_ohms=50,
        open_peak_v=10,
        load_range=(1, 10000),
        resolution_v=0.0001,
        profile="dg1000z",
        from_manual=True,
        shape_max_hz={"sine": sine, "square": 25e6, "ramp": ramp, "pulse": pulse},
        steps=((10e6, 10.0), (30e6, 5.0)),
        min_pulse_s=16e-9,
        min_edge_s=10e-9,
        fm_max_hz=1e6,
    )
    for model, sine, ramp, pulse in (
        ("DG1022Z", 25e6, 500e3, 15e6),
        ("DG1032Z", 30e6, 500e3, 15e6),
        ("DG1062Z", 60e6, 1e6, 25e6),
    )
)


class RigolDG1000Z(TwoChannelGenerator):
    model = "rigol_dg1000z"
    reached_by = (Vxi11(untried=True), Usbtmc(untried=True))
    models = _ROWS
    vid = "1ab1"
    catalog_file = "rigol_dg1000z.json"
    family_label = "Rigol DG1000Z"
    checked_text = None
    untested_sentence = "Stay within reach of its Output keys."
    unsure = (
        "whether it takes a turn-off right behind a new waveform, and whether one stops an"
        " output that's gated"
    )
    bench_sheet = "rigol-dg1000z"
    settings = _SETTINGS
    words = _WORDS
    high_z = "INF"
    takes = _TAKES
    instead = _INSTEAD
    moves = _MOVES
    modes = MODES
    leaves = "other modulation and noise"
    # untested: dg1000z-sweep-off-only
    off_only = ("shape", "polarity", "sweep", "sweep_mode")
    off_only += ("burst", "burst_mode", "burst_idle", "trigger_source")
    off_only += ("fm", "fm_source", "fm_shape")
    not_peaks = _NOT_PEAKS
    # What a later family of the same commands hasn't got. Then it isn't asked.
    has_gate = True
    has_range = True
    says_pulse_hold = True
    # What an owner saw as a level changed on an output that was on.
    jumped = "once to -10 V on the way to -5 V"
    turn_off = ""  # each of them says how
    no_peaks = _NO_PEAKS
    menus = ("Utility > Coupling Set, where Track is too",)
    # untested: dg1000z-inverted-offset
    inverted_offset = (  # PG p. 2-58, and an owner's Siglent SDG2042X
        (
            "By Rigol's guide the offset stays, but on another maker's generator an owner"
            " measured that it turns over too."
        ),
        "nobody has checked where it goes",
    )
    waveform_first = True
    approval_caveat = (
        "Only Beamfind limits the levels. A PA1011 amplifier on this output could give ten"
        " times these levels: Beamfind can't see one. If the generator's own protection"
        " turns the output off, Beamfind sees that it's off, but not why."
    )
    locks_panel = False  # its lock is refused in the catalog
    # An owner's gave no answer for 0.35 s after a new waveform. So a stop of both channels
    # right behind one asks its first question once that's over.
    # untested: dg1000z-off-gap
    off_gap_s = 0.4
    # untested: dg1000z-pause-before-on
    settle_s = 0.5
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DG1000Z but a stop's last resort,"
        " since the one that an owner has seen was for a generator that had got stuck"
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._gated: set[str] = set()  # the channels that last read so, switched off

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimRigolDG1000Z:
        return SimRigolDG1000Z(serial=unit.instrument_serial, clock=clock)

    # Answers

    def _ask(
        self, ctx: SequenceContext, entry: str, form: str, channel: str | None = None
    ) -> re.Match[str] | None:
        """The answer, or None if it hasn't this form."""
        args = {} if channel is None else {"n": int(channel[2:])}
        reply = ctx.query(entry, args)
        if (found := re.fullmatch(form, reply)) is None:
            asked = render(ctx._form(entry, "query"), args)
            ctx.note(
                f"{self.unit.name} answered {asked} with {reply!r}. Rigol's guide has no"
                " such answer, so nothing in it counts."
            )
        return found

    def _word[T](
        self,
        ctx: SequenceContext,
        entry: str,
        words: Mapping[str, T],
        channel: str | None = None,
    ) -> T | None:
        found = self._ask(ctx, entry, "|".join(words), channel)
        return None if found is None else words[found[0]]

    def _number(
        self, ctx: SequenceContext, entry: str, channel: str, form: str = _NUMBER
    ) -> float | None:
        found = self._ask(ctx, entry, form, channel)
        return None if found is None else float(found[0])

    # untested: dg1000z-gated-unknown
    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        """On if the switch says so. Off only if the mode, asked after it, is Normal."""
        self._gated.discard(channel)
        if (on := self._word(ctx, "output.state", _SWITCH, channel)) is None:
            return "unknown"
        if on:
            return "on"
        gated = self._gate(ctx, channel)
        if gated:
            self._gated.add(channel)
        if gated is not False:
            return "unknown"
        self._record(ctx, {channel: "off"})  # the class kept what the switch alone says
        return "off"

    def _gate(self, ctx: SequenceContext, channel: str) -> bool | None:
        if not self.has_gate:
            return False
        words = {"NORMAL": False, "GATED": True}
        return self._word(ctx, "output.mode", words, channel)

    def unknown_because(self, channel: str) -> str | None:
        return _GATED if channel in self._gated else None

    def held_by_mode(self, channel: str) -> bool:
        return channel in self._gated

    def output_entry(self, entry_id: str, args: Mapping[str, Any]) -> str | None:
        return f"CH{args['n']}" if entry_id == "output.state" else None

    def output_state(self, reply: str, channel: str) -> OutputState:
        """By the switch alone, which isn't enough for off if the output can be gated."""
        off = "unknown" if self.has_gate or reply != "OFF" else "off"
        return "on" if reply == "ON" else off

    def read_settings(self, ctx: SequenceContext, channel: str) -> Settings:
        ohms = self._number(ctx, "output.load", channel, _LOAD)
        load = "high_z" if ohms == _HIGH_Z else ohms and int(ohms)
        units = {"VPP": "Vpp", "VRMS": "Vrms", "DBM": "dBm"}
        polarities = {"NORMAL": "normal", "INVERTED": "inverted"}
        polarities |= {"NORM": "normal", "INV": "inverted"}
        settings: Settings = {
            "load": load,
            "unit": self._word(ctx, "source.unit", units, channel),
            "polarity": self._word(ctx, "output.polarity", polarities, channel),
        }
        settings |= self._wave(ctx, channel)
        for name in SWING & settings.keys():  # without leftovers such as 4e-17
            if settings[name] is not None:
                settings[name] = round(settings[name], 9) + 0.0
        for name in ("harmonics", "sum"):
            settings[name] = self._word(ctx, f"source.{name}", _SWITCH, channel)
        settings |= self._modulation(ctx, channel)
        settings |= self._sweep(ctx, channel) | self._burst(ctx, channel)
        if self.has_range:
            held = {"ON": False, "OFF": True}
            settings["range_hold"] = self._word(ctx, "source.range", held, channel)
        return settings | {"gated": self._gate(ctx, channel)}

    def _wave(self, ctx: SequenceContext, channel: str) -> Settings:
        """A waveform with all of its values, or nothing of it. The amplitude is in the
        channel's unit, and high and low are always in volts (PG p. 2-183)."""
        nothing = dict.fromkeys(("shape", "frequency", "amplitude", "offset"))
        found = self._ask(ctx, "source.apply", _ALL, channel)
        shape = None if found is None else _SHAPES.get(found[1])
        if found is None or shape is None:
            return nothing
        if shape in _NO_PEAKS:
            return nothing | {"shape": shape}
        if shape == "dc":  # it has no swing
            return {"shape": shape, "amplitude": 0.0, "offset": float(found[4])}
        if None in found.groups() or "DEF" in found.groups():
            ctx.note(f"{found[0]} isn't all of {channel}'s {shape}, so nothing counts.")
            return nothing
        frequency, amplitude, offset, phase = map(float, found.groups()[1:])
        settings: Settings = {
            "shape": shape,
            "frequency": frequency,
            "amplitude": amplitude,
            "offset": offset,
            "high": self._number(ctx, "source.high", channel),
            "low": self._number(ctx, "source.low", channel),
            "phase": round(radians(phase), 6),
        }
        for name, entry in _OWN.get(shape, {}).items():
            settings[name] = self._number(ctx, entry, channel)
        if shape == "pulse" and self.says_pulse_hold:
            kept = {"WIDT": "width", "DUTY": "duty"}
            settings["pulse_hold"] = self._word(ctx, "source.pulse.hold", kept, channel)
        return settings

    def _modulation(self, ctx: SequenceContext, channel: str) -> Settings:
        """Whether one is on, and only then its kind. Only FM by the inner source, with the
        deviation that the levels hang on, has any more to it. Its rate and its shape can be
        None by themselves."""
        if not (on := self._word(ctx, "source.modulation", _SWITCH, channel)):
            return {"modulation": on, "fm": on}
        found = self._ask(ctx, "source.modulation.type", "[A-Z]+", channel)
        kind = found and found[0].lower()
        if kind != "fm":
            return {"modulation": kind or True, "fm": False}
        source = self._word(ctx, "source.fm.source", _SOURCES, channel)
        settings: Settings = {"modulation": kind, "modulation_source": source}
        up = None
        if source == "internal":
            up = self._number(ctx, "source.fm.deviation", channel)
        if up is None:
            return settings | {"fm": None}
        settings |= {"fm": True, "fm_source": source, "fm_deviation": up}
        settings["fm_frequency"] = self._number(ctx, "source.fm.frequency", channel)
        settings["fm_shape"] = self._word(ctx, "source.fm.shape", _FM_SHAPES, channel)
        return settings

    def _sweep(self, ctx: SequenceContext, channel: str) -> Settings:
        """Whether it's on, and only then its parts. Without its source or its ends, which the
        levels hang on, it counts as unread."""
        if not (on := self._word(ctx, "source.sweep", _SWITCH, channel)):
            return {"sweep": on}
        start, stop, time_s = (
            self._number(ctx, f"source.sweep.{part}", channel)
            for part in ("start", "stop", "time")
        )
        spacing = self._word(ctx, "source.sweep.spacing", _SPACINGS, channel)
        source = self._word(ctx, "source.sweep.source", _SOURCES, channel)
        if None in (start, stop, source):
            return {"sweep": None}
        return {
            "sweep": True,
            "sweep_start": start,
            "sweep_stop": stop,
            "sweep_time": time_s,
            "sweep_spacing": spacing,
            "sweep_direction": "down" if start > stop else "up",
            "sweep_source": source,
            "sweep_mode": {"internal": "auto", "manual": "manual"}.get(source),
        }

    def _burst(self, ctx: SequenceContext, channel: str) -> Settings:
        """As ``_sweep``. Its timer, its delay and where it waits can be None by themselves."""
        if not (on := self._word(ctx, "source.burst", _SWITCH, channel)):
            return {"burst": on}
        kind = self._word(ctx, "source.burst.mode", _KINDS, channel)
        source = self._word(ctx, "source.burst.source", _STARTS, channel)
        if kind in ("infinite", "gated") and source:  # which counts as unknown peaks
            endless = {"burst_mode": "triggered", "burst_cycles": "infinite"}
            how = {"burst_mode": "gated"} if kind == "gated" else endless
            return {"burst": True, "trigger_source": source} | how
        cycles = self._number(ctx, "source.burst.cycles", channel)
        if None in (kind, source, cycles):
            return {"burst": None}
        settings: Settings = {"burst": True, "burst_mode": kind}
        settings |= {"burst_cycles": int(cycles), "trigger_source": source}
        if source == "timer":
            timer = self._number(ctx, "source.burst.period", channel)
            settings["trigger_timer"] = timer
        settings["burst_delay"] = self._number(ctx, "source.burst.delay", channel)
        form = rf"{'|'.join(_IDLES)}|\d+"
        # untested: dg1000z-idle-question
        try:
            found = self._ask(ctx, "source.burst.idle", form, channel)
        except AmbiguousIO as error:
            name = self.unit.name
            error.add_note(
                f"{name} may not know that question, which Beamfind asks only while a burst is"
                f" on. Turn the burst off at the generator, then use {name}_output_off."
            )
            raise
        idle = found and _IDLES.get(found[0], f"point {found[0]}")
        return settings | {"burst_idle": idle}

    def coupling(self, ctx: SequenceContext) -> str | None:
        """PG pp. 2-22 and 2-180."""
        said = self._ask(ctx, "coupling", "FREQ:(ON|OFF),PHASE:(ON|OFF),AMPL:(ON|OFF)")
        states = dict(zip(_COUPLED, said.groups() if said else (None,) * 3))
        words = {"ON": "ON", "INVERTED": "ON", "OFF": "OFF"}
        tracks = [self._word(ctx, "source.track", words, ch) for ch in self.unit.limits]
        states["tracking"] = next((one for one in tracks if one != "OFF"), "OFF")
        return self.depend(states)

    def power_on(self, ctx: SequenceContext) -> str | None:
        words = {"DEFAULT": "default", "LAST": "last"}
        return self._word(ctx, "system.power_on", words)

    def read_errors(
        self, ctx: SequenceContext, connecting: bool
    ) -> list[InstrumentError]:
        """PG p. 2-199. SCPI's -500 only says that it was switched on."""
        errors = []
        for _ in range(_MOST_ERRORS):
            reply = ctx.query("system.error")
            found = re.fullmatch(r'\s*([+-]?\d+)\s*,\s*"(.*)"\s*', reply)
            if found is None:
                said = f"{self.unit.name} answered with {reply!r} in place of an error"
                return [*errors, InstrumentError("fault", said)]
            if (code := int(found[1])) == 0:
                return errors
            if code != -500:
                kind = "refusal" if -300 < code < -99 else "fault"
                errors.append(InstrumentError(kind, reply))
        said = f"{self.unit.name}'s list of errors didn't end"
        return [*errors, InstrumentError("fault", said)]

    # What it hasn't got

    def panel_locked(self, ctx: SequenceContext) -> bool | None:
        return None

    def read_limits(
        self, ctx: SequenceContext, channel: str
    ) -> dict[str, float | None]:
        return {}

    # What goes out

    def enter_write(self, ctx: SequenceContext, turning_off: bool) -> None:
        """No command ends the remote mode, only the Help key (UG p. 1-9)."""
        ctx.record_remote("unknown")

    def leave_write(self, ctx: SequenceContext) -> None:
        ctx.record_remote("unknown")

    release_panel = TwoChannelGenerator._never  # it's never locked

    def set_vpp(self, ctx: SequenceContext, channel: str) -> None:
        ctx.send("source.unit", {"n": int(channel[2:]), "unit": "VPP"})

    # untested: dg1000z-fm-switch
    def _argument(self, name: str, value: Setting) -> tuple[str, dict[str, Setting]]:
        """FM has a switch of its own. The one for every modulation brings back the kind that
        it was last, which can be AM. So that one only turns FM off, which it surely does."""
        if name != "fm":
            return super()._argument(name, value)
        if value:
            return "source.fm", {"state": "ON"}
        return "source.modulation", {"state": "OFF"}

    def write_setting(
        self,
        ctx: SequenceContext,
        channel: str,
        name: str,
        value: Setting,
        current: Settings,
    ) -> set[str]:
        """An owner's gave no answer for 0.35 s after a new waveform, and nobody knows it for
        a mode. The guide doesn't say that a new waveform ends one, so Beamfind does."""
        n = int(channel[2:])
        for mode in [m for m in self.modes if name == "shape" and current[m]]:
            entry, args = self._argument(mode, False)
            ctx.send(entry, {"n": n, **args})
            self.sleep(0.5)
            if (now := self._word(ctx, entry, _SWITCH, channel)) is not False:
                raise self._astray(mode, False, now)
        moved = super().write_setting(ctx, channel, name, value, current)
        # untested: dg1000z-new-waveform
        # untested: dg1000z-new-mode
        if name == "shape" or name in self.modes:
            self.sleep(0.5)
        for what, entry, args, fits, words in _AS_NEW[name] if value is True else ():
            # What the status shows may stay.
            if current[name] and current.get(what) is not None:
                continue
            read = partial(self._number, ctx, entry)
            if words is not None:
                read = partial(self._word, ctx, entry, words)
            if read(channel) not in fits:
                ctx.send(entry, {"n": n, **args})
                if (now := read(channel)) not in fits:
                    raise self._astray(what, *args.values(), now)
        # untested: dg1000z-align-phase
        if name == "phase":  # UG p. 2-9
            ctx.note(
                "Between CH1 and CH2 this phase is only certain once somebody presses Align"
                " Phase at the generator."
            )
        return moved

    def _astray(self, name: str, sent: Setting, read: Setting | None) -> ToolError:
        """For what no call asked for, in the class's words."""
        return ToolError(
            f"{name} did not read back as requested. Sent {sent!r}, read {read!r}."
            f" Check {self.unit.name}_status."
        )

    # untested: dg1000z-level-steps
    def setting_matches(self, name: str, value: Setting, after: Settings) -> bool:
        """An amplitude has steps of 0.1 mVpp or four digits, whichever is more (UG p. 5-3).
        The guides don't say whether a program's is rounded to them, or another level."""
        if name not in SWING or None in (after[name], after["amplitude"]):
            return super().setting_matches(name, value, after)
        most = Decimal(str(max(abs(value), after["amplitude"])))
        step = max(1e-4, 10.0 ** (most.adjusted() - 3))
        return abs(after[name] - value) <= step * 1.001

    def level_problem(
        self, changes: dict[str, Setting], settings: Settings, shape: str
    ) -> str | None:
        """High and low go out one by one, and in between the amplitude has to fit too."""
        found = super().level_problem(changes, settings, shape)
        known = None not in (settings.get("high"), settings.get("low"))
        if found or not known or "shape" in changes or not changes.keys() >= ENDS:
            return found
        ways, apart, most = self._ways(changes, settings)
        if ways:
            return None
        return (
            f"On the way there the high and the low level would be {apart:.6g} V apart, and"
            f" the most here is {most:.6g} Vpp at {load_text(settings['load'])}. Give"
            " amplitude and offset in place of high and low."
        )

    def _ways(
        self, changes: dict[str, Setting], settings: Settings
    ) -> tuple[list[str], float, float]:
        """Which of high and low can go out first, how far apart they get at most in between,
        and the most Vpp there."""
        row, load = self._row, settings["load"]
        both = {self.highest(settings), self.highest(settings | changes)}
        most = at_load(row, max(row.step(hz)[1] for hz in both), "high_z", load)
        between = {"high": changes["high"] - settings["low"]}
        between["low"] = settings["high"] - changes["low"]
        least = row.minimum_amplitude(load)
        ways = [n for n, v in between.items() if least <= v <= most * (1 + 1e-6)]
        return ways, max(between.values()), most

    def first_end(self, changes: dict[str, Setting], settings: Settings) -> str | None:
        ways = [] if settings["low"] is None else self._ways(changes, settings)[0]
        return ways[0] if len(ways) == 1 else None

    def _sides(self, settings: Settings) -> list[set[bool]]:
        """For each of the row's steps, on which side of it the signal's frequency is. If it's
        on both, the signal passes that step again and again."""
        ends = _ENDS if settings["sweep"] else ("frequency",)
        known = [hz for hz in map(settings.get, ends) if hz is not None]
        up = settings.get("fm_deviation") if settings["fm"] else None
        known = [hz + way for hz in known for way in (-(up or 0.0), up or 0.0)]
        return [{hz > step for hz in known} for step, _ in self._row.steps]

    # untested: dg1000z-burst-idle
    def goes_along(
        self, changes: dict[str, Setting], settings: Settings
    ) -> dict[str, Setting]:
        """Where a burst that comes on waits, if the call doesn't say: a sine or a ramp in its
        middle, and a square or a pulse at the end that's nearer to 0 V."""
        shape = str(changes.get("shape", settings["shape"]))
        stays = settings["burst"] and "shape" not in changes
        if not changes.get("burst") or stays or "burst_idle" in changes:
            return {}
        middle = self.swing(changes, settings, shape)[1] or 0.0
        end = "high" if middle < 0 else "low"
        return {"burst_idle": end if shape in ("square", "pulse") else "center"}

    # untested: dg1000z-step-off-only
    def rests(self, channel: str, settings: Settings) -> str | None:
        # untested: dg1000z-burst-idle
        if settings["burst"]:
            parts = {"low": -0.5, "center": 0.0, "high": 0.5}
            up = parts.get(settings.get("burst_idle"))
            unread = None in (up, settings["amplitude"], settings["offset"])
            # Nobody knows whether it turns over with the signal.
            if unread or settings["polarity"] != "normal":
                return super().rests(channel, settings)
            # As the peaks, so that an approval can't contradict itself.
            volts = round(settings["offset"] + up * settings["amplitude"], 9) + 0.0
            at = f"{volts:.6g} V".replace("-", "−")
            return f"By Rigol's guide, {channel} stands still at {at} between bursts."
        sides = zip(self._row.steps, self._sides(settings))
        passed = [f"{step / 1e6:g} MHz" for (step, _), on in sides if len(on) > 1]
        if not passed:
            return None
        return (
            f"On its way {channel} passes {listed(passed)}, where this generator's output may"
            " jump for a moment."
        )

    def send_trigger(self, ctx: SequenceContext, channel: str) -> None:
        """PG pp. 2-88 and 2-169"""
        settings = self._sweep(ctx, channel) | self._burst(ctx, channel)
        mode = self.waiting(channel, settings)
        ctx.send(f"source.{mode}.trigger", {"n": int(channel[2:])})
        if self.output_now(ctx, channel) == "off":
            ctx.note(
                f"{channel} is off, and this generator does nothing with a trigger then."
            )

    def live_problem(
        self, channel: str, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """An owner's DG1022Z dropped to 0 V for up to 43 ms when its range changed by itself,
        and went to -10 V for 20 ms on the way from 0 to -5 V."""
        # untested: dg1000z-gated-unknown
        if settings["gated"] is None:
            return f"Beamfind couldn't read {channel}'s output mode."
        if settings["gated"]:
            return _GATED
        # untested: dg1000z-levels-off-only
        if "load" in changes:
            return (
                f"{channel} isn't off, and it shows its levels for another load or unit than"
                f" the bench file has. Turn {channel} off, and Beamfind sets that right with"
                " your next change."
            )
        if changes.keys() & SWING:
            return (
                f"A level change can make this generator's output jump, {self.jumped}."
                f" Turn {channel} off, set it, and turn it on again, or leave"
                " that out to change the rest."
            )
        if (problem := super().live_problem(channel, changes, settings)) is not None:
            return problem
        # untested: dg1000z-step-off-only
        # A signal that passes one anyway was approved with that.
        steps = [hz for hz, _ in self._row.steps]
        sides = zip(steps, self._sides(settings), self._sides(settings | changes))
        if past := [hz for hz, was, now in sides if now != was and len(was) == 1]:
            return (
                f"Going past {past[0] / 1e6:g} MHz can make this generator's output jump."
                f" Turn {channel} off, set it, and turn it on again."
            )
        return None

    # The front and the rear panel

    def panel_stop(self) -> str:
        """UG pp. 1-6 and 1-9. Held down, Help locks the keys."""
        return (
            "If the keys do nothing, press Help briefly, which gives the panel back. Then"
            " press a channel's Output key only if it's lit: it toggles, and dark means OFF."
            " If unsure, switch off the generator."
        )

    # untested: dg1000z-rear-sockets
    def _rear(self) -> dict[str, str]:
        """UG pp. 1-11 and 1-12. By UG a Sync signal comes while its channel's output is on.
        It doesn't say that it stops with it."""
        found = {}
        for key, name, what in (
            ("SYNC1", "CH1's Sync/Ext Mod/Trig/FSK", "a Sync or trigger signal"),
            ("SYNC2", "CH2's Sync/Ext Mod/Trig/FSK", "a Sync or trigger signal"),
            ("CLOCK_OUT", "10MHz In/Out", "the 10 MHz clock"),
        ):
            wiring = self.unit.wiring.get(key)
            to = f" (to {wiring})" if wiring else ""
            found[key] = (
                f"{name} on the rear panel{to} may give {what} with both outputs off"
            )
        return found

    def fixed_outputs(self) -> dict[str, str]:
        """UG p. 5-6, which calls the Sync signal TTL-compatible and gives no volts."""
        pulses = "logic pulses, so expect up to 5 V"
        volts = {"SYNC1": pulses, "SYNC2": pulses, "CLOCK_OUT": "up to 3.3 Vpp"}
        return {
            key: f"{text}: {volts[key]}. Beamfind can't switch it."
            for key, text in self._rear().items()
        }

    def always_live(self) -> list[str]:
        return list(self._rear().values())
