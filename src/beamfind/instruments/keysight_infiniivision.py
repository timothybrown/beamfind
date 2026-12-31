"""Keysight's and Agilent's InfiniiVision 2000 X, 3000 X and 3000T oscilloscopes.

Nobody on the project owns one. Every command is from Keysight's programmer's guides: the
2000 X-Series' (2X) and the 3000 X-Series' (3X), both 02.66 of 2024, and the 3000T's (3T),
04.00 of 2014. A page with no name in front is 2X's. UG is the 2000 X-Series User's Guide.
What owners have published is marked as theirs.

They keep marks of what happened, so they are on ``EventScope``. A stopped scope gives its own
samples, and a running one a condensed record. The scope chooses its record length itself.
The digital lines of an MSO aren't read. The built-in generator is an option, so there are
two drivers, and the user says which one the scope takes."""

import math
import re
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.instruments.base import (
    Identity,
    IdentitySequence,
    OptionPair,
    OutputState,
    ToolError,
)
from beamfind.scope.driver import (
    PanelLock,
    ScopeCapabilities,
    ScopeModelRow,
    StopAfter,
    TimedScreenImage,
)
from beamfind.scope.events import EventScope, Marks
from beamfind.scope.types import (
    AcquisitionChange,
    AcquisitionSettings,
    ChannelChange,
    ChannelSettings,
    LogicChange,
    RawWaveform,
    SampleMeaning,
    Timebase,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
    whole_png,
)
from beamfind.scope.uncounted import ChannelDetails, ScopeDetails, Turned
from beamfind.scope.waveform import Waveform, validity
from beamfind.scope.with_generator import GeneratorEventScope
from beamfind.transports.base import ContractViolation
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

_SWITCH = {"1": True, "0": False}
_COUPLINGS = {"AC": "ac", "DC": "dc"}
_UNITS = {"VOLT": "V", "AMP": "A"}
_IMPEDANCES = {"ONEM": "1Mohm", "FIFT": "50ohm"}
_LIMITS = {"1": "25mhz", "0": "full"}
_TIME_MODES = {"MAIN": "yt", "WIND": "yt", "XY": "xy", "ROLL": "roll"}
_SWEEPS = {"AUTO": "auto", "NORM": "normal"}
_SLOPES = {"POS": "rising", "NEG": "falling", "EITH": "either", "ALT": "alternating"}
_ACQUISITIONS = {
    "NORM": "sample", "AVER": "average", "PEAK": "peak", "HRES": "high_resolution",
}  # fmt: skip
_TRIGGER_COUPLINGS = {"AC": "ac", "DC": "dc", "LFR": "low-frequency reject"}
_SOURCES = {f"DIG{n}": f"D{n}" for n in range(16)}
_SOURCES |= {f"CHAN{n}": f"CH{n}" for n in range(1, 5)}
_SOURCES |= {"LINE": "line", "EXT": "external", "WGEN": "wavegen"}
# Where the reference point is, in divisions right of the screen's middle (p. 646).
_PLACES = {"LEFT": -4, "CENT": 0, "RIGH": 4}
_SEND = {
    "slope": {"rising": "POSitive", "falling": "NEGative", "either": "EITHer"},
    "sweep": {"auto": "AUTO", "normal": "NORMal"},
    "acquisition": {
        "sample": "NORMal", "peak": "PEAK", "high_resolution": "HRESolution",
    },
    "impedance": {"1Mohm": "ONEMeg", "50ohm": "FIFTy"},
}  # fmt: skip
_NOT_IN_XY = ("timebase.scale", "timebase.position", "timebase.reference")
_TYPE = re.compile("[A-Z][A-Z0-9]*")  # p. 662
_ERROR = re.compile(r'([+-]?\d+)\s*,\s*"?(.*?)"?')
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?")
MOST_ERRORS = 30  # p. 624

RUNS, WAITS = (
    8,
    32,
)  # of the condition register, p. 185. The event register has the same
KEY = 64  # of the standard event register, p. 145
# Codes a division. By p. 744 it's 32, 256 for the 8 of the screen. An owner's program has
# about that, and others remember 25 on real ones. The points go by the preamble alone.
# untested: infiniivision-codes
LEVELS, FEWEST_LEVELS = 32, 25
MIDDLE = 128  # taken off each code, since a recording is kept in signed ones
MISSING, LOWEST, HIGHEST = 0 - MIDDLE, 1 - MIDDLE, 255 - MIDDLE  # p. 737
MOST_POINTS = 8_000_000  # 4 million of two channels, or 2 million of four (3X p. 1008)
RAW, CONDENSED = "RAW", "NORM"
NO_RECORDING = "the scope has no recording of it"

# untested: infiniivision-peak-pairs
PAIRS = (
    "In peak mode the points come in pairs, the lowest value and then the highest of each"
    " bit of time."
)
# untested: infiniivision-high-resolution
EIGHT_BITS = (
    "The points come in 8 bits, so what high resolution adds to that isn't in them."
)
INK_SAVER = (
    "The scope inverts the colours of its pictures, to save ink. That's its option Invert"
    " Graticule Colors."
)
# untested: infiniivision-other-settings
OTHERS = (
    "'s volts or times don't fit the scope's settings of now. It may have been recorded with"
    " others. Compare it with the scope's screen."
)
TRIPPED = (
    "'s 50 ohms were switched off by the scope itself, since there was too much voltage on"
    " the input. Take that away first. Clear it at the scope."
)
ABSENT_NEXT_STEP = (
    "check that the scope is on and connected, then call again: that opens a new"
    " connection. If it still doesn't answer, unplug its cable and plug it in again,"
    " and if that doesn't help, switch it off and on"
)
PROBE_SIGNAL = (
    "The Demo 2 terminal on the front, which has the test signal for probes, and Demo 1."
    " Both can have a demo signal that was switched on at the panel. Beamfind can't switch"
    " them off."
)
TRIG_OUT = (
    "The TRIG OUT connector on the rear. Beamfind doesn't switch it. It can pulse at each"
    " trigger, or with a mask test or the scope's own generator."
)
# untested: infiniivision-options
PAIR = OptionPair(
    without="keysight_infiniivision",
    with_it="keysight_infiniivision_s",
    ask=(
        "Does the scope have the built-in generator (WaveGen)? Its licence is listed under"
        " Help > About Oscilloscope, and a trial counts. Don't let anybody press Wave Gen to"
        " find out: that can switch the output on."
    ),
)
NOT_MANAGED = (
    "Gen Out on the front, the scope's own generator, if it has that option. Beamfind"
    f" neither reads nor switches it with this driver. {PAIR.with_it} does."
)
STAYS_ON = {"Demo terminals": PROBE_SIGNAL, "TRIG OUT": TRIG_OUT}
# 3X p. 584, 3T p. 618. The guides have no question for it and no command that ends it.
# untested: infiniivision-rejection-test
REJECTION_TEST = (
    "A power supply rejection test of the scope's Power option, which sweeps the generator."
    " Beamfind can't see whether one runs, nor end it. If one was started, end it at the"
    " scope."
)
FEWER = (
    "The scope left out samples in between, since it has more than Beamfind reads at once"
    " from one with a generator, whose stop would have to wait. A short pulse can be missing."
    " A shorter time per division gives fewer."
)
OTHER_DRIVER = (
    "The scope's list of options {has} its generator, so this may be the wrong driver for it."
    " {name} is the one for a scope {such}. To change that, remove this entry with"
    " bench_file_edit and add it again with `driver` set to {name}."
)


@dataclass(frozen=True)
class _Series:
    most_points: int  # of one channel
    lowest_ratio: float  # that a probe can have
    impedance: bool  # whether its inputs have 50 ohms, too
    raw_modes: tuple[
        str, ...
    ]  # the acquisition modes in which it gives its own samples


_PLAIN = ("sample", "high_resolution")
# By their profiles: 2X pp. 244, 248, 742; 3X pp. 282, 286, 1008; 3T pp. 271, 275, 1104.
_SERIES = {
    "dsox2000x": _Series(1_000_000, 0.001, False, _PLAIN),
    "dsox3000x": _Series(4_000_000, 0.001, True, _PLAIN),
    "dsox3000t": _Series(4_000_000, 0.1, True, (*_PLAIN, "average")),
}
# Each number, whose third digit stands for its bandwidth and the last for its channels.
_MODELS = {
    "dsox2000x": "2002A 2004A 2012A 2014A 2022A 2024A",
    "dsox3000x": "3012A 3014A 3024A 3032A 3034A 3052A 3054A 3102A 3104A",
    "dsox3000t": "3012T 3014T 3022T 3024T 3032T 3034T 3052T 3054T 3102T 3104T",
}
_MEGAHERTZ = {"200": 70, "201": 100, "202": 200}
_MEGAHERTZ |= {"301": 100, "302": 200, "303": 350, "305": 500, "310": 1000}


def _row(profile: str, number: str, kind: str, maker: str) -> ScopeModelRow:
    return ScopeModelRow(
        # The newer guide has the first for a 3000T, which can be set to the other (3T pp.
        # 174, 985).
        # untested: infiniivision-names
        idn_maker=maker,
        idn_model=f"{kind}-X {number}",
        pid=None,
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        profile=profile,
        analog_channels=int(number[3]),
        bandwidth_hz=_MEGAHERTZ[number[:3]] * 1e6,
        record_lengths=(_SERIES[profile].most_points,),
        seconds_per_div=(1e-9, 50.0),  # no page has them, and nothing goes by them
    )


_ROWS = tuple(
    _row(profile, number, kind, maker)
    for maker in ("KEYSIGHT TECHNOLOGIES", "AGILENT TECHNOLOGIES")
    for profile, numbers in _MODELS.items()
    for number in numbers.split()
    for kind in ("DSO", "MSO")
)


@dataclass(frozen=True)
class _Preamble:
    """What the scope says beside the points (p. 744)."""

    points: int
    step_s: float
    first_s: float
    volts: float  # a code
    middle_v: float
    middle: int  # the code that stands for it


class KeysightInfiniiVision(EventScope):
    model = PAIR.without
    option_pair = PAIR
    # untested: infiniivision-network
    reached_by = (Usbtmc(), Vxi11(untried=True))
    models = _ROWS
    vid = "0957"
    # From owners' programs, but for 17a6, which is in an example of 3X. Which model has
    # which is known for four alone, so the name decides.
    # untested: infiniivision-usb-ids
    other_ids = (
        *("0957:1796", "0957:1797", "0957:1799", "0957:179a", "0957:179b", "0957:17a6"),
        *("2a8d:1764", "2a8d:1766"),
    )
    unlisted_ids = (
        "It may be a Keysight or Agilent InfiniiVision oscilloscope, whose USB IDs Beamfind"
        " doesn't all know. With its network module it works by the network. bench_scan's"
        " support_request has this ID: please send it."
    )
    catalog_file = "keysight_infiniivision.json"
    family_label = "Keysight InfiniiVision"
    checked_text = None
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    unsure = "whether a recording that it calls new always is"
    bench_sheet = "scope-infiniivision"
    identity_sequence = IdentitySequence()
    any_ratio = True
    probe_ratios = (0.001, 10000.0)
    codes_per_div = FEWEST_LEVELS
    # Its answers after a reset have as few as one place behind the point (pp. 239, 642).
    # untested: infiniivision-read-back
    digits_read = 3
    chooses_its_length = True
    own_samples = True
    most_points = 4 * 4_000_000  # so nothing is refused for its length
    # How many points one answer has, and how long it and a picture may take. None: as the
    # catalog has it.
    most_at_once = MOST_POINTS
    points_within_s = picture_within_s = None
    points_are = (
        "Each channel is the scope's own samples, as far as they're on the screen. If its"
        " settings were changed since the recording, its volts and times can be wrong."
    )
    # untested: infiniivision-condensed
    others_are = (
        "Each channel is a condensed record of up to 62,500 points, which the scope makes for"
        " its measurements, and not its own samples. A short pulse can be missing. A stopped"
        " scope in normal acquisition gives its own samples."
    )
    left_stopped = "The scope is stopped. To let it go on, configure it with run true."
    absent_next_step = ABSENT_NEXT_STEP
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to these scopes, since nobody on the"
        " project has seen what one does there"
    )
    capabilities = ScopeCapabilities(
        header_mode="none",
        probe_convention="attenuation",
        sentinels={},
        offset_ranges=((math.inf, 1000.0),),  # the guides have no numbers (p. 247)
        average_counts=tuple(2**n for n in range(1, 17)),  # and all between, p. 206
        bw_limits=("25mhz", "full"),
        record_divisions=10,
        holdoff_s=(40e-9, 10.0),  # p. 658
    )

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> object:
        from beamfind.sim.keysight_infiniivision import SimInfiniiVision

        return SimInfiniiVision(serial=unit.instrument_serial, clock=clock)

    def _series(self, ctx: SequenceContext) -> _Series:
        assert ctx.unit.identity is not None
        return _SERIES[ctx.unit.identity.row.profile]

    def _n(self, ctx: SequenceContext, ch: str) -> int:
        """A channel's number, if this model has it. Nothing is sent."""
        assert ctx.unit.identity is not None
        row = ctx.unit.identity.row
        if ch not in row.channel_names():
            raise ToolError(f"{row.idn_model} has no {ch}", unit=self.unit.name)
        return int(ch[2:])

    # Replies. One in none of the known forms is None: not read.

    def _reply(self, ctx: SequenceContext, entry: str, n: int | None = None) -> str:
        try:
            return ctx.query(entry, n and {"n": n}).strip().upper()
        except ContractViolation:
            return ""

    def _word[T](
        self, ctx: SequenceContext, entry: str, words: Mapping[str, T], n=None
    ) -> T | None:
        return words.get(self._reply(ctx, entry, n))

    def _real(self, ctx: SequenceContext, entry: str, n=None) -> float | None:
        reply = self._reply(ctx, entry, n)
        return float(reply) if _NUMBER.fullmatch(reply) else None

    def _above_0(self, ctx: SequenceContext, entry: str, n=None) -> float | None:
        value = self._real(ctx, entry, n)
        return value if value is not None and value > 0 else None

    def _bits(self, ctx: SequenceContext, entry: str) -> int:
        """A register. Without it nothing is known of a recording."""
        value = self._real(ctx, entry)
        if value is None or not value.is_integer():
            ctx.poison(f"the scope's register {entry} read as no whole number")
        return int(value)

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Refuse what this scope may not answer as it's set, since a lost answer costs
        the connection."""
        if "n" in parsed.args:
            self._n(ctx, f"CH{parsed.args['n']}")
        # untested: infiniivision-not-valid
        entry, why = parsed.entry.id, None
        if entry.startswith("trigger.edge.") and self.trigger_get(ctx).type != "edge":
            why = "without an edge trigger"
        elif entry == "trigger.noise_reject" and self.trigger_get(ctx).type == "tv":
            why = "with a TV trigger"  # p. 663
        elif entry in _NOT_IN_XY and self._reply(ctx, "timebase.mode") == "XY":
            why = "in XY"  # p. 643
        if why is not None:
            raise ToolError(
                f"the scope may not answer {parsed.form.wire} {why}; it wasn't sent",
                unit=self.unit.name,
                next_step=f"{self.unit.name}_status has every setting that applies",
            )

    # Session

    def on_connect(self, ctx: SequenceContext) -> None:
        """Reads only: the errors from before, so that no call takes them for its own, and
        which options it has. A stop doesn't come by here."""
        self.probe_ratios = (self._series(ctx).lowest_ratio, 10000.0)
        for error in self.read_errors(ctx):
            ctx.note(f"The scope had this error from before: {error}")
        if self.output_bearing and ctx.turn_off_waiting:
            return
        # An owner's program takes these two endings off (p. 150).
        reply = self._reply(ctx, "common.options")
        options = {re.sub(r"(\(D\))?\*?$", "", o.strip()) for o in reply.split(",")}
        fitted = "WAVEGEN" in options
        many = options & {"ALL", "D2000BDLA", "D3000BDLA"}
        if "," not in reply or (many and not fitted):
            return  # not read, or one word for many
        if fitted is not self.output_bearing:
            has, such = ("has", "with it") if fitted else ("doesn't have", "without it")
            name = PAIR.with_it if fitted else PAIR.without
            ctx.note(OTHER_DRIVER.format(has=has, such=such, name=name))

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        return self.read_errors(ctx)

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """Each question takes one off, and 0 is none (p. 624)."""
        found: list[str] = []
        while len(found) < MOST_ERRORS and not (
            self.output_bearing and ctx.turn_off_waiting
        ):
            try:
                reply = ctx.query("system.error").strip()
            except ContractViolation as broken:
                ctx.poison(str(broken))
            if (error := _ERROR.fullmatch(reply)) is None:
                ctx.poison(f":SYSTem:ERRor? read {reply!r}, not a number and a text")
            if int(error[1]) == 0:
                break
            found.append(f"{int(error[1])} {error[2]}")
        return found

    def panel_lock_state(self, ctx: SequenceContext) -> PanelLock:
        locked = self._word(ctx, "system.lock", _SWITCH)
        return {None: "unknown", True: "locked", False: "unlocked"}[locked]

    def panel_release(self, ctx: SequenceContext) -> None:
        ctx.send("system.lock", {"state": "OFF"})

    # Channels

    def channel_get(self, ctx: SequenceContext, ch: str) -> ChannelSettings:
        n = self._n(ctx, ch)
        return ChannelSettings(
            enabled=self._word(ctx, "channel.display", _SWITCH, n),
            volts_per_div=self._above_0(ctx, "channel.scale", n),
            offset_v=self._real(ctx, "channel.offset", n),
            coupling=self._word(ctx, "channel.coupling", _COUPLINGS, n),
            probe_ratio=self._above_0(ctx, "channel.probe", n),
            bandwidth_limit=self._word(ctx, "channel.limit", _LIMITS, n),
        )

    def channel_details(self, ctx: SequenceContext, ch: str) -> ChannelDetails:
        n, impedance = self._n(ctx, ch), None
        if self._series(ctx).impedance:
            impedance = self._word(ctx, "channel.impedance", _IMPEDANCES, n)
            # untested: infiniivision-50-ohms
            if self._reply(ctx, "channel.protection", n) == "TRIP":  # 3X p. 292
                ctx.note(f"{ch}{TRIPPED}", once=True)
        return ChannelDetails(
            unit=self._word(ctx, "channel.units", _UNITS, n),
            inverted=self._word(ctx, "channel.invert", _SWITCH, n),
            fine_scale=self._word(ctx, "channel.fine", _SWITCH, n),
            impedance=impedance,
        )

    def channel_set(
        self, ctx: SequenceContext, ch: str, change: ChannelChange
    ) -> ChannelSettings:
        """The probe ratio before the scale, which it moves (p. 255), and the scale before
        the offset, whose range hangs on it (p. 247)."""
        n = self._n(ctx, ch)
        if change.coupling == "gnd":
            raise ToolError(f"{ch} can only be ac or dc here", unit=self.unit.name)
        limit = change.bandwidth_limit
        sends = (
            ("impedance", "ohms", _SEND["impedance"].get(change.impedance)),
            ("probe", "ratio", change.probe_ratio),
            ("scale", "volts_per_div", change.volts_per_div),
            ("offset", "volts", change.offset_v),
            ("coupling", "coupling", change.coupling and change.coupling.upper()),
            ("limit", "state", None if limit is None else limit == "25mhz"),
            ("display", "state", change.enabled),
        )
        for entry, name, value in sends:
            if value is not None:
                ctx.send(f"channel.{entry}", {"n": n, name: value})
        return self.channel_get(ctx, ch)

    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        """A probe that the scope knows keeps its own, with an error (3X p. 286)."""
        return bool(self._n(ctx, ch))

    # Time

    def _beside(self, ctx: SequenceContext) -> float | None:
        """How much later than the reference point the screen's middle is."""
        place = self._word(ctx, "timebase.reference", _PLACES)
        scale_s = self._above_0(ctx, "timebase.scale")
        return None if None in (place, scale_s) else -place * scale_s

    def timebase_get(self, ctx: SequenceContext) -> Timebase:
        """The position is the reference point's time, and later is above 0 (p. 644). In XY
        the scope may not answer about these (p. 643)."""
        # untested: infiniivision-times
        mode, points = (
            self._reply(ctx, "timebase.mode"),
            self._above_0(ctx, "acquire.points"),
        )
        held = None if points is None else round(points)
        if mode == "XY":
            return Timebase(record_length_actual=held)
        position = self._real(ctx, "timebase.position")
        beside = self._beside(ctx)
        known = None not in (position, beside)
        return Timebase(
            seconds_per_div=self._above_0(ctx, "timebase.scale"),
            delay_s=position + beside if known and mode != "ROLL" else None,
            record_length_nominal=None,
            record_length_actual=held,
        )

    def timebase_set(self, ctx: SequenceContext, change: TimebaseChange) -> Timebase:
        if change.seconds_per_div is not None:
            ctx.send("timebase.scale", {"seconds_per_div": change.seconds_per_div})
        if change.delay_s is not None:
            if (beside := self._beside(ctx)) is None:
                raise ToolError(
                    "couldn't read where the scope's reference point is",
                    unit=self.unit.name,
                )
            ctx.send("timebase.position", {"seconds": change.delay_s - beside})
        return self.timebase_get(ctx)

    # Trigger

    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        kind = self._reply(ctx, "trigger.type").lower()
        source = slope = level = None
        if kind == "edge":
            source = self._word(ctx, "trigger.edge.source", _SOURCES)
            slope = self._word(ctx, "trigger.edge.slope", _SLOPES)
            if source not in (None, "line", "wavegen"):  # p. 679
                level = self._real(ctx, "trigger.edge.level")
        return TriggerSettings(
            type=kind if _TYPE.fullmatch(kind.upper()) and kind != "none" else None,
            mode=self._word(ctx, "trigger.sweep", _SWEEPS),
            source=source,
            slope=slope,
            level_v=level,
            holdoff_s=self._above_0(ctx, "trigger.holdoff"),
        )

    def trigger_set(
        self, ctx: SequenceContext, change: TriggerChange | LogicChange
    ) -> TriggerSettings:
        assert isinstance(change, TriggerChange)
        source = change.source
        if source is not None:
            source = "LINE" if source == "line" else f"CHANnel{self._n(ctx, source)}"
        sends = (
            ("type", "type", change.type and change.type.upper()),
            ("edge.source", "source", source),
            ("edge.slope", "slope", _SEND["slope"].get(change.slope)),
            ("edge.level", "volts", change.level_v),
            ("holdoff", "seconds", change.holdoff_s),
            ("sweep", "sweep", _SEND["sweep"].get(change.mode)),
        )
        for entry, name, value in sends:
            if value is not None:
                ctx.send(f"trigger.{entry}", {name: value})
        return self.trigger_get(ctx)

    def scope_details(
        self, ctx: SequenceContext, trigger: TriggerSettings
    ) -> ScopeDetails:
        """``zoom`` stays unread if the memory's mode does, so that nothing is taken for a
        plain recording that may not be one."""
        coupling = noise = None
        if trigger.type != "tv":  # p. 663
            noise = self._word(ctx, "trigger.noise_reject", _SWITCH)
        if trigger.type == "edge":
            coupling = self._word(ctx, "trigger.edge.coupling", _TRIGGER_COUPLINGS)
        shown, memory = (
            self._reply(ctx, "timebase.mode"),
            self._reply(ctx, "acquire.mode"),
        )
        points = self._above_0(ctx, "acquire.points")
        known = shown in _TIME_MODES and memory in ("RTIM", "SEGM")
        return ScopeDetails(
            sample_rate_hz=self._above_0(ctx, "acquire.rate"),
            time_mode=_TIME_MODES.get(shown),
            zoom=shown == "WIND" if known else None,
            trigger_coupling=coupling,
            noise_reject=noise,
            points=None if points is None else round(points),
            other_mode="its memory is split into segments"
            if memory == "SEGM"
            else None,
        )

    # Acquisition

    def status_word(self, ctx: SequenceContext) -> str | None:
        """The scope's word is a sum of bits (p. 185). ``:RSTate?`` has real ones, but only
        from firmware 2.60 (p. 28)."""
        bits = self._real(ctx, "state.condition")
        if bits is None or not bits.is_integer():
            return None
        if not int(bits) & RUNS:
            return "stopped"
        return "waiting for a trigger" if int(bits) & WAITS else "running"

    def says_stopped(self, word: str) -> bool:
        return word == "stopped"

    def read_marks(self, ctx: SequenceContext, marks: Marks) -> None:
        """Pp. 145, 170, 187 and 200."""
        # untested: infiniivision-marks
        marks.armed = self._bits(ctx, "event.armed") != 0
        marks.triggered = self._bits(ctx, "event.trigger") != 0
        marks.started = bool(self._bits(ctx, "event.start") & RUNS)
        marks.key = bool(self._bits(ctx, "common.esr") & KEY)

    def acquisition_get(self, ctx: SequenceContext) -> AcquisitionSettings:
        mode = self._word(ctx, "acquire.type", _ACQUISITIONS)
        count = self._real(ctx, "acquire.count") if mode == "average" else None
        return AcquisitionSettings(
            mode=mode,
            averages=None if count is None else round(count),
            running=self.running(ctx),
        )

    def acquisition_set(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> AcquisitionSettings:
        if change.mode == "average" or change.averages is not None:
            raise ToolError(
                "Beamfind doesn't set averages on this scope, whose single recording doesn't"
                " average",
                unit=self.unit.name,
            )
        if change.mode is not None:
            ctx.send("acquire.type", {"type": _SEND["acquisition"][change.mode]})
        return self.acquisition_get(ctx)

    def run(self, ctx: SequenceContext) -> None:
        ctx.send("run.run")

    def stop(self, ctx: SequenceContext) -> None:
        ctx.send("run.stop")

    def single(self, ctx: SequenceContext) -> None:
        """The scope goes to its normal trigger mode by itself for it (UG p. 178)."""
        # untested: infiniivision-single-in-auto
        ctx.send("run.single")

    def force(self, ctx: SequenceContext) -> None:
        ctx.send("trigger.force")

    def stop_after(self, ctx: SequenceContext) -> StopAfter | None:
        """The scope goes back to this mode after a single, which leaves nothing to see."""
        sweep = self._word(ctx, "trigger.sweep", _SWEEPS)
        return None if sweep is None else "runstop"

    # The points

    def channel_on(self, ctx: SequenceContext, ch: str) -> bool:
        on = self._word(ctx, "channel.display", _SWITCH, self._n(ctx, ch))
        if on is None:
            raise ToolError(f"couldn't read whether {ch} is on", unit=self.unit.name)
        return on

    def _check_on(self, ctx: SequenceContext, ch: str) -> None:
        """The scope answers nothing about the points of one that's off (p. 729)."""
        if not self.channel_on(ctx, ch):
            raise ToolError(
                f"{ch} is off, so it isn't on the screen", unit=self.unit.name
            )

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: int
    ) -> RawWaveform:
        """All points that the scope gives, by its own preamble (pp. 729 to 744), which is
        read before and after."""
        n = self._n(ctx, ch)
        if width != self.bytes_a_point:
            raise ToolError("this scope's points are read as one byte each")
        self._check_on(ctx, ch)
        about = self._about(ctx, ch)
        channel, details, scale_s, middle_s, mode, plain = about
        record = RAW if plain and mode in self._series(ctx).raw_modes else CONDENSED
        self._ask_for(ctx, n, record)
        # untested: infiniivision-no-recording
        points = self._real(ctx, "waveform.points")
        if not points:
            raise Turned(NO_RECORDING)
        if points > MOST_POINTS:
            raise ToolError(
                f"{ch} has {points:,.0f} points, and Beamfind reads {MOST_POINTS:,} at most",
                unit=self.unit.name,
            )
        if points > self.most_at_once:
            ctx.send("waveform.points", {"points": str(self.most_at_once)})
            points = self._real(ctx, "waveform.points")
            self.doubt(FEWER)
        before = self._preamble(ctx)
        # One with outputs has no such mark, which would hold up its stop after a restart.
        reading = f"reading {ch}'s points"
        with nullcontext() if self.output_bearing else ctx.busy(70, reading):
            self._check_on(ctx, ch)
            codes = ctx.query_bytes("waveform.data", deadline_s=self.points_within_s)
        # By p. 731 a point can also stand for both values of a pair.
        pairs = mode == "peak" and len(codes) == 2 * before.points
        if not (pairs or len(codes) == before.points) or before.points != points:
            raise Turned(
                f"it came as {len(codes)} points, with {before.points} announced"
            )
        if self._preamble(ctx) != before or self._about(ctx, ch) != about:
            raise Turned("somebody was changing it, or the scope ran on meanwhile")
        if None in (channel.volts_per_div, channel.offset_v, details.unit):
            raise ToolError(f"couldn't read {ch}'s settings", unit=self.unit.name)
        volts = channel.volts_per_div
        # So wide that both numbers of codes fit, and the next scale doesn't.
        fits = math.isclose(before.volts * LEVELS, volts, rel_tol=0.3)
        fits &= abs(before.middle_v - channel.offset_v) <= volts / 10
        if scale_s is not None and middle_s is not None:
            first_s = middle_s - 5 * scale_s
            fits &= abs(before.first_s - first_s) <= scale_s / 10 + before.step_s
        if not fits:
            self.doubt(f"{ch}{OTHERS}")
        if mode == "peak":
            self.doubt(PAIRS)
        if mode == "high_resolution":
            self.doubt(EIGHT_BITS)
        kept: dict[str, Any] = {
            "XZERO": repr(before.first_s),
            "XINCR": repr(before.step_s),
            "YMULT": repr(before.volts),
            "YOFF": str(before.middle - MIDDLE),
            "YZERO": repr(before.middle_v),
            "UNIT": details.unit,
            "INVERTED": {None: "", True: "1", False: "0"}[details.inverted],
            "RECORD": record,
        }
        signed = bytes(codes).translate(_SIGNED)
        return RawWaveform(ch, kept, signed, width, None)

    def _about(self, ctx: SequenceContext, ch: str) -> tuple[Any, ...]:
        """What tells the volts and the times of a channel's points, and which there are: the
        scope's own need a stopped scope and its main time base (p. 742)."""
        mode = self._word(ctx, "acquire.type", _ACQUISITIONS)
        plain = self._reply(ctx, "timebase.mode") == "MAIN" and not self.running(ctx)
        time = self.timebase_get(ctx)
        return (
            self.channel_get(ctx, ch),
            self.channel_details(ctx, ch),
            time.seconds_per_div,
            time.delay_s,
            mode,
            plain,
        )

    def _ask_for(self, ctx: SequenceContext, n: int, record: str) -> None:
        """Say which points come next. Other programs' settings stay in force. MAXimum
        goes first, since an owner's scope changed the mode with it."""
        for entry, name, value, reads in (
            ("source", "source", f"CHANnel{n}", f"CHAN{n}"),
            ("points", "points", "MAXimum", None),
            ("mode", "mode", {CONDENSED: "NORMal"}.get(record, record), record),
            ("format", "format", "BYTE", "BYTE"),
            ("unsigned", "state", "ON", "1"),
        ):
            ctx.send(f"waveform.{entry}", {name: value})
            if (
                reads is not None
                and (reply := self._reply(ctx, f"waveform.{entry}")) != reads
            ):
                raise ToolError(
                    f"the scope didn't take the waveform's {entry}: it reads {reply!r},"
                    f" not {reads}",
                    unit=self.unit.name,
                )

    def _preamble(self, ctx: SequenceContext) -> _Preamble:
        """An owner's DSO-X 2022A sometimes gave only +0, and the right one if it was asked
        again. The class reads a channel once more after ``Turned``."""
        # untested: infiniivision-short-preamble
        fields = self._reply(ctx, "waveform.preamble").split(",")
        if len(fields) != 10 or not all(map(_NUMBER.fullmatch, fields)):
            raise Turned(f"its preamble isn't one: {','.join(fields)!r}")
        form, _, points, _, step_s, first_s, first, volts, middle_v, middle = map(
            float, fields
        )
        if form != 0 or first != 0 or min(step_s, volts) <= 0 or middle % 1:
            raise Turned(f"its preamble has numbers that can't be: {','.join(fields)}")
        return _Preamble(int(points), step_s, first_s, volts, middle_v, int(middle))

    def own_points(self, raw: RawWaveform) -> bool:
        return raw.preamble["RECORD"] == RAW

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        import numpy as np

        codes = np.frombuffer(raw.codes, dtype="i1")
        clipped = self.sample_meaning(raw).clipped
        return Waveform(
            channel=raw.channel,
            codes=codes,
            t0=float(raw.preamble["XZERO"]),
            dt=float(raw.preamble["XINCR"]),
            y_mult=float(raw.preamble["YMULT"]),
            y_off=float(raw.preamble["YOFF"]),
            y_zero=float(raw.preamble["YZERO"]),
            valid=validity(codes, rails=clipped),
            provenance={"rails": list(clipped), "sentinel_codes": [MISSING]},
        )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        inverted = {"1": True, "0": False}.get(raw.preamble["INVERTED"])
        return SampleMeaning((LOWEST, HIGHEST), raw.preamble["UNIT"], inverted)

    # untested: infiniivision-picture
    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """A PNG (p. 280)."""
        running, taken = self.running(ctx), self.services.wall()
        if running is None:
            raise ToolError("couldn't read whether the scope runs", unit=self.unit.name)
        if self._word(ctx, "screen.ink", _SWITCH):
            ctx.note(INK_SAVER)
        png = ctx.query_bytes(
            "screen.image",
            {"format": "PNG", "palette": "COLOR"},
            deadline_s=self.picture_within_s,
        )
        if not whole_png(png):
            raise ToolError(
                f"the picture came broken or cut off, in {len(png)} bytes",
                unit=self.unit.name,
                next_step="take it again",
            )
        return TimedScreenImage(png, {}, True, running, "unknown", taken)

    def fixed_outputs(self) -> Mapping[str, str]:
        return {"Gen Out": NOT_MANAGED} | STAYS_ON

    def outputs_inventory(self) -> list[str]:
        return [*self.fixed_outputs().values()]


class KeysightInfiniiVisionS(GeneratorEventScope, KeysightInfiniiVision):
    """The same scopes with the generator option, WAVEGEN (p. 763)."""

    model = PAIR.with_it
    family_label = "Keysight InfiniiVision (WaveGen)"
    identity_sequence = IdentitySequence()

    switched = ("GEN1",)
    generator_is = "The scope's own generator, Gen Out (GEN1) on the front:"
    # An owner's 3034T gave 300,000 bytes a second over USB, so that's under 2 s.
    # untested: infiniivision-speed
    most_at_once = 500_000
    points_within_s, picture_within_s = 5.0, 10.0
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to these scopes but a stop's last"
        " resort, since nobody on the project has seen what one does there"
    )
    # Until it has said which model it is, the one that has more to say.
    _profile = "dsox3000t"

    def check_identity(self, reply: str) -> Identity:
        found = super().check_identity(reply)
        self._profile = found.row.profile
        return found

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        return super().found_identity(reply)

    def _output(self) -> tuple[str, int | None]:
        """The 3000T's guide has the output's number in the command (3T p. 1156)."""
        if self._profile == "dsox3000t":
            return "generator.output_1", 1
        return "generator.output", None

    # untested: infiniivision-generator
    def read_output(self, ctx: SequenceContext, channel: str) -> OutputState:
        """P. 785."""
        entry, n = self._output()
        return self._word(ctx, entry, {"1": "on", "0": "off"}, n) or "unknown"

    def send_off(self, ctx: SequenceContext, channel: str) -> None:
        entry, n = self._output()
        ctx.send(entry, {"state": "OFF"} | ({"n": n} if n else {}))

    def fixed_outputs(self) -> Mapping[str, str]:
        if self._profile == "dsox2000x":
            return STAYS_ON
        return STAYS_ON | {"Power supply rejection test": REJECTION_TEST}

    def panel_stop(self) -> str:
        return (
            "At the scope, press Wave Gen only if it's lit: the key switches the output on"
            " and off, and it's lit while the output is on. If unsure, use the scope's power"
            " switch: the output is always off after that. If the scope has no generator"
            " option, or its trial is over, it may never answer this driver's questions."
            f" Then remove its entry with bench_file_edit and add it again with `driver` set"
            f" to {PAIR.without}."
        )


_SIGNED = bytes((code - MIDDLE) % 256 for code in range(256))
