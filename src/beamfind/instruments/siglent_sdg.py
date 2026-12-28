"""Siglent's SDG2000X and SDG1000X generators. Nobody on the project owns one.

Every command is from Siglent's SDG Series Programming Guide PG02_E05C (PG). What holds at
the panel is from the user manuals (UM), and the figures are from the data sheets (DS), the
SDG2000X's first and then the SDG1000X's where their pages differ.

It takes the nearest that it can do to what's asked, and says nothing. So Beamfind sends no
value outside the data sheet's ranges, sends one setting at a time and reads the channel
after each. A setting can also get lost behind one that still runs, and the question in
between prevents that.

It sweeps and gives bursts, by itself or on request, and has FM by its inner source. Its other
modes are only read.

Each answer starts with its question's header, and with that its channel. One that names
another channel, anywhere in it, counts for nothing, and so does one without the output's
state or a level in the guide's form. Whatever else is missing is unknown by itself, and a
note says so."""

import re
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Context
from itertools import pairwise
from math import radians
from typing import Any, ClassVar, Final

from beamfind.catalog.scpi import render
from beamfind.config import UnitConfig
from beamfind.generator.levels import Load, Setting, Settings, at_load
from beamfind.generator.types import InstrumentError
from beamfind.instruments._two_channels import (
    MOVES,
    TwoChannelGenerator,
    TwoChannelRow,
)
from beamfind.instruments.base import IdentitySequence, ModelRow, OutputState, ToolError
from beamfind.sim.siglent_sdg import SimSiglentSDG
from beamfind.transports.base import AmbiguousIO
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.words import listed
from beamfind.workers import SequenceContext

_NUMBER = r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]\d+)?)"
# untested: sdg-output-word
# PG pp. 15 and 16. Newer firmware adds what the output does at power-on, which has nothing
# to do with what it does now.
_OUTPUT = r"(ON|OFF),LOAD,(HZ|\d+)(?:,POWERON_STATE,\w+)?,PLRT,(NOR|INVT)"
# Nor does it matter what stands behind an OFF, but for an ON or a second state.
_MORE = r"(?!.*,\s*(?:ON|STATE)\b)(?:,.*)?"
# What the answer to BSWV? has for each waveform (PG pp. 17 to 19).
_LEVELS = "FRQ AMP OFST HLEV LLEV"
_WAVES: Final = {
    "SINE": f"{_LEVELS} PHSE",
    "SQUARE": f"{_LEVELS} PHSE DUTY",
    "RAMP": f"{_LEVELS} PHSE SYM",
    "PULSE": f"{_LEVELS} DUTY WIDTH RISE FALL DLY",
    "DC": "OFST",
}
_NO_PEAKS: Final = ("noise", "arb", "prbs", "iq")
# Each value's name for configure, and its unit in the answer.
_VALUES: Final = {
    "FRQ": ("frequency", "HZ"),
    "AMP": ("amplitude", "V"),
    "OFST": ("offset", "V"),
    "HLEV": ("high", "V"),
    "LLEV": ("low", "V"),
    "PHSE": ("phase", ""),
    "SYM": ("ramp_symmetry", ""),
    "DUTY": ("duty", ""),
    "WIDTH": ("pulse_width", ""),
    "RISE": ("pulse_leading", "S"),
    "FALL": ("pulse_trailing", "S"),
    "DLY": ("pulse_delay", ""),
}
# What can be set of each: a pulse's duty cycle, but not a square's.
_TAKES: Final = {
    shape.lower(): {_VALUES[key][0] for key in keys.split()} - {"duty"}
    for shape, keys in _WAVES.items()
}
_TAKES["pulse"].add("pulse_duty")
# UM pp. 70 and 75 and DS p. 10 have these and stored waveforms. The others only take it off.
_SWEPT: Final = ("sine", "square", "ramp")
_MODES: Final = {"sweep": _SWEPT, "burst": (*_SWEPT, "pulse"), "fm": _SWEPT}
# What an approval lets change while one is on. The rest is refused then.
_MAY_CHANGE: Final = {
    "sweep": "levels, phase, symmetry and sweep settings",
    "burst": "levels, frequency, symmetry, burst and pulse settings",
    "fm": "levels, frequency, phase, symmetry and FM settings",
}
_CALLED: Final = {"sweep": "the sweep", "burst": "the burst", "fm": "FM"}
_PARTS: Final = {
    "sweep": {f"sweep_{x}" for x in ("start", "stop", "time", "spacing", "mode")},
    "burst": {"burst_mode", "burst_cycles", "trigger_source", "trigger_timer"},
    "fm": {"fm_source", "fm_shape", "fm_frequency", "fm_deviation"},
}
for _mode, _shapes in _MODES.items():
    for _shape, _takes in _TAKES.items():
        _takes |= {_mode} | (_PARTS[_mode] if _shape in _shapes else set())
_WORDS: Final = {
    "shape": {shape.lower(): shape for shape in _WAVES},
    "polarity": {"normal": "NOR", "inverted": "INVT"},
    "sweep_spacing": {"linear": "LINE", "logarithmic": "LOG"},
    "sweep_mode": {"auto": "INT", "manual": "MAN"},
    "burst_mode": {"triggered": "NCYC"},
    "trigger_source": {"timer": "INT", "manual": "MAN"},
    "fm_source": {"internal": "INT"},
    "fm_shape": {"sine": "SINE", "square": "SQUARE", "triangle": "TRIANGLE"}
    | {"ramp": "UPRAMP", "negative_ramp": "DNRAMP"},
}
# A sweep's middle is the plain frequency, and a burst's start the plain phase, as owners read.
_MOVES: Final = MOVES | {
    "shape": MOVES["shape"] | {"sweep", "burst", "fm", "modulation"},
    "fm": {"modulation"},
    "burst": {"phase"},
    "sweep_mode": {"sweep_source"},
    **{x: {"frequency", "square_duty"} for x in ("sweep", "sweep_start", "sweep_stop")},
}
_INSTEAD: Final = TwoChannelGenerator.instead | {
    **dict.fromkeys(("sweep_center", "sweep_span"), "Give sweep_start and sweep_stop."),
    **dict.fromkeys(("sweep_hold", "sweep_return", "burst_delay"), "Leave it out."),
    **dict.fromkeys(("trigger_slope", "trigger_output"), "Leave it out."),
}
# What the answer may have beside them.
_BESIDE: Final = {"WVTP", "PERI", "AMPVRMS", "AMPDBM", "MAX_OUTPUT_AMP"}
# With what on the levels that it shows aren't the signal's peaks, and why.
_NOT_PEAKS: Final = {
    # untested: sdg-am-refused
    "modulation": "modulation is on, and AM may go past the levels that are shown",
    "sweep": "a sweep is on that a signal at the rear panel starts",
    "gated": "a burst is on that lasts as long as a gate is open",
    "endless": "a burst is on that never ends",
    "burst": "a burst is on that a signal at the rear panel starts",
    "harmonics": "harmonics are on, and they come on top of the levels that are shown",
    "combined": "Wave Combine is on, and it adds the other channel's signal",
}
_COUPLED: Final = {
    "TRACE": "tracking",
    "FCOUP": "frequency coupling",
    "PCOUP": "phase coupling",
    "ACOUP": "amplitude coupling",
}
_SOURCES: Final = {"INT": "internal", "EXT": "external", "MAN": "manual"}
_STARTS: Final = _SOURCES | {"INT": "timer"}  # of a burst
# A sweep's parts by their words in the answer, and what each can say (PG pp. 25 and 26).
_SWEEP: Final = {
    "START": ("sweep_start", "HZ"),
    "STOP": ("sweep_stop", "HZ"),
    "TIME": ("sweep_time", "S"),
    "SWMD": ("sweep_spacing", {"LINE": "linear", "LOG": "logarithmic", "STEP": "step"}),
    "DIR": ("sweep_direction", {"UP": "up", "DOWN": "down", "UP_DOWN": "up and down"}),
    "TRSR": ("sweep_source", _SOURCES),
}
# What a burst can have from its last use, and what goes out against it. In this order, since a
# gate lets no number of cycles be set. It waits for a trigger, unless the call says more.
# untested: sdg-burst-set-back
_NOT_AGAIN: Final = (
    ("burst_mode", lambda now: now == "gated", "burst.mode", {"mode": "NCYC"}),
    ("burst_cycles", lambda now: now == "infinite", "burst.cycles", {"cycles": 1}),
    ("trigger_source", lambda now: now != "manual", "burst.source", {"source": "MAN"}),
    ("burst_count", lambda now: (now or 1) > 1, "burst.count", {"count": 1}),
    ("burst_delay", bool, "burst.delay", {"delay": 0}),
)
_FITS: Final = {"burst", "burst_cycles", "trigger_timer", "frequency"}  # one another
# What else the answers of a mode that's on have (PG pp. 21 to 26 and 47). A trigger output or
# a marker that's ON moves no level. A new word that's ON may.
_CARRIER: Final = _VALUES.keys() | _BESIDE | {"CARR"}
_ALSO: Final = {"TRMD", "EDGE"}
_SWEEPS: Final = _SWEEP.keys() | _ALSO | {"CENTER", "SPAN", "SYM", "IDLE_FREQ"}
_SWEEPS |= {"MARK_STATE", "MARK_FREQ", "STARTTIME", "ENDTIME", "BACKTIME"}
_BURSTS: Final = _ALSO | {"GATE_NCYC", "PRD", "STPS", "TRSR", "DLAY", "PLRT", "TIME"}
_BURSTS |= {"COUNT", "COUNTER"}
# Each setting's catalog entry, and its argument's name there.
_SETTINGS: Final = {
    "shape": ("wave.shape", "shape"),
    "polarity": ("output.polarity", "polarity"),
    "ramp_symmetry": ("wave.symmetry", "symmetry"),
    "pulse_width": ("wave.width", "width"),
    "pulse_duty": ("wave.duty", "duty"),
    "pulse_leading": ("wave.rise", "rise"),
    "pulse_trailing": ("wave.fall", "fall"),
    "pulse_delay": ("wave.delay", "delay"),
    **{
        name: (f"wave.{name}", name)
        for name in ("frequency", "amplitude", "offset", "high", "low", "phase")
    },
    "sweep": ("sweep.state", "state"),
    "sweep_mode": ("sweep.source", "source"),
    **{f"sweep_{x}": (f"sweep.{x}", x) for x in ("start", "stop", "time", "spacing")},
    "burst": ("burst.state", "state"),
    "burst_mode": ("burst.mode", "mode"),
    "burst_cycles": ("burst.cycles", "cycles"),
    "trigger_source": ("burst.source", "source"),
    "trigger_timer": ("burst.period", "period"),
    "fm": ("modulation.state", "state"),
    **{name: (name.replace("_", "."), name[3:]) for name in _PARTS["fm"]},
}


@dataclass(frozen=True)
class SDGRow(TwoChannelRow):
    profile: str
    fm_max_hz: float
    names_modes: ClassVar[bool] = True
    may_change: ClassVar[str] = "levels, frequency, phase, symmetry and pulse settings"
    # untested: sdg-load-rounding
    # An owner's SDG2042X showed six digits.
    odd_load_v: ClassVar[str] = "0.0003"
    # untested: sdg-5v-above-step
    # And it kept every level inside 5 V where the amplitude halves (DS p. 9).
    steps_halve_peak: ClassVar[bool] = True

    def may_change_now(self, settings: Settings) -> str:
        on = [text for mode, text in _MAY_CHANGE.items() if settings.get(mode)]
        return on[0] if on else self.may_change

    def minimum_amplitude(self, load: Load) -> float:
        """DS p. 9 halves the 2 mVpp at 50 ohms. An owner's SDG2042X showed no less than 2
        at any load, so its series keeps that."""
        # untested: sdg-2mv-at-50
        if self.profile == "sdg2000x":
            return 0.002
        return at_load(self, 0.002, "high_z", load)

    def load_problem(self, load: float) -> str | None:
        """An owner's SDG2042X cut the rest off."""
        return "load must be whole ohms" if load % 1 else None

    def shortest_pulse(self, edges: list[float]) -> float:
        """An owner's SDG2042X kept the gap behind a pulse as long as half of both whole
        edges. The pulse itself gets the gap's limit here."""
        # untested: sdg-pulse-gap
        return max(self.min_pulse_s, 0.625 * sum(edges))


# DS pp. 7 to 9 for the ranges, and UM pp. 107 and 102 for the load. An owner read steps of 0.1 mV.
# Owners have seen all three USB IDs, two of them on an SDG2122X. Which model has which
# isn't known, so each stands for all (``rows_for_pid``).
# untested: sdg-usb-ids
_ROWS = tuple(
    SDGRow(
        idn_maker="Siglent Technologies",
        idn_model=model,
        pid=pid,
        name_seen=model in ("SDG2042X", "SDG2122X"),
        bench_checked=frozenset(),
        channels=("CH1", "CH2"),
        source_ohms=50,
        open_peak_v=10,
        load_range=(50, 100000),
        resolution_v=0.0001,
        profile=profile,
        fm_max_hz=1e6 if profile == "sdg2000x" else 20e3,
        from_manual=True,
        shape_max_hz={
            "sine": sine,
            "square": min(sine, square),
            "ramp": ramp,
            "pulse": pulse,
        },
        steps=((halves, 10.0),),
        min_pulse_s=width,
        min_edge_s=edge,
    )
    for profile, square, ramp, pulse, halves, width, edge, models in (
        (
            *("sdg2000x", 25e6, 1e6, 25e6, 20e6, 16.3e-9, 8.4e-9),
            {"SDG2042X": ("ee38", 40e6), "SDG2082X": ("ee38", 80e6)}
            | {"SDG2122X": ("1102", 120e6)},
        ),
        (
            *("sdg1000x", 60e6, 500e3, 12.5e6, 10e6, 32.6e-9, 16.8e-9),
            {"SDG1032X": ("1103", 30e6), "SDG1062X": ("1103", 60e6)},
        ),
    )
    for model, (pid, sine) in models.items()
)


class SiglentSDG(TwoChannelGenerator):
    model = "siglent_sdg"
    # untested: sdg-network-first
    reached_by = (Vxi11(untried=True), Usbtmc(untried=True))
    models = _ROWS
    vid = "f4ec"
    catalog_file = "siglent_sdg.json"
    family_label = "Siglent SDG"
    checked_text = None
    untested_sentence = "Stay within reach of its Output keys."
    # untested: sdg-network-first
    # untested: sdg-off-gap
    unsure = (
        "whether its USB connection holds up, and whether it takes every command that comes"
        " close behind another"
    )
    bench_sheet = "siglent-sdg"
    settings = _SETTINGS
    words = _WORDS
    high_z = "HZ"
    takes = _TAKES
    # untested: sdg-shape-off-only
    # untested: sdg-polarity-off-only
    # untested: sdg-sweep-off-only
    # A new waveform or polarity can jump: DC has an offset of its own, a pulse a delay, and
    # where an offset goes when the output is inverted isn't known. A sweep or a burst comes
    # on as it was last used, which nobody has approved.
    off_only = ("shape", "polarity", "sweep", "sweep_mode")
    off_only += ("burst", "burst_mode", "trigger_source", "fm", "fm_source", "fm_shape")
    moves = _MOVES
    instead = _INSTEAD
    leaves = "other modulation and noise"
    not_peaks = _NOT_PEAKS
    no_peaks = _NO_PEAKS
    menus = ("Utility > CH Copy Coupling", "Utility > Output Setup")
    # untested: sdg-inverted-offset
    inverted_offset = (
        "By the user manual the offset stays, and an owner measured that it turns over too.",
        "the user manual and an owner disagree on where it goes",
    )
    # untested: sdg-harmonics-unread
    # The last one that didn't answer the question for harmonics.
    _silent = None
    _answers = None  # the last one that did answer it, whose later silence is a fault
    # The channel and what it read right before its last sweep or burst came on
    _came_on = "", {}
    locks_panel = False  # PG p. 59 has the only such command for another series
    # untested: sdg-off-gap
    # An owner's SDG2042X took up to 0.26 s for its switch, which has a relay.
    off_gap_s = 0.3
    waveform_first = True
    # UM p. 126
    approval_caveat = (
        "Only Beamfind limits the levels. If the generator's own protection turns the"
        " output off, Beamfind sees that it's off, but not why."
    )
    identity_sequence = IdentitySequence()
    # untested: sdg-network-first
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to an SDG but a stop's last resort,"
        " since an owner's refused the clear"
    )

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimSiglentSDG:
        return SimSiglentSDG(serial=unit.instrument_serial, clock=clock)

    # untested: sdg-usb-ids
    @classmethod
    def rows_for_pid(cls, pid: str) -> tuple[ModelRow, ...]:
        return cls.models if pid.lower() in cls.pids() else ()

    # Answers

    def _ask(
        self, ctx: SequenceContext, entry: str, form: str, channel: str | None = None
    ) -> re.Match[str] | None:
        """What stands behind the question's own header, or None if that hasn't this form."""
        args = {} if channel is None else {"n": int(channel[2:])}
        reply = ctx.query(entry, args)
        asked = render(ctx._form(entry, "query"), args)
        found = re.fullmatch(f"{re.escape(asked.removesuffix('?'))} {form}", reply)
        if found is None or re.search("C[12]:", reply[1:]):
            self._odd(ctx, asked, reply)
            return None
        return found

    def _odd(self, ctx: SequenceContext, asked: str, reply: str) -> None:
        ctx.note(
            f"{self.unit.name} answered {asked} with {reply!r}. Siglent's guide has no such"
            " answer, so nothing in it counts."
        )

    def _partly(
        self, ctx: SequenceContext, asked: str, unread: list[str], left: list[str]
    ) -> None:
        """Once in a call, which may read a channel several times."""
        has = [f"no {listed(unread)} that Beamfind can read"] if unread else []
        has += [f"{','.join(left)} in it, which Beamfind doesn't know"] if left else []
        note = f"{self.unit.name}'s answer to {asked} has {', and '.join(has)}. The rest counts."
        if has and note not in ctx._notes:
            ctx.note(note)

    @staticmethod
    def _pairs(
        said: str | None, names: Collection[str]
    ) -> tuple[dict[str, str], list[str]]:
        """The value right behind each of ``names``, and the words that are left over. For
        a name that's there twice the value is empty."""
        words = [word.strip() for word in said.split(",")] if said else []
        behind = pairwise(["", *words])
        left = [word for last, word in behind if not {last, word} & {*names}]
        pairs = {name: value for name, value in pairwise(words) if name in names}
        return {n: v if words.count(n) == 1 else "" for n, v in pairs.items()}, left

    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        reply = ctx.query("output.state", {"n": int(channel[2:])})
        return self.output_state(reply, channel)

    def output_entry(self, entry_id: str, args: Mapping[str, Any]) -> str | None:
        return f"CH{args['n']}" if entry_id == "output.state" else None

    def output_state(self, reply: str, channel: str) -> OutputState:
        found = re.fullmatch(f"C{channel[2:]}:OUTP {_OUTPUT}", reply)
        return {"ON": "on", "OFF": "off"}[found[1]] if found else "unknown"

    def read_settings(self, ctx: SequenceContext, channel: str) -> Settings:
        output = self._ask(ctx, "output.state", _OUTPUT, channel)
        load = polarity = None
        if output is not None:
            load = "high_z" if output[2] == "HZ" else int(output[2])
            polarity = {"NOR": "normal", "INVT": "inverted"}[output[3]]
        settings = {"load": load, "unit": "Vpp", "polarity": polarity}
        found = self._ask(ctx, "wave", "(.+)", channel)
        pairs, left = self._pairs(found and found[1], _VALUES.keys() | _BESIDE)
        wave = self._wave(pairs, left)
        settings |= wave
        if found and wave["shape"] is None:
            self._odd(ctx, f"C{channel[2:]}:BSWV?", found.string)
        elif found and wave["shape"] not in _NO_PEAKS:
            unread = [name for name, value in wave.items() if value is None]
            self._partly(ctx, f"C{channel[2:]}:BSWV?", unread, left)
        if settings["shape"] == "sine":  # with another one no answer may come
            settings["harmonics"] = self._harmonics(ctx, channel)
        settings |= self._modulation(ctx, channel)
        settings |= self._sweep(ctx, channel) | self._burst(ctx, channel)
        found = self._ask(ctx, "combine", f"(ON|OFF){_MORE}", channel)
        settings["combined"] = found and found[1] == "ON"
        found = self._ask(ctx, "phase.mode", "(PHASE-?LOCKED|INDEPENDENT)")
        settings["phase_mode"] = found and found[1].replace("-", "_").lower()
        return settings

    def _harmonics(self, ctx: SequenceContext, channel: str) -> bool | None:
        """An owner's SDG2042X gave no answer to this one. That costs the connection, and
        then a turn-off, so the same one with the same firmware isn't asked again."""
        # untested: sdg-harmonics-unread
        now = ctx.unit.identity
        if self._silent == now:
            return None
        self._silent = None
        name = self.unit.name
        try:
            found = self._ask(ctx, "harmonics", ",?HARMSTATE,(ON|OFF)(?:,.+)?", channel)
        except AmbiguousIO as error:
            if error.phase == "read" and self._answers != now:
                self._silent = now
                error.add_note(
                    f"{name} may not know that question. After {name}_output_off, Beamfind"
                    " goes on without it."
                )
            raise
        if found is not None:
            self._answers = now
        return found and found[1] == "ON"

    # untested: sdg-harmonics-unread
    def unseen(self, channel: str, settings: Settings) -> str | None:
        if self._silent is None or settings["shape"] != "sine":
            return None
        return (
            f"Beamfind can't read whether {channel}'s harmonics are on, which would go past"
            " these levels. Check the generator's screen first: Waveforms > Sine > Harmonic."
        )

    @staticmethod
    def _wave(pairs: Mapping[str, str], left: list[str]) -> Settings:
        """A waveform's values, or none if one that the levels hang on is missing or hasn't
        its unit, or if something new is on. Any other one is None by itself then."""
        nothing = dict.fromkeys(("shape", "frequency", "amplitude", "offset"))
        shape = pairs.get("WVTP", "")
        if shape.lower() in _NO_PEAKS:
            return nothing | {"shape": shape.lower()}
        if shape not in _WAVES or "ON" in left:
            return nothing
        settings: Settings = {"shape": shape.lower()}
        for key in _WAVES[shape].split():
            name, unit = _VALUES[key]
            found = re.fullmatch(_NUMBER + unit, pairs.get(key, ""))
            if found is None and key in _LEVELS.split():
                return nothing
            settings[name] = found and float(found[1])
            if unit == "V":  # an owner's had leftovers such as 2.22045e-16
                settings[name] = round(settings[name], 9) + 0.0
        if shape == "DC":  # it has no swing
            return settings | {"amplitude": 0.0}
        if settings.get("phase"):
            settings["phase"] = round(radians(settings["phase"]), 6)
        if "duty" in settings:
            settings[f"{settings['shape']}_duty"] = settings.pop("duty")
        return settings

    def _modulation(self, ctx: SequenceContext, channel: str) -> Settings:
        """Its source and its kind, which stands before STATE in the guide (PG p. 24) and
        after it by what owners read."""
        form = rf"(?:STATE,OFF{_MORE}|(?:(\w+),)?STATE,ON,((\w+),.+))"
        found = self._ask(ctx, "modulation", form, channel)
        if found is None or found[2] is None:
            return dict.fromkeys(("modulation", "fm"), found and False)
        source = re.search(r",SRC,(\w+)", found[2])
        said = source and _SOURCES.get(source[1], source[1])
        kind = (found[1] or found[3]).lower()
        settings = {"modulation": kind, "modulation_source": said}
        settings["fm"] = None if kind == "fm" else False  # one from outside runs too
        own, whole, carrier = found[2].partition(",CARR,")
        parts, left = self._pairs(own, ("FM", "MDSP", "SRC", "FRQ", "DEVI"))
        left += self._pairs(carrier, _CARRIER)[1]
        inner = whole and parts.get("SRC") == "INT" and not self._new(left)
        if kind != "fm" or not inner:
            return settings
        # As with a sweep, only what the levels hang on has to be read: its deviation.
        shapes = {word: name for name, word in _WORDS["fm_shape"].items()}
        settings["fm_shape"] = shapes.get(parts.get("MDSP"))
        for name, word in (("fm_frequency", "FRQ"), ("fm_deviation", "DEVI")):
            number = re.fullmatch(f"{_NUMBER}HZ", parts.get(word, ""))
            settings[name] = number and float(number[1])
        if settings["fm_deviation"] is not None:
            settings["fm"] = True
            self._told(ctx, found, settings, left)
        return settings | {"fm_source": said}

    @staticmethod
    def _new(left: list[str]) -> bool:
        """Whether something new is on, or the state is there a second time."""
        return not {"ON", "STATE"}.isdisjoint(left)

    def _told(
        self,
        ctx: SequenceContext,
        found: re.Match[str],
        settings: Settings,
        left: list[str],
    ) -> None:
        unread = [name for name, value in settings.items() if value is None]
        self._partly(ctx, f"{found.string.partition(' ')[0]}?", unread, left)

    def _sweep(self, ctx: SequenceContext, channel: str) -> Settings:
        """Whether it's on, and then its parts. Without its source or its ends, which the
        levels hang on, it counts as unread. The rest is None if it isn't as in the guide."""
        form = f"STATE,(?:OFF{_MORE}|ON,(.+,CARR,.+))"
        found = self._ask(ctx, "sweep", form, channel)
        if found is None or found[1] is None:
            return {"sweep": found and False}
        said, left = self._pairs(found[1], _SWEEPS | _CARRIER)
        settings = {"sweep": True}
        for word, (name, means) in _SWEEP.items():
            value = said.get(word, "")
            if isinstance(means, str):
                number = re.fullmatch(_NUMBER + means, value)
                settings[name] = number and float(number[1])
            else:
                settings[name] = means.get(value)
        needs = ("sweep_source", "sweep_start", "sweep_stop")
        if None in map(settings.get, needs) or self._new(left):
            self._odd(ctx, f"C{channel[2:]}:SWWV?", found.string)
            return {"sweep": None}
        self._told(ctx, found, settings, left)
        modes = {"internal": "auto", "manual": "manual"}
        return settings | {"sweep_mode": modes.get(settings["sweep_source"])}

    def _burst(self, ctx: SequenceContext, channel: str) -> Settings:
        """As ``_sweep`` (PG pp. 47 and 49), but it's the timer that can be None. A gated one
        says less, and noise's next to nothing."""
        form = f"STATE,(?:OFF{_MORE}|ON,(.+,CARR,.+))"
        found = self._ask(ctx, "burst", form, channel)
        if found is None or found[1] is None:
            return {"burst": found and False}
        said, left = self._pairs(found[1], _BURSTS | _CARRIER)
        source = _STARTS.get(said.get("TRSR", ""))
        settings = {"burst": True, "burst_mode": "gated", "trigger_source": source}
        gated = "PLRT" in said or said.get("GATE_NCYC") == "GATE"
        if not gated:
            plain = said.get("GATE_NCYC") == "NCYC"
            settings["burst_mode"] = "triggered" if plain else None
            cycles = said.get("TIME", "")
            endless = "infinite" if cycles == "INF" else None
            settings["burst_cycles"] = int(cycles) if cycles.isdecimal() else endless
        if self._new(left) or (not gated and None in settings.values()):
            self._odd(ctx, f"C{channel[2:]}:BTWV?", found.string)
            return {"burst": None}
        if gated:
            return settings
        if source == "timer":
            number = re.fullmatch(f"{_NUMBER}S", said.get("PRD", ""))
            settings["trigger_timer"] = number and float(number[1])
        if (count := said.get("COUNTER")) is not None:  # newer firmware's
            settings["burst_count"] = int(count) if count.isdecimal() else None
        number = re.fullmatch(f"{_NUMBER}S", said.get("DLAY", "0S"))
        delay = number and float(number[1])
        # The shortest differed from 0.54 to 0.68 us on an owner's, and counts as none.
        none = delay is not None and delay <= 2e-6
        settings["burst_delay"] = 0.0 if none else delay
        self._told(ctx, found, settings, left)
        return settings

    def external_inputs(self, settings: Settings) -> dict[str, bool | None]:
        """Another channel's signal counts as external."""
        found, own = {}, (None, "internal", "timer", "manual")
        settings = settings | {"burst_source": settings.get("trigger_source")}
        for mode in ("modulation", "sweep", "burst"):
            source = settings.get(f"{mode}_source")
            unread = settings.get(mode) is None or (settings[mode] and source is None)
            found[mode] = None if unread else source not in own
        return found

    def peaks_unknown(self, settings: Settings) -> str | None:
        # untested: sdg-harmonics-unread
        unasked = self._silent and settings.get("harmonics", True) is None
        known = settings | ({"harmonics": False} if unasked else {})
        # untested: sdg-sweep-peaks
        if settings.get("sweep_mode"):  # nothing from outside starts it
            known["sweep"] = False
        # untested: sdg-fm-peaks
        if settings.get("fm"):
            known["modulation"] = False
        if settings.get("burst"):
            known["gated"] = settings["burst_mode"] == "gated"
            known["endless"] = settings.get("burst_cycles") == "infinite"
            known["burst"] = settings["trigger_source"] == "external"
        return super().peaks_unknown(known)

    # untested: sdg-burst-rests
    def rests(self, channel: str, settings: Settings) -> str | None:
        """An owner's waited at 0 V with a sine and no offset. Nobody knows it otherwise."""
        said = f"Between bursts {channel} stands still at one level of its signal,"
        return f"{said} which can be its highest." if settings.get("burst") else None

    def coupling(self, ctx: SequenceContext) -> str | None:
        """PG pp. 60, 84, 85 and 131. With tracking on, some firmware says no more. A phase
        moves no level, so that one counts only if it's coupled for certain. TRDUCH is for
        the trigger key (PG p. 60), and any other name that's on may be a coupling."""
        found = self._ask(ctx, "coupling", "(.+)")
        pairs, left = self._pairs(found and found[1], _COUPLED.keys() | {"TRDUCH"})
        asked = ["TRACE"] if pairs.get("TRACE") == "ON" else list(_COUPLED)
        if "PCOUP" in asked and pairs.get("PCOUP", "OFF") not in ("ON", ""):
            asked.remove("PCOUP")
        states = {_COUPLED[key]: pairs.get(key) for key in asked}
        if "ON" in left:
            states["something new"] = None
        for channel in self.unit.limits:
            found = self._ask(ctx, "combine", f"(ON|OFF){_MORE}", channel)
            states[f"{channel}'s Wave Combine"] = found and found[1]
        return self.depend(states)

    def power_on(self, ctx: SequenceContext) -> str | None:
        found = self._ask(ctx, "power_on", "(DEFAULT|LAST|USER)")
        return found and found[1].lower()

    # What it hasn't got

    def panel_locked(self, ctx: SequenceContext) -> bool | None:
        return None

    def read_limits(
        self, ctx: SequenceContext, channel: str
    ) -> dict[str, float | None]:
        return {}

    def read_errors(
        self, ctx: SequenceContext, connecting: bool
    ) -> list[InstrumentError]:
        """The guide has no command for them."""
        return []

    # What goes out

    def enter_write(self, ctx: SequenceContext, turning_off: bool) -> None:
        """Commands work in the local state too (PG p. 8), and none here ends it."""
        ctx.record_remote("local")

    def leave_write(self, ctx: SequenceContext) -> None:
        ctx.record_remote("local")

    # Its levels are always in Vpp, and its panel is never locked.
    set_vpp = release_panel = TwoChannelGenerator._never

    def write_setting(
        self,
        ctx: SequenceContext,
        channel: str,
        name: str,
        value: Setting,
        current: Settings,
    ) -> set[str]:
        """An owner's SDG2042X threw away what's sent of a mode while it's off. Each comes on
        as it was last used, so here also with another source, downwards, with a gate or as
        AM. And an OFF for one ended the others."""
        n = int(channel[2:])
        others = [m for m in _MODES if m != name] if name in _MODES else []
        if not value and any(current[mode] for mode in others):
            return set()
        moved = super().write_setting(ctx, channel, name, value, current)
        if others and value:
            self._came_on = channel, current
        if name == "sweep" and value:
            again = self._sweep(ctx, channel).get("sweep_mode")
            if again != "auto" and not current["sweep"]:
                ctx.send("sweep.source", {"n": n, "source": "INT"})
            if self._sweep(ctx, channel).get("sweep_direction") != "up":
                ctx.send("sweep.direction", {"n": n, "direction": "UP"})
        elif name == "burst" and value and not current["burst"]:
            for part, wrong, entry, args in _NOT_AGAIN:
                if wrong(self._burst(ctx, channel).get(part)):
                    ctx.send(entry, {"n": n, **args})
            if current["shape"] != "pulse":
                self._burst(ctx, channel)
                ctx.send("burst.phase", {"n": n, "phase": 0})
        elif name == "fm" and value:
            if self._modulation(ctx, channel).get("modulation") != "fm":
                ctx.send("modulation", {"n": n, "type": "FM"})
            if self._modulation(ctx, channel).get("modulation_source") != "internal":
                ctx.send("fm.source", {"n": n, "source": "INT"})
            if self._modulation(ctx, channel).get("fm_shape") is None:  # such as noise
                ctx.send("fm.shape", {"n": n, "shape": "SINE"})
        elif name == "shape" and (ended := [m for m in _MODES if current[m]]):
            what = _CALLED[ended[0]].removeprefix("the ")
            ctx.note(f"The new waveform ended {channel}'s {what}.")
        return moved

    def moved_since(self, sent: dict[str, Setting], settings: Settings) -> list[str]:
        """Also the levels from before a mode that came on. A sweep's old stop, for example, can
        cut them before Beamfind has set the new one."""
        said = super().moved_since(sent, settings)
        for mode in filter(sent.get, _MODES):
            channel, before = self._came_on
            swing, center = self.swing(sent, before, before["shape"])
            kept = {"amplitude": swing, "offset": center}.items()
            if not all(self.setting_matches(*level, settings) for level in kept):
                said.append(
                    f"As {_CALLED[mode]} came on, {channel}'s levels changed to"
                    f" {settings['low']:.6g} V to {settings['high']:.6g} V. Set them again."
                )
        return said

    # untested: sdg-sweep-first
    def comes_first(self, changes: dict[str, Setting], current: Settings) -> str | None:
        """What a sweep or a burst had last can only be read once it's on. The other one goes
        off before that, since its OFF would end both."""
        first = super().comes_first(changes, current)
        opens = [m for m in _MODES if changes.get(m) and not current[m]]
        ends = [m for m in _MODES if opens and m in changes and current[m]]
        return first or next(iter(ends + opens), None)

    def highest(self, settings: Settings) -> float:
        if settings.get("sweep"):
            return settings.get("sweep_stop") or 0.0
        up = settings.get("fm_deviation") if settings.get("fm") else None
        return super().highest(settings) + (up or 0.0)

    def setting_order(
        self, changes: dict[str, Setting], current: Settings
    ) -> list[str]:
        """An owner's kept the start and the stop from passing each other."""
        stop, start = changes.get("sweep_stop"), current.get("sweep_start")
        if None not in (stop, start) and stop >= start:
            changes = {"sweep_stop": stop} | changes
        return super().setting_order(changes, current)

    def range_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        return self._mode_problem(changes, settings) or super().range_problem(
            changes, settings
        )

    def _mode_problem(
        self, changes: dict[str, Setting], settings: Settings
    ) -> str | None:
        shape, ends = str(changes.get("shape", settings["shape"])), "shape" in changes
        on = {m: changes.get(m, settings[m] and not ends) for m in _MODES}
        if len(both := [mode for mode, state in on.items() if state]) > 1:
            one, two = both[:2]
            return (
                f"Only one of {listed(_MODES)} can be on. Give {one}=False with {two}=True, or"
                f" {two}=False with {one}=True."
            )
        for mode, shapes in _MODES.items():
            given = sorted(changes.keys() & _PARTS[mode])
            if given and not on[mode]:
                off = f"since {_CALLED[mode]} is off then"
                return f"Give {mode}=True with {listed(given)}, {off}."
            if on[mode] and shape not in shapes:
                these = listed(shapes, "or")
                what = _CALLED[mode].removeprefix("the ")
                return f"The shape {shape} has no {what}. Choose {these}."
        if on["burst"]:
            comes_on = ends or not settings["burst"]
            waits = {"trigger_source": "manual"} if comes_on else {}
            return self._burst_problem(changes, settings | waits | changes)
        if on["fm"]:
            return self._fm_problem(changes, settings | changes, shape)
        return self._sweep_problem(changes, settings, shape) if on["sweep"] else None

    def _fm_problem(
        self, changes: dict[str, Setting], after: Settings, shape: str
    ) -> str | None:
        """UM p. 58 and DS p. 10. An owner's kept its frequency under the waveform's too."""
        hz, rate = after.get("frequency"), after.get("fm_frequency") or 0.0
        up = after.get("fm_deviation") or 0.0
        asked = {"fm", "fm_deviation", "fm_frequency", "frequency"} & changes.keys()
        if not hz or not asked:
            return None
        if up > (most := min(hz, max(0.0, self._row.shape_max_hz[shape] - hz))):
            return (
                f"With a {shape} at {hz:.10g} Hz, fm_deviation goes up to {most:.10g} Hz, not"
                f" {up:.10g} Hz."
            )
        if rate > (most := min(hz, self._row.fm_max_hz)):
            return (
                f"With a {shape} at {hz:.10g} Hz, fm_frequency goes up to {most:.10g} Hz, not"
                f" {rate:.10g} Hz."
            )
        return None

    # untested: sdg-burst-timer
    def _burst_problem(
        self, changes: dict[str, Setting], after: Settings
    ) -> str | None:
        """UM p. 79 and DS p. 11. What isn't known yet waits until the burst is on."""
        if changes.get("phase"):
            return "A burst starts at phase 0. Leave phase out, or give burst=False."
        waits, hz = after.get("trigger_source") == "manual", after.get("frequency")
        if waits and "trigger_timer" in changes:
            return 'The burst waits for a trigger. Give trigger_source="timer" too.'
        if not hz or changes.keys().isdisjoint(_FITS):
            return None
        if hz < 0.002:
            return f"A burst's signal has at least 0.002 Hz, not {hz:.10g} Hz."
        cycles, timer = after.get("burst_cycles"), after.get("trigger_timer")
        if waits or not isinstance(cycles, int) or timer is None:
            return None
        least = (cycles / hz + 0.99e-6) * (1 - 1e-9)
        if timer >= least:
            return None
        shown = Context(prec=4, rounding=ROUND_CEILING).create_decimal_from_float(least)
        return (
            f"{cycles} cycle{'s' * (cycles > 1)} at {hz:.10g} Hz take a trigger_timer of at"
            f" least {shown.normalize():f} s, not {timer:.10g} s. Give a longer one, fewer"
            ' cycles or trigger_source="manual".'
        )

    def _sweep_problem(
        self, changes: dict[str, Setting], settings: Settings, shape: str
    ) -> str | None:
        if "frequency" in changes:
            return (
                "While a sweep is on, its start and stop set the frequency. Give"
                " sweep_start and sweep_stop, or sweep=False to turn it off."
            )
        after = settings | changes
        start, stop = after.get("sweep_start"), after.get("sweep_stop")
        if None not in (start, stop) and start > stop:
            return (
                "A sweep goes up, so sweep_start can't be above sweep_stop:"
                f" {start:.10g} Hz is above {stop:.10g} Hz."
            )
        top = self._row.shape_max_hz[shape]
        if (highest := max(start or 0.0, stop or 0.0)) > top:
            return f"A {shape} sweeps up to {top:.10g} Hz, not {highest:.10g} Hz."
        return None

    def send_trigger(self, ctx: SequenceContext, channel: str) -> None:
        settings = self._sweep(ctx, channel) | self._burst(ctx, channel)
        mode = "burst" if settings["burst"] else "sweep"
        if "manual" not in (settings.get("sweep_mode"), settings.get("trigger_source")):
            there = f"a {mode}, but not one" if settings[mode] else "no sweep or burst"
            raise ToolError(
                f"{channel} has {there} that waits for a trigger. For one, use"
                f' {self.unit.name}_configure with sweep=True and sweep_mode="manual", or'
                ' burst=True and trigger_source="manual", while its output is off.'
            )
        # untested: sdg-trigger-both
        # PG p. 60. Firmware without this setting doesn't name it.
        found = self._ask(ctx, "coupling", "(.+)")
        both = self._pairs(found and found[1], ("TRDUCH",))[0].get("TRDUCH")
        if found is None or ("TRDUCH" in found[1] and both != "OFF"):
            raise ToolError(
                f"One trigger may start both of {self.unit.name}'s channels now, also one that"
                " nobody approved here. Turn that off at the generator: it should be under"
                " Utility > CH Copy Coupling."
            )
        ctx.send(mode, {"n": int(channel[2:]), "part": "MTRIG"})

    def level_problem(
        self, changes: dict[str, Setting], settings: Settings, shape: str
    ) -> str | None:
        if "phase" in changes and settings["phase_mode"] == "independent":  # UM p. 125
            return (
                "The generator takes no phase in its independent mode. Choose Phase-locked"
                " there under Utility > Mode."
            )
        if "shape" in changes:  # which ends a sweep or FM, and with it what that allows
            settings = settings | {"sweep": False, "fm": False}
        return super().level_problem(changes, settings, shape)

    def panel_stop(self) -> str:
        """UM p. 14. Held for two seconds, the key changes the load."""
        return (
            "Press a channel's Output key briefly, and only if it's lit: it toggles, and dark"
            " means OFF. If unsure, switch off the generator."
        )

    # untested: sdg-rear-sockets
    def _rear(self) -> dict[str, str]:
        """UM pp. 121 to 123 and 116 to 118. The manuals don't say that turning an output off
        stops any of them."""
        found = {}
        for key, name, what in (
            ("AUX_OUT", "Aux In/Out", "may give a Sync or trigger signal"),
            ("CLOCK_OUT", "10 MHz In/Out", "may give the 10 MHz clock"),
        ):
            wiring = self.unit.wiring.get(key)
            to = f" (to {wiring})" if wiring else ""
            found[key] = f"{name} on the rear panel{to} {what} with both outputs off"
        return found

    def fixed_outputs(self) -> dict[str, str]:
        """DS p. 12, which has only the lowest that a pulse can be, 3.8 V."""
        # untested: sdg-rear-sockets
        volts = {
            "AUX_OUT": "logic pulses, so expect up to 5 V",
            "CLOCK_OUT": "up to 3.3 Vpp",
        }
        return {
            key: f"{text}: {volts[key]}. Beamfind can't switch it."
            for key, text in self._rear().items()
        }

    # untested: sdg-rear-sockets
    def always_live(self) -> list[str]:
        return list(self._rear().values())
