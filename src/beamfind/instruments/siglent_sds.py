"""Siglent's SDS800X HD, SDS1000X HD, SDS2000X HD and SDS2000X Plus oscilloscopes.

Nobody on the project owns one. Every command is from Siglent's SDS Series Programming
Guide, EN11H (SDS PG). What the guide leaves open, and what owners have published, is
beside the line that goes by it.

The points are the scope's own samples, two bytes each. They're read with the numbers
that the scope gives beside them, and both have to fit its settings. A 2000X Plus at 8 bits
sends them in one byte, and they're kept as two like the others.

What sets one series apart from another is in ``_SERIES``."""

import math
import re
import struct
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.instruments.base import Identity, IdentitySequence, ToolError
from beamfind.scope.driver import (
    PanelLock,
    ScopeCapabilities,
    ScopeModelRow,
    StopAfter,
    TimedScreenImage,
)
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
from beamfind.scope.uncounted import (
    ChannelDetails,
    ScopeDetails,
    Turned,
    UncountedScope,
)
from beamfind.scope.waveform import Waveform, validity
from beamfind.transports.base import ContractViolation
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext


def _spelled[T](words: Mapping[str, T]) -> dict[str, T]:
    """What each word that the guide prints stands for, long and short, in capitals. The
    guide's answers are in mixed case."""
    short = {re.sub("[a-z]", "", word): value for word, value in words.items()}
    return short | {word.upper(): value for word, value in words.items()}


_SWITCH = _spelled({"ON": True, "OFF": False})
_REMOTE = _SWITCH | {"1": True, "0": False}  # p. 681 has only the words
_COUPLINGS = _spelled({"AC": "ac", "DC": "dc", "GND": "gnd"})
_BANDWIDTHS = _spelled({"20M": "20mhz", "FULL": "full", "200M": 200e6})
_UNITS = _spelled({"V": "V", "A": "A"})
_IMPEDANCES = _spelled({"ONEMeg": "1Mohm", "FIFTy": "50ohm"})
_EIGHT_BITS = _spelled({"8Bits": True, "10Bits": False})
_TIME_MODES = _spelled({"YT": "yt", "XY": "xy", "ROLL": "roll"})
# FTRIG takes one recording, so it's a single too (p. 731).
_MODES = _spelled(
    {"AUTO": "auto", "NORMal": "normal", "SINGle": "single", "FTRIG": "single"}
)
_SLOPES = _spelled({"RISing": "rising", "FALLing": "falling", "ALTernate": "either"})
_ACQUISITIONS = _spelled({
    "NORMal": "sample", "PEAK": "peak", "AVERage": "average", "ERES": "high_resolution",
})  # fmt: skip
_TRIGGER_COUPLINGS = _spelled({
    "AC": "ac", "DC": "dc", "LFREJect": "low-frequency reject",
    "HFREJect": "high-frequency reject",
})  # fmt: skip
_SOURCES = {f"D{n}": f"D{n}" for n in range(16)}
_SOURCES |= {f"C{n}": f"CH{n}" for n in range(1, 5)}
_SOURCES |= {"LINE": "line", "EX": "external", "EX5": "external/5"}
_TYPE = re.compile("[A-Z][A-Z0-9]*")  # p. 734 has 24 of them
_STATUS = {word.upper(): word for word in ("Arm", "Ready", "Auto", "Trig'd", "Stop")}
_STATUS["ROLL"] = "Roll"  # p. 733
_STATUS["FSTOP"] = "FStop"  # not in the guide: another program takes it for stopped
_SEND = {
    "slope": {"rising": "RISing", "falling": "FALLing", "either": "ALTernate"},
    "mode": {"auto": "AUTO", "normal": "NORMal"},
    "acquisition": {"sample": "NORMal", "peak": "PEAK"},
    "bandwidth": {"20mhz": "20M", "full": "FULL"},
    "impedance": {"1Mohm": "ONEMeg", "50ohm": "FIFTy"},
}
# Pp. 47 and 48. The scope takes the longer ones only with fewer channels on. A 2000X has those
# that begin with a 2 with one channel on, and the others with more.
_DEPTHS = {10_000: "10K", 100_000: "100K", 1_000_000: "1M", 10_000_000: "10M"}
_DEPTHS |= {25_000_000: "25M", 50_000_000: "50M", 100_000_000: "100M"}
_DEPTHS |= {20_000: "20K", 200_000: "200K", 2_000_000: "2M"}
_DEPTHS |= {20_000_000: "20M", 200_000_000: "200M"}
_BY_10 = (10_000, 100_000, 1_000_000, 10_000_000, 25_000_000, 50_000_000, 100_000_000)
_BY_2 = tuple(times * 10**n for n in range(4, 9) for times in (1, 2))
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?")
_DEPTH = re.compile(r"(\d+(?:\.\d+)?)([KMG]?)")
_DIGITS = re.compile(r"CUST(?:OM)?,(\d+)")  # its other words have 7 and 14

DIVISIONS = 10  # p. 1037
DIGITS = 7  # what a number needs to read back as it was sent
# Owners lost commands for up to 0.5 s after a new time base.
# untested: sds800-waits
AFTER_TIMEBASE_S = 0.6

# untested: sds800-delay-sign
TIMES = (
    "The times of the points or the time offset may be wrong: the scope's own numbers for"
    " them don't agree. Compare an edge with the scope's screen."
)
# untested: sds800-panel-lock
STILL_LOCKED = (
    "Reading the points locked the scope's panel, and Beamfind couldn't unlock it."
)
ABSENT_NEXT_STEP = (
    "check that the scope is on and connected, then call again: that opens a new"
    " connection. If it still doesn't answer, unplug its cable and plug it in again,"
    " and if that doesn't help, switch it off and on"
)
CALIBRATOR = (
    "The calibrator for probes, on the front: a square wave of 1 kHz. Beamfind can't"
    " switch it off."
)
AUXILIARY_OUT = (
    "The Auxiliary Out connector on the rear. Beamfind doesn't switch it. It can pulse at"
    " each trigger, or if a mask test was left running at the panel."
)
GENERATOR = (
    "Siglent's USB generator module, if one is plugged in. Beamfind can't see it, and"
    " doesn't switch its output off: do that at the scope's panel."
)
# untested: sds2000-wavegen
WAVEGEN = (
    "The scope's own generator, on the WaveGen connector on the rear, if it has that option."
    " Beamfind can't see whether it's on, and doesn't switch it off: do that at the scope's"
    " panel."
)
NO_RECORDING = "the scope has no recording of it"


@dataclass(frozen=True)
class _Series:
    """What one series has. ``oldest`` is the first firmware that knows these commands (p. 24).
    ``eight_bits`` says that it has 8 bits as well, beside the 10 that somebody can choose."""

    oldest: str
    pid: str | None
    depths: tuple[int, ...]
    fastest_s: float = 1e-9  # a division, by its data sheet
    impedance: bool = False
    wavegen: bool = False
    # Whether it takes the USB generator module. The 2000X HD does beside its own generator
    # (its user manual EN01A, p. 36). The 2000X Plus's data sheet and manual have none.
    takes_module: bool = True
    eight_bits: bool = False


# By their profiles. The USB IDs are from owners' programs, and the guide has none.
# untested: sds-usb-ids
_SERIES = {
    "sds800xhd": _Series(
        "1.1.3.1", "1017", _BY_10, 2e-10
    ),  # the whole family's, p. 1033
    "sds1000xhd": _Series("1.1.0.2", None, _BY_10, impedance=True),
    "sds2000xhd": _Series("1.2.0.2", None, _BY_2, impedance=True, wavegen=True),
    "sds2000xplus": _Series(
        "1.3.5R3",
        "1011",
        _BY_2,
        5e-10,
        impedance=True,
        wavegen=True,
        takes_module=False,
        eight_bits=True,
    ),
}


def _rows(
    profile: str, name: str, models: Mapping[str, int]
) -> tuple[ScopeModelRow, ...]:
    """``models``: each number, whose last digit is how many channels it has, and its MHz."""
    series = _SERIES[profile]
    return tuple(
        ScopeModelRow(
            idn_maker="Siglent Technologies",
            idn_model=f"SDS{number}{name}",
            pid=series.pid,
            name_seen=False,
            bench_checked=frozenset(),
            from_manual=True,
            profile=profile,
            analog_channels=int(number[-1]),
            bandwidth_hz=megahertz * 1e6,
            record_lengths=series.depths,
            seconds_per_div=(series.fastest_s, 1000.0),
        )
        for number, megahertz in models.items()
    )


_ROWS = (
    # Siglent's data sheet, EN01E.
    *_rows(
        "sds800xhd",
        "X HD",
        {"802": 70, "804": 70, "812": 100, "814": 100, "822": 200, "824": 200},
    ),
    # Data sheet EN01G, and user manual EN01B for the two with 70 MHz.
    *_rows(
        "sds1000xhd",
        "X HD",
        {"1072": 70, "1074": 70, "1102": 100, "1104": 100, "1202": 200, "1204": 200},
    ),
    # Data sheet EN02B, and user manual EN01A for the first.
    *_rows("sds2000xhd", "X HD", {"2104": 100, "2204": 200, "2354": 350}),
    # Data sheet EN01D. The last is what a 2354X with the 500 MHz option says.
    *_rows(
        "sds2000xplus",
        "X Plus",
        {"2102": 100, "2104": 100, "2204": 200, "2354": 350, "2504": 500},
    ),
)


def _series(ctx: SequenceContext) -> _Series:
    assert ctx.unit.identity is not None
    return _SERIES[ctx.unit.identity.row.profile]


def _version(firmware: str) -> tuple[int, ...]:
    """The last four numbers, as owners have it: ``4.8.12.1.1.6.5`` is 1.1.6.5, and
    ``5.4.1.3.9R6`` is 1.3.9R6. Empty if there are fewer."""
    numbers = [int(n) for n in re.findall(r"\d+", firmware)][-4:]
    return tuple(numbers) if len(numbers) == 4 else ()


def _new_enough(found: Identity, unit: str | None) -> Identity:
    """Refuse firmware that only knows Siglent's older commands."""
    oldest = _SERIES[found.row.profile].oldest
    if (version := _version(found.firmware)) and version < _version(oldest):
        raise ToolError(
            f"this {found.row.idn_model} has firmware {found.firmware}, which only knows"
            f" Siglent's older commands. Beamfind needs {oldest} or newer (SDS PG EN11H p. 24)",
            unit=unit,
            next_step="update the scope's firmware: it's on Siglent's website",
        )
    return found


@dataclass(frozen=True)
class _Preamble:
    """What the scope says beside the points (pp. 1031 to 1033)."""

    channel: int  # 1 for C1
    points: int
    scale: float  # volts a division, without the probe
    offset: float  # and so is this
    codes_per_div: float
    step_s: float
    delay_s: float
    probe: float


class SiglentSDS(UncountedScope):
    model = "siglent_sds"
    # untested: sds-network
    reached_by = (Usbtmc(), Vxi11(untried=True))
    models = _ROWS
    vid = "f4ec"
    unlisted_ids = (
        "It may be one of Siglent's SDS1000X HD or SDS2000X HD scopes, whose USB IDs Beamfind"
        " doesn't know. These work by their network port. bench_scan's support_request has"
        " this ID: please send it."
    )
    catalog_file = "siglent_sds.json"
    family_label = "Siglent SDS"
    checked_text = None
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    # untested: sds800-new-recording
    # untested: sds800-volts
    unsure = (
        "whether a recording that it calls new always is, and whether its volts are right"
        " at each setting"
    )
    bench_sheet = "scope-sds800xhd"
    identity_sequence = IdentitySequence()
    probe_ratios = (1e-6, 1e6)  # p. 92
    any_ratio = True
    # How near a setting has to read back. The scope's own grid isn't known.
    # untested: sds800-read-back
    codes_per_div = 50
    # untested: sds800-old-settings
    points_are = (
        "Each channel is the scope's own samples. If its settings were changed since the"
        " recording, by hand or while the scope waited, its volts and times can be wrong."
    )
    own_samples = True
    bytes_a_point = 2
    # untested: sds800-most-points
    most_points = 1_250_000
    absent_next_step = ABSENT_NEXT_STEP
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to these scopes, since nobody on the"
        " project has seen what one does there"
    )
    capabilities = ScopeCapabilities(
        header_mode="none",
        probe_convention="attenuation",
        sentinels={},
        offset_ranges=((math.inf, 200.0),),  # the guide has no numbers (p. 91)
        average_counts=(4, *(2**n for n in range(4, 14))),  # p. 55
        bw_limits=("20mhz", "full"),
        record_divisions=DIVISIONS,
    )

    lengths_listed = True
    _wavegen = False  # until it has said which model it is
    _takes_module = True  # and so is this
    _unlocks = (
        False  # whether a read may have locked the panel, and nothing has undone it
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
        from beamfind.sim.siglent_sds import SimSiglentSDS

        return SimSiglentSDS(serial=unit.instrument_serial, clock=clock)

    # Who it is

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        said = super().unlisted(maker, model, reply)
        older = re.fullmatch(r"SDS[12]\d{3}.*", model.upper())
        return f"{said}: it may only know Siglent's older commands" if older else said

    def check_identity(self, reply: str) -> Identity:
        found = super().check_identity(reply)
        series = _SERIES[found.row.profile]  # refused or not
        self._wavegen, self._takes_module = series.wavegen, series.takes_module
        return _new_enough(found, self.unit.name)

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        return _new_enough(super().found_identity(reply), None)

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

    # Direct queries

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Refuse what this scope may not answer as it's set, since a lost answer costs
        the connection: a channel that it lacks, or an edge's settings without one."""
        if "n" in parsed.args:
            self._n(ctx, f"CH{parsed.args['n']}")
        entry = parsed.entry.id
        if entry.startswith("trigger.edge."):
            now = self.trigger_get(ctx)
            channel = (now.source or "").startswith("CH")
            if now.type != "edge" or (entry == "trigger.edge.level" and not channel):
                raise ToolError(
                    f"the scope may not answer {parsed.form.wire}: that needs an edge"
                    " trigger, and a level one of its channels; it wasn't sent",
                    unit=self.unit.name,
                    next_step=f"{self.unit.name}_status has every setting that applies",
                )

    # Session

    def on_connect(self, ctx: SequenceContext) -> None:
        """The scope gives three digits unless it's told otherwise (p. 41), which would
        round what was set. This changes only the form of its answers."""
        if self._unlocks and not ctx.taken_back:  # the read lost its answer
            self.panel_release(ctx)
            self._unlocks = False
        found = _DIGITS.fullmatch(self._reply(ctx, "format.digits"))
        if found is not None and int(found[1]) < DIGITS and not ctx.taken_back:
            ctx.send("format.digits", {"precision": "CUSTom", "digits": DIGITS})

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """The guide has no list of errors. What was set is read back."""
        return []

    def panel_lock_state(self, ctx: SequenceContext) -> PanelLock:
        locked = self._word(ctx, "system.remote", _REMOTE)
        return {None: "unknown", True: "locked", False: "unlocked"}[locked]

    def panel_release(self, ctx: SequenceContext) -> None:
        ctx.send("system.remote", {"state": "OFF"})

    # Channels

    def channel_get(self, ctx: SequenceContext, ch: str) -> ChannelSettings:
        n = self._n(ctx, ch)
        return ChannelSettings(
            enabled=self._word(ctx, "channel.switch", _SWITCH, n),
            volts_per_div=self._above_0(ctx, "channel.scale", n),
            offset_v=self._real(ctx, "channel.offset", n),
            coupling=self._word(ctx, "channel.coupling", _COUPLINGS, n),
            probe_ratio=self._above_0(ctx, "channel.probe", n),
            bandwidth_limit=self._word(ctx, "channel.bandwidth", _BANDWIDTHS, n),
        )

    def channel_details(self, ctx: SequenceContext, ch: str) -> ChannelDetails:
        n = self._n(ctx, ch)
        return ChannelDetails(
            unit=self._word(ctx, "channel.unit", _UNITS, n),
            inverted=self._word(ctx, "channel.invert", _SWITCH, n),
            impedance=self._word(ctx, "channel.impedance", _IMPEDANCES, n)
            if _series(ctx).impedance
            else None,
        )

    def channel_set(
        self, ctx: SequenceContext, ch: str, change: ChannelChange
    ) -> ChannelSettings:
        """The probe ratio before the scale, which it moves (p. 93), and the 50 ohms before
        both, which have fewer scales (p. 87)."""
        n = self._n(ctx, ch)
        if change.impedance is not None:
            ohms = _SEND["impedance"][change.impedance]
            ctx.send("channel.impedance", {"n": n, "ohms": ohms})
        if change.probe_ratio is not None:
            ratio = {"n": n, "kind": "VALue", "ratio": change.probe_ratio}
            ctx.send("channel.probe", ratio)
        sends = (
            ("scale", "volts_per_div", change.volts_per_div),
            ("offset", "volts", change.offset_v),
            ("coupling", "coupling", change.coupling and change.coupling.upper()),
            ("bandwidth", "limit", _SEND["bandwidth"].get(change.bandwidth_limit)),
            ("switch", "state", change.enabled),
        )
        for entry, name, value in sends:
            if value is not None:
                ctx.send(f"channel.{entry}", {"n": n, name: value})
        return self.channel_get(ctx, ch)

    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        """The guide knows no probe that sets its own."""
        return bool(self._n(ctx, ch))

    # Time

    def _held(self, ctx: SequenceContext) -> int | None:
        """How many points a channel of the recording has."""
        points = self._real(ctx, "acquire.points")
        return None if points is None else round(points)

    def _offset_s(self, ctx: SequenceContext) -> float | None:
        """The time of the screen's middle, from the trigger. The guide contradicts itself on
        which way the delay goes (pp. 687, 1035). An owner measured it on an SDS814X HD:
        above 0 is later, and it's the time of the reference point."""
        # untested: sds800-delay-sign
        delay, beside = self._real(ctx, "timebase.delay"), self._beside(ctx)
        return None if None in (delay, beside) else delay + beside

    def _beside(self, ctx: SequenceContext) -> float | None:
        """How much later than the reference point the middle is (p. 688)."""
        place = self._real(ctx, "timebase.reference")
        scale_s = self._above_0(ctx, "timebase.scale")
        if place is None or scale_s is None:
            return None
        return (0.5 - place / 100) * DIVISIONS * scale_s

    def _depth(self, ctx: SequenceContext) -> int | None:
        """The most points that a channel's recording may have (p. 47)."""
        found = _DEPTH.fullmatch(self._reply(ctx, "acquire.depth"))
        if found is None:
            return None
        times = {"": 1, "K": 1e3, "M": 1e6, "G": 1e9}[found[2]]
        return round(float(found[1]) * times) or None

    def timebase_get(self, ctx: SequenceContext) -> Timebase:
        rolls = self._word(ctx, "acquire.mode", _TIME_MODES) == "roll"
        return Timebase(
            seconds_per_div=self._above_0(ctx, "timebase.scale"),
            delay_s=None if rolls else self._offset_s(ctx),
            record_length_nominal=self._depth(ctx),
            record_length_actual=self._held(ctx) or None,
        )

    def timebase_set(self, ctx: SequenceContext, change: TimebaseChange) -> Timebase:
        """The depth last, and nothing right after a new time base, which can be lost."""
        depth = change.record_length_nominal
        if change.seconds_per_div is not None:
            ctx.send("timebase.scale", {"seconds_per_div": change.seconds_per_div})
            # untested: sds800-waits
            self.sleep(AFTER_TIMEBASE_S)
        if change.delay_s is not None:
            if (beside := self._beside(ctx)) is None:
                raise ToolError(
                    "couldn't read where the scope's reference point is",
                    unit=self.unit.name,
                )
            ctx.send("timebase.delay", {"seconds": change.delay_s - beside})
        if depth is not None:
            ctx.send("acquire.depth", {"points": _DEPTHS[depth]})
        return self.timebase_get(ctx)

    # Trigger

    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        """Only what applies to the type: the scope may not answer the rest."""
        kind = self._reply(ctx, "trigger.type").lower()
        source = slope = level = holdoff = None
        if kind == "edge":
            source = self._word(ctx, "trigger.edge.source", _SOURCES)
            slope = self._word(ctx, "trigger.edge.slope", _SLOPES)
            if source is not None and source.startswith("CH"):
                level = self._real(ctx, "trigger.edge.level")
            if self._reply(ctx, "trigger.edge.holdoff") == "TIME":
                holdoff = self._above_0(ctx, "trigger.edge.holdoff_time")
        return TriggerSettings(
            type=kind if _TYPE.fullmatch(kind.upper()) else None,
            mode=self._word(ctx, "trigger.mode", _MODES),
            source=source,
            slope=slope,
            level_v=level,
            holdoff_s=holdoff,
        )

    def trigger_set(
        self, ctx: SequenceContext, change: TriggerChange | LogicChange
    ) -> TriggerSettings:
        assert isinstance(change, TriggerChange)
        kind = change.type or self.trigger_get(ctx).type
        if change.holdoff_s is not None and kind != "edge":
            raise ToolError(
                f"holdoff_s is only set for an edge trigger, and the scope's type is"
                f" {kind or 'not read'}",
                unit=self.unit.name,
                next_step="name the trigger's source too, which selects the edge trigger",
            )
        source = change.source
        if source is not None:
            source = "LINE" if source == "line" else f"C{self._n(ctx, source)}"
        by_time = None if change.holdoff_s is None else "TIME"
        sends = (
            ("type", "type", change.type and change.type.upper()),
            ("edge.source", "source", source),
            ("edge.slope", "slope", _SEND["slope"].get(change.slope)),
            ("edge.level", "volts", change.level_v),
            ("edge.holdoff", "type", by_time),
            ("edge.holdoff_time", "seconds", change.holdoff_s),
            ("mode", "mode", _SEND["mode"].get(change.mode)),
        )
        for entry, name, value in sends:
            if value is not None:
                ctx.send(f"trigger.{entry}", {name: value})
        return self.trigger_get(ctx)

    def scope_details(
        self, ctx: SequenceContext, trigger: TriggerSettings
    ) -> ScopeDetails:
        """A stopped scope's rate may be its old one. ``zoom`` stays unread if another mode
        does, so that nothing is taken for a plain recording that may not be one."""
        coupling = noise = None
        if trigger.type == "edge":
            coupling = self._word(ctx, "trigger.edge.coupling", _TRIGGER_COUPLINGS)
            noise = self._word(ctx, "trigger.edge.noise_reject", _SWITCH)
        history = self._word(ctx, "history", _SWITCH)
        sequence = self._word(ctx, "acquire.sequence", _SWITCH)
        zoom = self._word(ctx, "timebase.zoom", _SWITCH)
        kind = self._acquires(ctx)[0]
        other = None
        if None in (history, sequence, kind):
            zoom = None
        elif history:
            other = "its history is on, which shows older recordings"
        elif sequence:
            other = "its sequence mode is on, which splits the memory"
        elif kind not in _SEND["acquisition"]:
            other = f"its acquisition mode is {kind}, which it works out by math"
        return ScopeDetails(
            sample_rate_hz=self._above_0(ctx, "acquire.rate"),
            time_mode=self._word(ctx, "acquire.mode", _TIME_MODES),
            zoom=zoom,
            trigger_coupling=coupling,
            noise_reject=noise,
            points=self._held(ctx),
            other_mode=other,
        )

    # Acquisition

    def status_word(self, ctx: SequenceContext) -> str | None:
        return self._word(ctx, "trigger.status", _STATUS)

    def says_stopped(self, word: str) -> bool:
        return word in ("Stop", "FStop")  # p. 731

    def _acquires(self, ctx: SequenceContext) -> tuple[str | None, str]:
        """The type, and the number that two of them come with (p. 55)."""
        word, _, number = self._reply(ctx, "acquire.type").partition(",")
        return _ACQUISITIONS.get(word), number

    def acquisition_get(self, ctx: SequenceContext) -> AcquisitionSettings:
        mode, number = self._acquires(ctx)
        averages = int(number) if mode == "average" and number.isdecimal() else None
        running = self.running(ctx)
        return AcquisitionSettings(mode=mode, averages=averages, running=running)

    def acquisition_set(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> AcquisitionSettings:
        """High resolution isn't sent, since this scope has it only as math: the read-back
        then says that it wasn't taken."""
        if change.mode == "average" or change.averages is not None:
            raise ToolError(
                "Beamfind doesn't set averages on this scope, which has no way to tell"
                " how many are done",
                unit=self.unit.name,
            )
        if change.mode in _SEND["acquisition"]:
            ctx.send("acquire.type", {"type": _SEND["acquisition"][change.mode]})
        return self.acquisition_get(ctx)

    def run(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.run")

    def stop(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.stop")

    def single(self, ctx: SequenceContext) -> None:
        ctx.send("trigger.mode", {"mode": "SINGle"})

    def force(self, ctx: SequenceContext) -> None:
        ctx.send("trigger.mode", {"mode": "FTRIG"})

    def stop_after(self, ctx: SequenceContext) -> StopAfter | None:
        mode = self._word(ctx, "trigger.mode", _MODES)
        if mode is None:
            return None
        return "sequence" if mode == "single" else "runstop"

    # The recording's points

    def channel_on(self, ctx: SequenceContext, ch: str) -> bool:
        on = self._word(ctx, "channel.switch", _SWITCH, self._n(ctx, ch))
        if on is None:
            raise ToolError(f"couldn't read whether {ch} is on", unit=self.unit.name)
        return on

    def _check_on(self, ctx: SequenceContext, ch: str) -> None:
        """Right before each question about its points, which could switch it on."""
        # untested: sds800-channel-off
        if not self.channel_on(ctx, ch):
            raise ToolError(
                f"{ch} is off, so it isn't on the screen", unit=self.unit.name
            )

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: int
    ) -> RawWaveform:
        """All points of the recording (pp. 1022 to 1037): the data first and then its
        preamble, since an owner got fewer points the other way round. Its settings are
        read before and after."""
        n = self._n(ctx, ch)
        if width != self.bytes_a_point:
            raise ToolError("this scope's points are read as two bytes each")
        self._check_on(ctx, ch)
        lock = self.panel_lock_state(ctx)
        points = self._held(ctx)
        if points is None or points > self.most_points:
            raise ToolError(
                f"{ch} has {points or 'an unknown number of'} points, and Beamfind reads"
                f" {self.most_points:,} at most",
                unit=self.unit.name,
                next_step="set a shorter record_length",
            )
        if points < 1:
            raise Turned(NO_RECORDING)
        narrow = _series(ctx).eight_bits and self._eight_bits(ctx)
        self._ask_for(ctx, n, points, "BYTE" if narrow else "WORD")
        before = self._about(ctx, ch)
        with ctx.busy(70, f"reading {ch}'s points"):
            self._check_on(ctx, ch)
            self._unlocks = lock == "unlocked"
            reply = ctx.query_bytes("waveform.data")
        # untested: sds800-panel-lock
        # An owner's scope locked its panel at a read.
        if lock == "unlocked" and self.panel_lock_state(ctx) != "unlocked":
            self.panel_release(ctx)
            if self.panel_lock_state(ctx) != "unlocked":  # a setting can get lost
                self.sleep(AFTER_TIMEBASE_S)
                self.panel_release(ctx)
                if self.panel_lock_state(ctx) != "unlocked":
                    ctx.note(STILL_LOCKED)
        self._unlocks = False
        codes = _block(reply, points, 1 if narrow else 2)
        self._check_on(ctx, ch)
        said = _preamble(_block(ctx.query_bytes("waveform.preamble")), narrow)
        ctx.send(
            "waveform.points", {"points": 0}
        )  # all, as another program may count on
        if said.channel != n:
            raise Turned("another program had the scope give another channel's points")
        if self._about(ctx, ch) != before:
            raise Turned("somebody was changing it while it was read")
        channel, details, scale_s, offset_s = before
        settings = (channel.volts_per_div, channel.offset_v, channel.probe_ratio)
        if None in (*settings, scale_s, details.unit):
            raise ToolError(f"couldn't read {ch}'s settings", unit=self.unit.name)
        half = scale_s * DIVISIONS / 2
        # untested: sds800-volts
        volts, offset = said.scale * said.probe, said.offset * said.probe
        fits = said.points == points and math.isclose(volts, settings[0], rel_tol=0.01)
        fits &= abs(offset - settings[1]) <= 0.01 * (abs(offset) + volts)
        fits &= math.isclose(said.probe, settings[2], rel_tol=0.01)
        fits &= abs(points * said.step_s - 2 * half) <= 0.01 * half + 2 * said.step_s
        if not fits:
            raise Turned(
                f"its numbers don't fit its settings ({said}), so what the scope holds may"
                " have been taken with others. Let it run first"
            )
        # P. 1036, as the same owner found it. The table on p. 1032 has it otherwise. If the
        # preamble's delay isn't the middle's time, say so.
        # untested: sds800-delay-sign
        if offset_s is not None and abs(said.delay_s - offset_s) > said.step_s / 2:
            self.doubt(TIMES)
        import numpy as np

        kept: dict[str, Any] = {
            "XZERO": repr(said.delay_s - half),
            "XINCR": repr(said.step_s),
            "YMULT": repr(volts / said.codes_per_div),
            "YOFF": "0",
            "YZERO": repr(0.0 - offset),
            "UNIT": details.unit,
            "INVERTED": {None: "", True: "1", False: "0"}[details.inverted],
            "CODES_PER_DIV": repr(said.codes_per_div),
        }
        # A recording is kept in two bytes, with the high one first.
        read = np.frombuffer(codes, dtype="i1" if narrow else "<i2").astype(">i2")
        if _series(ctx).eight_bits and not narrow and (read & 63).any():
            # The guide has 10 bits at the left end of 16 (p. 1036).
            raise Turned(
                "its points don't have the 10 bits that the scope is set to. If that was"
                " changed since the recording, change it back"
            )
        turned = (read * 256 if narrow else read).astype(">i2").tobytes()
        return RawWaveform(ch, kept, turned, width, None)

    def _eight_bits(self, ctx: SequenceContext) -> bool:
        """Whether it samples with 8 bits now. The guide wants one byte a point then, and two
        at 10 (p. 1030). What two would give at 8 it doesn't say."""
        eight = self._word(ctx, "acquire.resolution", _EIGHT_BITS)
        if eight is None:
            raise ToolError(
                "couldn't read whether the scope samples with 8 or 10 bits",
                unit=self.unit.name,
            )
        return eight

    def _ask_for(self, ctx: SequenceContext, n: int, points: int, width: str) -> None:
        """Say which points the next read gives. Other programs' settings stay in force."""
        # With the cache on, the points may not be the latest (p. 1023). These two aren't
        # read back: older firmware may not know them, and then they're as they should be.
        # The first is new in this edition (p. 20), and a question can cost the connection.
        # untested: sds800-cache-off
        ctx.send("waveform.cache", {"state": "OFF"})
        ctx.send("waveform.order", {"order": "LSB"})
        for entry, name, value in (
            ("source", "source", f"C{n}"),
            ("width", "width", width),
            ("interval", "points", 1),
            ("start", "point", 0),
            ("points", "points", points),
        ):
            ctx.send(f"waveform.{entry}", {name: value})
            reply = self._reply(ctx, f"waveform.{entry}")
            number = isinstance(value, int) and _NUMBER.fullmatch(reply)
            if (float(reply) if number else reply) != value:
                raise ToolError(
                    f"the scope didn't take the waveform's {entry}: it reads {reply!r},"
                    f" not {value}",
                    unit=self.unit.name,
                )

    def _about(self, ctx: SequenceContext, ch: str) -> tuple[Any, ...]:
        """What tells the volts and the times of a channel's points."""
        time = self._above_0(ctx, "timebase.scale"), self._offset_s(ctx)
        return self.channel_get(ctx, ch), self.channel_details(ctx, ch), *time

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        import numpy as np

        codes = np.frombuffer(raw.codes, dtype=">i2")
        clipped = self.sample_meaning(raw).clipped
        return Waveform(
            channel=raw.channel,
            codes=codes,
            t0=float(raw.preamble["XZERO"]),
            dt=float(raw.preamble["XINCR"]),
            y_mult=float(raw.preamble["YMULT"]),
            y_off=0.0,
            y_zero=float(raw.preamble["YZERO"]),
            valid=validity(codes, rails=clipped),
            provenance={"rails": list(clipped)},
        )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """The guide doesn't say where a signal is cut off. The scope's range is the 8
        divisions of its screen, and the codes go a little further, so what's at the
        screen's edge or beyond isn't taken for a reading."""
        # untested: sds800-cut-off
        edge = min(round(4 * float(raw.preamble["CODES_PER_DIV"])), 32752)
        inverted = {"1": True, "0": False}.get(raw.preamble["INVERTED"])
        return SampleMeaning((-edge, edge), raw.preamble["UNIT"], inverted)

    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """A PNG, which comes bare (p. 40). It takes no setting."""
        running, taken = self.running(ctx), self.services.wall()
        if running is None:
            raise ToolError("couldn't read whether the scope runs", unit=self.unit.name)
        png = ctx.query_bytes("screen.image", {"format": "PNG"})
        if not whole_png(png):
            raise ToolError(
                f"the picture came broken or cut off, in {len(png)} bytes",
                unit=self.unit.name,
                next_step="take it again",
            )
        return TimedScreenImage(png, {}, True, running, "unknown", taken)

    def outputs_inventory(self) -> list[str]:
        return [CALIBRATOR, AUXILIARY_OUT, *self.fixed_outputs().values()]

    def fixed_outputs(self) -> Mapping[str, str]:
        own = {"WaveGen": WAVEGEN} if self._wavegen else {}
        return own | ({"USB generator module": GENERATOR} if self._takes_module else {})


def _block(reply: bytes, points: int | None = None, each: int = 2) -> bytes:
    """What a block holds. The number in front of the points counts bytes on p. 1031 and
    points on p. 1035, so it can be either, if as many came. One or two line feeds follow,
    and the last of them is gone by here. With no recording, owners got a few words
    without a block, or one with nothing in it."""
    head = re.match(rb"#([1-9])", reply)
    start = 2 + int(head[1]) if head else 0
    length = int(reply[2:start]) if reply[2:start].isdigit() else 0
    if length == 0:
        raise Turned(NO_RECORDING)
    size = length if points is None else each * points
    data = reply[start:]
    if length not in (size, points) or data[size:] not in (b"", b"\n"):
        size = -1
    if len(data) < size or size < 0:
        raise Turned(f"it came as {len(data)} bytes with {length} announced")
    return data[:size]


def _preamble(data: bytes, narrow: bool) -> _Preamble:
    """Zeros while there's no recording, as an owner found. ``narrow``: one byte a point."""
    if len(data) < 346 or not data.startswith(b"WAVEDESC"):
        raise Turned(NO_RECORDING)

    def at(place: int, kind: str) -> Any:
        return struct.unpack_from(f"<{kind}", data, place)[0]

    if at(32, "h") != (not narrow) or (at(34, "h") and not narrow):
        raise Turned("its points didn't come in the form that was asked for")
    numbers = [at(place, "f") for place in (156, 160, 164, 176)]
    numbers += [at(180, "d"), at(328, "f")]
    if not all(map(math.isfinite, numbers)) or min(numbers[2], numbers[3]) <= 0:
        raise Turned(f"its preamble has numbers that can't be: {numbers}")
    # It can count a division in codes of one byte, 30 of them, or of two, which are 7680.
    # untested: sds2000-bits
    if numbers[2] < 256:
        numbers[2] *= 256
    return _Preamble(at(344, "h") + 1, at(116, "i"), *numbers)
