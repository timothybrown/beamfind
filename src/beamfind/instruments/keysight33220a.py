"""Keysight's 33210A and 33220A generators, the older ones with Agilent's name. Nobody on the
project owns one.

Every command is from two user's guides, whose pages are cited as A (33220A, 33220-90002,
Edition 4) and B (33210A, 33210-90001, Edition 4).

They have one channel, and a relay that turns it on and off (A p. 188). ``APPLy`` turns it on
too (A p. 170), so it never goes out, and each value is asked for by itself.

What they can't do they cut to the nearest limit, with -222 in the error list, and that stops a
change. But they also report -221 as they fit something else to a new setting. Behind these
(``_ADJUSTS``) it's a note, and what's read back decides:

- **a new waveform:** a frequency that's too high for it (A p. 180), a pulse's edges and width (A
  p. 293), and the offset behind DC (A p. 294)
- **a new frequency:** a pulse's edges and width (A p. 193), a square's duty cycle (A p. 181), a
  burst's period (A p. 288) and FM's deviation (A p. 295)
- **FM's deviation:** a square's duty cycle (A p. 203)
- **a sweep's start and stop,** two settings: its marker (A p. 295)
- **a sweep, a burst or FM that comes on,** three settings: what each has from its last use, as
  above, and the other modes, which end (A pp. 290 and 291)
- **a burst's source, back on the timer:** its period, if the cycles don't fit (A p. 288)

So does the load, at which dBm becomes Vpp (A p. 189).

A sweep and a burst share one trigger source (A p. 231)."""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Final

from beamfind.config import UnitConfig
from beamfind.generator.levels import Load, Setting, Settings, at_load
from beamfind.generator.types import InstrumentError
from beamfind.instruments._scpi_generator import SETTINGS, WORDS, ScpiGenerator
from beamfind.instruments._two_channels import (
    MODES,
    MOVES,
    SWING,
    TwoChannelRow,
    with_modes,
)
from beamfind.instruments.base import IdentitySequence, OutputState
from beamfind.sim.keysight33220a import SimKeysight33220A
from beamfind.transports.base import AmbiguousIO
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

_NUMBER = r"[+-]?\d\.\d+E[+-]\d{2}"  # A p. 178
_ENDLESS = 9.9e37  # a load of High Z, and a burst without an end (A pp. 189 and 226)
_SWITCH: Final = {"1": True, "0": False}
_SHAPES: Final = {"SIN": "sine", "SQU": "square", "RAMP": "ramp", "PULS": "pulse"}
_SHAPES |= {"DC": "dc", "NOIS": "noise", "USER": "arb"}
_LEVELS: Final = {"frequency", "amplitude", "offset", "high", "low"}
# What else a waveform has, each with its catalog entry.
_OWN: Final = {
    "square": {"square_duty": "source.square.duty"},
    "ramp": {"ramp_symmetry": "source.ramp.symmetry"},
    "pulse": {
        "pulse_width": "source.pulse.width",
        "pulse_duty": "source.pulse.duty",
        "pulse_leading": "source.pulse.edge",
    },
}
_HAS: Final = {
    shape: _LEVELS | ({*_OWN.get(shape, ())} - {"square_duty"})
    for shape in ("sine", "square", "ramp", "pulse")
} | {"dc": {"offset"}}
# A p. 179, and B p. 191. A 33210A doesn't know the questions for PM and FSK.
_MODES: Final = {
    "k33220a": MODES,
    "k33210a": {
        "sweep": MODES["sweep"],
        "burst": MODES["sweep"],
        "fm": ("sine", "square"),
    },
}
_TAKES: Final = {
    profile: {
        shape: has - {"burst_idle"} for shape, has in with_modes(_HAS, modes).items()
    }
    for profile, modes in _MODES.items()
}
_OTHERS: Final = {"k33220a": ("am", "pm", "fsk", "pwm"), "k33210a": ("am", "pwm")}
_SETTINGS: Final = SETTINGS | {
    "pulse_leading": ("source.pulse.edge", "edge"),
    "sweep_mode": ("trigger.source", "source"),
    "trigger_source": ("trigger.source", "source"),
    "fm": ("source.fm", "state"),
}
_WORDS: Final = WORDS | {
    "sweep_mode": {"auto": "IMMEDIATE", "manual": "BUS"},
    "trigger_source": {"timer": "IMMEDIATE", "manual": "BUS"},
}
# Of a sweep, which has IMM, and of FM, which has INT.
_SOURCES: Final = {"IMM": "internal", "INT": "internal"}
_SOURCES |= {"EXT": "external", "BUS": "manual"}
_STARTS: Final = _SOURCES | {"IMM": "timer"}  # of a burst
_SPACINGS: Final = {"LIN": "linear", "LOG": "logarithmic"}
_KINDS: Final = {"TRIG": "triggered", "GAT": "gated"}
# Of the second signal that FM goes by. Beamfind doesn't know the last two.
_FM_SHAPES: Final = {"SIN": "sine", "SQU": "square", "TRI": "triangle", "RAMP": "ramp"}
_FM_SHAPES |= {"NRAM": "negative_ramp", "NOIS": None, "USER": None}
# What a mode can have from its last use (``ScpiGenerator``). A burst rests at its start phase.
_AS_NEW: Final = {
    "sweep": (
        ("sweep_source", "trigger.source", {"source": "IMMEDIATE"}, ("internal",), _SOURCES),
    ),
    "burst": (
        ("burst_mode", "source.burst.mode", {"mode": "TRIGGERED"}, ("triggered",), _KINDS),
        ("trigger_source", "trigger.source", {"source": "BUS"}, ("manual",), _STARTS),
        ("burst_cycles", "source.burst.cycles", {"cycles": 1}, range(1, 50001), None),
        ("burst_phase", "source.burst.phase", {"phase": 0}, (0.0,), None),
    ),
    "fm": (
        ("fm_source", "source.fm.source", {"source": "INTERNAL"}, ("internal",), _SOURCES),
        ("fm_shape", "source.fm.shape", {"shape": "SINUSOID"},
         tuple(filter(None, _FM_SHAPES.values())), _FM_SHAPES),
    ),
}  # fmt: skip
_EDGES: Final = {"pulse_leading", "pulse_trailing"}
_MOVES: Final = MOVES | {
    "frequency": MOVES["frequency"] | _EDGES,
    "pulse_width": MOVES["pulse_width"] | _EDGES,
    "pulse_duty": MOVES["pulse_duty"] | _EDGES,
    "pulse_leading": {"pulse_trailing"},
    "fm_deviation": {"square_duty"},  # A p. 203
    **{
        f"sweep_{x}": MOVES[f"sweep_{x}"] | {"sweep_direction"}
        for x in ("start", "stop")
    },
}
# The settings behind which a -221 only says what else was adjusted. A sweep's ends push its
# marker (A p. 222), a mode that comes on fits what it has from its last use, and a burst
# that goes back to its timer gets the period that it takes.
# untested: k33220a-conflict-notes
_ADJUSTS: Final = {"shape", "frequency", "fm_deviation", "sweep_start", "sweep_stop"}
_ADJUSTS |= {"trigger_source", *MODES}
_POWER_ON = 128  # A p. 268
_KEY = " Turn it off with the generator's {} key."
_REAR = "is on that a signal at the rear panel starts."
_NOT_PEAKS: Final = {
    "modulation": "modulation is on, and AM may go past the levels that are shown."
    + _KEY.format("Mod"),
    "sweep": f"a sweep {_REAR}{_KEY.format('Sweep')}",
    "gated_burst": f"a burst is on that lasts as long as a gate is open.{_KEY.format('Burst')}",
    "endless_burst": f"a burst is on that never ends.{_KEY.format('Burst')}",
    "burst": f"a burst {_REAR}{_KEY.format('Burst')}",
    "range_hold": "the range is on hold, and the guide promises no accuracy then. Set Range"
    " to Auto under Utility > Output Setup at the generator.",  # A p. 66
}


@dataclass(frozen=True)
class KeysightRow(TwoChannelRow):
    profile: str
    names_modes: ClassVar[bool] = True
    # A pp. 173 and 332: as its attenuators switch, the voltage never goes past the setting.
    # untested: k33220a-live-levels
    levels_live: ClassVar[bool] = True
    burst_gap_s: ClassVar[float] = 200e-9  # A p. 227
    burst_min_hz: ClassVar[float] = 0.002001  # A p. 224
    timer_cycles: ClassVar[int] = 50_000  # as many as without it (A p. 226)
    sweeps_down: ClassVar[bool] = True  # A p. 217
    fm_rate_below: ClassVar[bool] = False
    digits: ClassVar[int] = 7
    steps_halve_peak: ClassVar[bool] = False  # it has none

    def may_change_now(self, settings: Settings) -> str:
        """It has no phase to set."""
        return super().may_change_now(settings).replace("phase, ", "")

    def minimum_amplitude(self, load: Load) -> float:
        """A pp. 182 and 347."""
        return at_load(self, 0.020, "high_z", load)

    def shortest_pulse(self, edges: list[float]) -> float:
        """A p. 194. At periods above 10 s it's longer, which the generator says itself."""
        return max(self.min_pulse_s, max(edges) / 0.625)


# A p. 181 and B p. 193 for the frequencies, A p. 224 and B p. 233 for a burst, A pp. 194 and
# 196 and B pp. 206 and 208 for a pulse. Owners' programs look for Agilent's name on both, and
# B has Keysight's. usb.ids has both USB IDs. B p. 154 prints the 33220A's for a 33210A.
# untested: k33220a-usb-id
# untested: k33220a-names
_ROWS = tuple(
    KeysightRow(
        idn_maker=maker,
        idn_model=model,
        pid=pid,
        name_seen=(maker, model) == ("Agilent Technologies", "33220A"),
        bench_checked=frozenset(),
        channels=("CH1",),
        source_ohms=50,
        open_peak_v=10,
        load_range=(1, 10000),
        resolution_v=0.0001,
        profile=f"k{model.lower()}",
        from_manual=True,
        shape_max_hz={"sine": sine, "square": sine, "ramp": ramp, "pulse": 5e6},
        steps=(),
        min_pulse_s=width,
        min_edge_s=edge,
        fm_max_hz=20e3,
        burst_max_hz=burst,
    )
    for model, pid, sine, ramp, width, edge, burst in (
        ("33220A", "0407", 20e6, 200e3, 20e-9, 5e-9, 6e6),
        ("33210A", "1507", 10e6, 100e3, 40e-9, 20e-9, 3e6),
    )
    for maker in ("Agilent Technologies", "Keysight Technologies")
)


class Keysight33220A(ScpiGenerator):
    model = "keysight33220a"
    # A p. 135: all three are live from the start. A p. 348 has VXI-11 for the network.
    # untested: k33220a-network
    # untested: k33220a-gpib
    reached_by = (
        Usbtmc(untried=True),
        Vxi11(untried=True),
        Vxi11(behind_adapter=True, untried=True),
    )
    models = _ROWS
    vid = "0957"
    catalog_file = "keysight33220a.json"
    family_label = "Keysight 33210A/33220A"
    checked_text = None
    untested_sentence = "Stay within reach of its Output key."
    unsure = (
        "whether everything that it adjusts by itself reads back as its guide says, and"
        " whether it takes a turn-off during a long sweep"
    )
    bench_sheet = "keysight33220a"
    guide = "Its guide"
    number = _NUMBER
    switch = _SWITCH
    sources = _SOURCES
    spacings = _SPACINGS
    fm_shapes = _FM_SHAPES
    sweep_source = "trigger.source"
    as_new = _AS_NEW
    settings = _SETTINGS
    words = _WORDS
    high_z = "INF"
    moves = _MOVES
    leaves = "other modulation and noise"
    instead = ScpiGenerator.instead | {
        "phase": "Its phase is only for one with option 001.",
        "pulse_trailing": "Both edges of its pulse take the same time: give pulse_leading.",
        "pulse_hold": "Choose Width or Dty Cyc for a pulse at its panel: that one stays when"
        " the frequency changes.",
        "pulse_delay": "Leave it out.",
    }
    off_only = ("shape", "polarity", "sweep", "sweep_mode")
    off_only += ("burst", "burst_mode", "trigger_source", "fm", "fm_source", "fm_shape")
    not_peaks = _NOT_PEAKS
    turn_off = ""  # each of them says how
    no_peaks = ("noise", "arb")
    # untested: k33220a-inverted-offset
    inverted_offset = (  # A p. 67, B p. 82
        (
            "By its guide the offset stays, but on another maker's generator, whose guide says"
            " the same, an owner measured that it turns over too."
        ),
        "nobody has checked where it goes",
    )
    inverted_way = (
        ' For pulses that go down from a level, such as from 3.3 V to 0 V, use shape="pulse"'
        " with a high of 3.3, a low of 0 and the rest of the duty cycle: 90 in place of 10."
    )
    waveform_first = True
    approval_caveat = (  # A pp. 66 and 188
        "Only Beamfind limits the levels. As the output switches on or off, there can be"
        " glitches for about a millisecond. If the generator's own protection turns the"
        " output off, Beamfind sees that it's off, but not why."
    )
    locks_panel = False  # its locks are refused in the catalog
    settle_s = 0.2  # a new waveform typically takes 0.11 s (A p. 348)
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a 33210A or 33220A but a stop's last"
        " resort, since nobody has seen what one does there"
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._kept: list[InstrumentError] = []  # read, and not yet told

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimKeysight33220A:
        return SimKeysight33220A(
            serial=unit.instrument_serial or "1234567", clock=clock
        )

    @property
    def modes(self) -> Mapping[str, tuple[str, ...]]:
        return _MODES[self._row.profile]

    @property
    def takes(self) -> Mapping[str, set[str]]:
        return _TAKES[self._row.profile]

    def at(self, channel: str) -> dict[str, Any]:
        """Its commands name no channel."""
        return {}

    # Answers

    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        on = self._word(ctx, "output.state", _SWITCH)
        return {True: "on", False: "off"}.get(on, "unknown")

    def output_entry(self, entry_id: str, args: Mapping[str, Any]) -> str | None:
        return "CH1" if entry_id == "output.state" else None

    def output_state(self, reply: str, channel: str) -> OutputState:
        return {"1": "on", "0": "off"}.get(reply, "unknown")

    def read_settings(self, ctx: SequenceContext, channel: str) -> Settings:
        ohms = self._number(ctx, "output.load", channel)
        load = "high_z" if ohms == _ENDLESS else ohms
        units = {"VPP": "Vpp", "VRMS": "Vrms", "DBM": "dBm"}
        polarities = {"NORM": "normal", "INV": "inverted"}
        settings: Settings = {
            "load": load,
            "unit": self._word(ctx, "source.unit", units),
            "polarity": self._word(ctx, "output.polarity", polarities),
        }
        settings |= self._wave(ctx, channel) | self._modulation(ctx, channel)
        for name in SWING & settings.keys():  # without leftovers such as 4e-17
            if settings[name] is not None:
                settings[name] = round(settings[name], 9) + 0.0
        settings |= self._sweep(ctx, channel) | self._burst(ctx, channel)
        held = {"1": False, "0": True}
        return settings | {"range_hold": self._word(ctx, "source.range", held)}

    def _wave(self, ctx: SequenceContext, channel: str) -> Settings:
        """A waveform with its frequency and levels, or nothing of it."""
        nothing = dict.fromkeys(("shape", "frequency", "amplitude", "offset"))
        shape = self._word(ctx, "source.function", _SHAPES)
        if shape is None or shape in self.no_peaks:
            return nothing | {"shape": shape}
        offset = self._number(ctx, "source.offset", channel)
        if shape == "dc" and offset is not None:  # it has no swing
            return {"shape": shape, "amplitude": 0.0, "offset": offset}
        settings: Settings = {
            "shape": shape,
            "frequency": self._number(ctx, "source.frequency", channel),
            "amplitude": self._number(ctx, "source.amplitude", channel),
            "offset": offset,
        }
        if None in settings.values():
            return nothing
        for name in ("high", "low"):
            settings[name] = self._number(ctx, f"source.{name}", channel)
        for name, entry in _OWN.get(shape, {}).items():
            settings[name] = self._number(ctx, entry, channel)
        if shape == "pulse":
            settings["pulse_trailing"] = settings["pulse_leading"]  # A p. 73
            settings["pulse_hold"] = self._pulse_keeps(ctx)
        return settings

    # untested: k33220a-older-firmware
    def _pulse_keeps(self, ctx: SequenceContext) -> str | None:
        """What a pulse keeps as its frequency changes."""
        kept = {"WIDT": "width", "DCYC": "duty"}
        try:
            return self._word(ctx, "source.pulse.hold", kept)
        except AmbiguousIO as error:
            name = self.unit.name
            error.add_note(
                f"{name} may not know that question, which Beamfind asks only while it's on a"
                " pulse. Choose another waveform at the generator, then use"
                f" {name}_output_off."
            )
            raise

    def _modulation(self, ctx: SequenceContext, channel: str) -> Settings:
        """Which kind is on. Only FM has any more to it."""
        kinds = _OTHERS[self._row.profile]
        on = {kind: self._word(ctx, f"modulation.{kind}", _SWITCH) for kind in kinds}
        fm = self._word(ctx, "source.fm", _SWITCH)
        if None in (fm, *on.values()):
            return {"modulation": None, "fm": None}
        if not fm:
            return {"modulation": next(filter(on.get, on), False), "fm": False}
        return self._fm(ctx, channel)

    def _burst(self, ctx: SequenceContext, channel: str) -> Settings:
        """As ``_sweep``. Its timer can be None by itself."""
        if not (on := self._word(ctx, "source.burst", _SWITCH)):
            return {"burst": on}
        kind = self._word(ctx, "source.burst.mode", _KINDS)
        source = self._word(ctx, "trigger.source", _STARTS)
        cycles = self._number(ctx, "source.burst.cycles", channel)
        if None in (kind, source, cycles):
            return {"burst": None}
        settings: Settings = {
            "burst": True,
            "burst_mode": kind,
            "trigger_source": source,
        }
        if kind == "gated":  # which has no use for the rest (A p. 225)
            return settings
        settings["burst_cycles"] = "infinite" if cycles == _ENDLESS else int(cycles)
        if source == "timer":
            timer = self._number(ctx, "source.burst.period", channel)
            settings["trigger_timer"] = timer
        return settings

    def power_on(self, ctx: SequenceContext) -> str | None:
        return self._word(ctx, "system.power_on", {"0": "default", "1": "last"})

    def read_errors(
        self, ctx: SequenceContext, connecting: bool
    ) -> list[InstrumentError]:
        """Their list says nothing of a power-on. Behind an adapter, whose link doesn't notice
        one either, the event register does. Reading clears it, so an answer that can't be read
        may have been the only word of one, and counts as one."""
        kept, self._kept = self._kept, []
        if self.unit.link is not None:
            found = self._ask(ctx, "common.esr", r"[+-]?\d+")
            cycled = found is None or int(found[0]) & _POWER_ON
            if cycled and not connecting:
                ctx.restarted()
        return kept + super().read_errors(ctx, connecting)

    # What goes out

    def _adjusted(self, ctx: SequenceContext, what: str) -> None:
        """What it adjusted to a new setting is a note. Any other error is still an error."""
        for error in self.read_errors(ctx, False):
            if error.text.lstrip().startswith("-221,"):
                ctx.note(
                    f"{self.unit.name} fitted something to the new {what}: {error.text}"
                )
            else:
                self._kept.append(error)

    def set_load(self, ctx: SequenceContext, channel: str, load: Load) -> None:
        """At High Z it changes dBm to Vpp (A p. 189)."""
        super().set_load(ctx, channel, load)
        self._adjusted(ctx, "load")

    def write_setting(
        self,
        ctx: SequenceContext,
        channel: str,
        name: str,
        value: Setting,
        current: Settings,
    ) -> set[str]:
        moved = super().write_setting(ctx, channel, name, value, current)
        if name in _ADJUSTS:
            self._adjusted(ctx, name)
        return moved

    def comes_first(self, changes: dict[str, Setting], current: Settings) -> str | None:
        """A burst that comes on would cut a frequency that's too high for it."""
        first = super().comes_first(changes, current)
        fast = (current.get("frequency") or 0.0) > self._row.burst_max_hz
        if first == "burst" and fast and "frequency" in changes:
            return "frequency"
        return first

    def _pulse_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        """Both edges take the same time."""
        if (edge := changes.get("pulse_leading")) is not None:
            settings = settings | {"pulse_trailing": edge}
        return super()._pulse_problem(changes, settings)

    # untested: k33220a-steps
    def setting_matches(self, name: str, value: Setting, after: Settings) -> bool:
        """A pulse's width has steps of 10 ns (A p. 346), and so its duty cycle has some."""
        steps = {
            "pulse_width": 5e-9,
            "pulse_duty": 5e-7 * (after.get("frequency") or 0),
        }
        actual = after[name]
        if name in steps and None not in (actual, value):
            return abs(actual - value) <= max(steps[name], 1e-6 * value) * 1.001
        return super().setting_matches(name, value, after)

    def rests(self, channel: str, settings: Settings) -> str | None:
        # untested: k33220a-burst-rests
        if settings.get("sweep") and settings.get("sweep_mode") == "manual":  # A p. 104
            start = settings["sweep_start"]
            return (
                f"Between sweeps {channel} goes on with its signal at {start:.10g} Hz."
            )
        return super().rests(channel, settings)

    # untested: k33220a-off-in-a-sweep
    def send_trigger(self, ctx: SequenceContext, channel: str) -> None:
        """A p. 232. It does nothing with another source than the one that Beamfind chose."""
        settings = self._sweep(ctx, channel) | self._burst(ctx, channel)
        self.waiting(channel, settings)
        ctx.send("common.trg", {})
        if self.output_now(ctx, channel) == "off":
            ctx.note(f"{channel} is off, so nothing of it comes out.")

    # The front and the rear panel

    # untested: k33220a-panel
    def panel_stop(self) -> str:
        """A pp. 3, 66 and 254."""
        return (
            "If the keys do nothing, press Local, which is the Graph key and gives the panel"
            " back. Then press Output only if it's lit: it toggles, and dark means OFF. If"
            " unsure, switch off the generator."
        )

    # untested: k33220a-sync-after-off
    def _sockets(self) -> dict[str, tuple[str, str]]:
        """A pp. 68, 119 and 347. No page says that the Sync signal stops with the output."""

        def to(key: str) -> str:
            return f" (to {wired})" if (wired := self.unit.wiring.get(key)) else ""

        pulses, too = "may give logic pulses", "with the output off too"
        return {
            "SYNC": (f"Sync at the front{to('SYNC')} {pulses} {too}", "up to 5 V"),
            "TRIGGER_OUT": (
                (
                    f"Trig In/Out at the back{to('TRIGGER_OUT')} {pulses} {too}, if somebody"
                    " turned that on"
                ),
                "about 3 V",
            ),
            "CLOCK_OUT": (
                (
                    f"10 MHz Out at the back{to('CLOCK_OUT')}, which comes with option 001,"
                    f" gives a clock {too}"
                ),
                "0.63 Vpp",
            ),
        }

    def fixed_outputs(self) -> dict[str, str]:
        return {
            key: f"{text}: {volts}. Beamfind doesn't switch it."
            for key, (text, volts) in self._sockets().items()
        }

    def always_live(self) -> list[str]:
        return [text for text, _ in self._sockets().values()]
