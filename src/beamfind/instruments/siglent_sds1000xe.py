"""Siglent's SDS1104X-E, SDS1204X-E, SDS1202X-E and SDS1104X-U oscilloscopes.

Nobody on the project owns one. Every command is from Siglent's older programming guide,
EN02E (SDS PG). They share none of the commands of Siglent's newer scopes
(``siglent_sds.py``). What the guide leaves open, and what owners have published, is beside
the line that goes by it.

The points are the scope's own samples, one byte each, with no numbers beside them. So the
settings that tell their volts and times are read before and after.

An unknown question gets no answer, and a lost answer costs the connection. The guide has
one like that, for the number of points (p. 36), which is worked out here (``_recorded``)."""

import math
import re
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

from beamfind.catalog.scpi import ParsedCommand
from beamfind.config import UnitConfig
from beamfind.instruments.base import Identity, IdentitySequence, ToolError
from beamfind.scope.bitmap import png_of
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
)
from beamfind.scope.uncounted import (
    LONGER_BY,
    ChannelDetails,
    ScopeDetails,
    Turned,
    UncountedScope,
    digits_hide,
)
from beamfind.scope.waveform import Waveform, validity
from beamfind.transports.base import ContractViolation
from beamfind.transports.open import Usbtmc, Vxi11
from beamfind.workers import SequenceContext

DIVISIONS = 14  # p. 249
CODES_PER_DIV = 25  # p. 248
DIGITS = 3  # of its answers
# With both channels of a pair on, and with one (p. 33).
_SHORTER = {7_000: "7K", 70_000: "70K", 700_000: "700K", 7_000_000: "7M"}
_LONGER = {14_000: "14K", 140_000: "140K", 1_400_000: "1.4M", 14_000_000: "14M"}
# An SDS1104X-U has one memory: the longer ones are for one channel, the shorter for two and
# these for more (user manual UM0101E-E05A p. 45). The guide doesn't spell these.
# untested: sds1000xe-x-u
_SHORTEST = {3_500: "3.5K", 35_000: "35K", 350_000: "350K", 3_500_000: "3.5M"}
_LENGTHS = _SHORTEST | _SHORTER | _LONGER
_SWITCH = {"ON": True, "OFF": False}
_COUPLINGS = {"D1M": "dc", "A1M": "ac", "GND": "gnd"}
_SEND_COUPLING = {word: said for said, word in _COUPLINGS.items()}
_UNITS = {"V": "V", "A": "A"}
_MODES = {"AUTO": "auto", "NORM": "normal", "SINGLE": "single"}
_SLOPES = {"POS": "rising", "NEG": "falling", "WINDOW": "either"}
_SEND_SLOPE = {word: said for said, word in _SLOPES.items()}
_SOURCES = {f"C{n}": f"CH{n}" for n in range(1, 5)}
_SOURCES |= {"LINE": "line", "EX": "external", "EX5": "external/5"}
_ACQUISITIONS = {
    "SAMPLING": "sample", "PEAK_DETECT": "peak", "AVERAGE": "average",
    "HIGH_RES": "high_resolution",
}  # fmt: skip
_SEND_ACQUISITION = {word: said for said, word in _ACQUISITIONS.items()}
_TRIGGER_COUPLINGS = {
    "AC": "ac", "DC": "dc", "LFREJ": "low-frequency reject",
    "HFREJ": "high-frequency reject",
}  # fmt: skip
# The guide names them only in passing (p. 187). An owner has the last one but one.
_STATUS = {word.upper(): word for word in ("Arm", "Ready", "Auto", "Trig'd", "Stop")}
_STATUS |= {"FSTOP": "FStop", "ROLL": "Roll"}
# What stands in front of an answer, short or long, or nothing (p. 24).
_HEADER = re.compile(r"(?:[CD]\d+:)?[A-Z][A-Z_0-9]{2,} +")
_NUMBER = re.compile(r"([+-]?\d+\.?\d*(?:E[+-]?\d+)?) *(?:V|A|S|SA/S)?")
_DEPTH = re.compile(r"(\d+(?:\.\d+)?)([KM]?)")

# Owners lost commands right after a new time base, and one waits 50 ms after each.
# untested: sds1000xe-waits
AFTER_TIMEBASE_S = 0.6
AFTER_SET_S = 0.05
# At more, Linux's own driver lost the link of an owner's scope.
# untested: sds1000xe-usb-reads
MOST_AT_ONCE = 48

# untested: sds1000xe-delay-sign
SIGN = (
    "Nobody here has checked which way this scope's delay counts: owners measured it the"
    " other way round than Siglent's guide says."
)
# untested: sds1000xe-stopped
LEFT_STOPPED = (
    "The scope is stopped, and doesn't say which trigger mode it had. To let it go on, set"
    " a trigger mode with run true."
)
CALIBRATOR = (
    "The calibrator for probes, on the front: a square wave of 1 kHz. Beamfind can't"
    " switch it off."
)
TRIGGER_OUT = (
    "The Pass/Fail and Trigger Out connector on the rear. Beamfind doesn't switch it. It"
    " can pulse at each trigger, or if a pass/fail test was left running at the panel."
)
GENERATOR = (
    "Siglent's USB generator module, if one is plugged in, which only the SDS1104X-E and"
    " SDS1204X-E take. Beamfind can't see it, and doesn't switch its output off: do that at"
    " the scope's panel."
)
# untested: sds1000xe-force
FORCED = (
    "To end the wait, Beamfind set the trigger mode to auto. If the trigger came after all"
    " in that moment, this can be its recording."
)
TAKE_THE_MODULE = ("SDS1104X-E", "SDS1204X-E")  # data sheet EN04D, p. 1
NO_RECORDING = "the scope has no recording of it"


def _row(
    model: str,
    channels: int,
    megahertz: int,
    pid: str | None,
    lengths: Mapping[int, str] = _SHORTER | _LONGER,
    fastest_s: float = 1e-9,
) -> ScopeModelRow:
    return ScopeModelRow(
        idn_maker="Siglent Technologies",
        idn_model=model,
        pid=pid,
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        not_by_usb=pid is None,
        profile="sds1000xe",
        analog_channels=channels,
        bandwidth_hz=megahertz * 1e6,
        record_lengths=tuple(sorted(lengths)),
        seconds_per_div=(fastest_s, 100.0),
    )


# Siglent's data sheets, EN04D and the SDS1000X-U's (pp. 2 and 8). The USB IDs are from
# owners' programs, and the guide has none.
# untested: sds1000xe-usb-ids
_ROWS = (
    _row("SDS1104X-E", 4, 100, "ee38"),
    _row("SDS1204X-E", 4, 200, "ee38"),
    _row("SDS1202X-E", 2, 200, None),
    _row("SDS1104X-U", 4, 100, "1012", _LENGTHS, 2e-9),
)


class SiglentSDS1000XE(UncountedScope):
    model = "siglent_sds1000xe"
    # untested: sds1000xe-usb-reads
    # untested: sds1000xe-network
    reached_by = (
        Usbtmc(max_request=MOST_AT_ONCE, after_set_s=AFTER_SET_S),
        Vxi11(untried=True),
    )
    models = _ROWS
    vid = "f4ec"
    named_ids = MappingProxyType({
        "f4ed:ee3a": "It may be Siglent's SDS1202X-E, which Beamfind reaches only by its"
        " network port. Nothing is sent to it over USB."
    })  # fmt: skip
    catalog_file = "siglent_sds1000xe.json"
    family_label = "Siglent SDS1000X-E"
    checked_text = None
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    # untested: sds1000xe-new-recording
    # untested: sds1000xe-volts
    unsure = (
        "whether a recording that it calls new always is, and whether its times are right"
        " when the trigger isn't in the middle of the screen"
    )
    bench_sheet = "scope-sds1000xe"
    identity_sequence = IdentitySequence()
    # P. 42.
    probe_ratios = tuple(n * 10**p / 10 for p in range(6) for n in (1, 2, 5))[:16]
    codes_per_div = CODES_PER_DIV
    # untested: sds1000xe-old-settings
    points_are = (
        "Each channel is the scope's own samples. If its settings were changed since the"
        " recording, by hand or while the scope waited, its volts and times can be wrong."
        " The scope can't say whether its sequence mode is on, which splits its memory."
    )
    # untested: sds1000xe-most-points
    most_points = 1_250_000
    absent_next_step = (
        "check that the scope is on and connected, and that no other program uses its"
        " network port. Then call again: that opens a new connection. If it still doesn't"
        " answer, unplug its cable and plug it in again, and if that doesn't help, switch"
        " it off and on"
    )
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to these scopes, since an owner's"
        " failed on a clear"
    )
    capabilities = ScopeCapabilities(
        header_mode="none",
        probe_convention="attenuation",
        sentinels={},
        offset_ranges=((0.118, 2.0), (1.18, 20.0), (10.0, 200.0)),  # data sheet p. 9
        average_counts=(4, *(2**n for n in range(4, 11))),
        bw_limits=("20mhz", "full"),
        record_divisions=DIVISIONS,
    )
    lengths_listed = True
    digits_read = DIGITS
    own_samples = True
    # Over USB a picture is 16,000 reads. At an owner's 2.5 ms each that's 40 s.
    # untested: sds1000xe-usb-reads
    slow_link_s = 120.0
    says_if_locked = False
    _takes_module = True  # until it has said which model it is
    zoom_matters = False  # the points are those of the whole recording
    says_its_next_points = True
    # untested: sds1000xe-stopped
    stop_ends_settings = True
    left_stopped = LEFT_STOPPED
    _ran_in = None  # its trigger mode when it last ran, on this connection

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> object:
        from beamfind.sim.siglent_sds1000xe import SimSiglentSDS1000XE

        return SimSiglentSDS1000XE(serial=unit.instrument_serial, clock=clock)

    def _n(self, ctx: SequenceContext, ch: str) -> int:
        """A channel's number, if this model has it. Nothing is sent."""
        assert ctx.unit.identity is not None
        row = ctx.unit.identity.row
        if ch not in row.channel_names():
            raise ToolError(f"{row.idn_model} has no {ch}", unit=self.unit.name)
        return int(ch[2:])

    # Replies. One in none of the known forms is None: not read.

    def _reply(self, ctx: SequenceContext, entry: str, n: int | None = None) -> str:
        """Without what stands in front, which another program may have changed."""
        try:
            said = ctx.query(entry, n and {"n": n}).strip().upper()
        except ContractViolation:
            return ""
        return _HEADER.sub("", said, count=1)

    def _word[T](
        self, ctx: SequenceContext, entry: str, words: Mapping[str, T], n=None
    ) -> T | None:
        return words.get(self._reply(ctx, entry, n))

    def _real(self, ctx: SequenceContext, entry: str, n=None) -> float | None:
        return _number(self._reply(ctx, entry, n))

    def _above_0(self, ctx: SequenceContext, entry: str, n=None) -> float | None:
        value = self._real(ctx, entry, n)
        return value if value is not None and value > 0 else None

    # Direct queries

    def before_query(self, ctx: SequenceContext, parsed: ParsedCommand) -> None:
        """Refuse what this scope may not answer as it's set, since a lost answer costs
        the connection: a channel that it lacks, or the trigger's settings on a channel that
        isn't its source."""
        if "n" not in parsed.args:
            return
        ch = f"CH{parsed.args['n']}"
        self._n(ctx, ch)
        if parsed.entry.id.startswith("trigger."):
            now = self.trigger_get(ctx)
            if now.type != "edge" or now.source != ch:
                raise ToolError(
                    f"the scope may not answer {parsed.form.wire}: that needs an edge"
                    f" trigger on {ch}; it wasn't sent",
                    unit=self.unit.name,
                    next_step=f"{self.unit.name}_status has every setting that applies",
                )

    # Session

    def check_identity(self, reply: str) -> Identity:
        found = super().check_identity(reply)
        self._takes_module = found.row.idn_model in TAKE_THE_MODULE
        return found

    @classmethod
    def found_identity(cls, reply: str) -> Identity:
        return super().found_identity(reply)

    def on_connect(self, ctx: SequenceContext) -> None:
        """Nothing goes out: its answers are read in each form that they can have."""
        self._ran_in = None

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """The guide has no list of errors. What was set is read back."""
        return []

    def panel_lock_state(self, ctx: SequenceContext) -> PanelLock:
        """The guide knows no lock, so nothing is asked."""
        return "unknown"

    def panel_release(self, ctx: SequenceContext) -> None:
        """There's none to release."""

    # Channels

    def _limited(self, ctx: SequenceContext, n: int) -> str | None:
        """One answer has every channel (p. 43)."""
        said = self._reply(ctx, "channel.bandwidth").split(",")
        each = dict(zip(said[::2], said[1::2], strict=False))
        return {"ON": "20mhz", "OFF": "full"}.get(each.get(f"C{n}", ""))

    def channel_get(self, ctx: SequenceContext, ch: str) -> ChannelSettings:
        n = self._n(ctx, ch)
        return ChannelSettings(
            enabled=self._word(ctx, "channel.switch", _SWITCH, n),
            volts_per_div=self._above_0(ctx, "channel.scale", n),
            offset_v=self._real(ctx, "channel.offset", n),
            coupling=self._word(ctx, "channel.coupling", _COUPLINGS, n),
            probe_ratio=self._above_0(ctx, "channel.probe", n),
            bandwidth_limit=self._limited(ctx, n),
        )

    def channel_details(self, ctx: SequenceContext, ch: str) -> ChannelDetails:
        n = self._n(ctx, ch)
        return ChannelDetails(
            unit=self._word(ctx, "channel.unit", _UNITS, n),
            inverted=self._word(ctx, "channel.invert", _SWITCH, n),
        )

    def channel_set(
        self, ctx: SequenceContext, ch: str, change: ChannelChange
    ) -> ChannelSettings:
        """The probe ratio before the scale, which it moves (p. 49), and the scale before the
        offset, which an owner's scope moved with it."""
        n = self._n(ctx, ch)
        state = {True: "ON", False: "OFF"}.get(change.enabled)
        for entry, name, value in (
            ("probe", "ratio", change.probe_ratio),
            ("scale", "volts_per_div", change.volts_per_div),
            ("offset", "volts", change.offset_v),
            ("coupling", "coupling", _SEND_COUPLING.get(change.coupling)),
            ("switch", "state", state),
        ):
            if value is not None:
                ctx.send(f"channel.{entry}", {"n": n, name: value})
        if change.bandwidth_limit is not None:
            state = "ON" if change.bandwidth_limit == "20mhz" else "OFF"
            ctx.send("channel.bandwidth", {"channel": f"C{n}", "state": state})
        return self.channel_get(ctx, ch)

    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        """The guide knows no probe that sets its own."""
        return bool(self._n(ctx, ch))

    # Time

    def _recorded(self, ctx: SequenceContext) -> int | None:
        """How many points a recording has: the time across the screen at this rate, as the
        guide has it for its own examples (pp. 248 to 250)."""
        # untested: sds1000xe-points
        scale_s = self._above_0(ctx, "timebase.scale")
        rate = self._above_0(ctx, "acquire.rate")
        return None if None in (scale_s, rate) else round(DIVISIONS * scale_s * rate)

    def _middle_s(self, ctx: SequenceContext) -> float | None:
        """The time of the screen's middle, from the trigger. By the guide that's the delay
        itself (p. 174). Owners measured that a delay above 0 shows what comes earlier."""
        # untested: sds1000xe-delay-sign
        delay = self._real(ctx, "timebase.delay")
        return None if delay is None else 0.0 - delay

    def _depth(self, ctx: SequenceContext) -> int | None:
        found = _DEPTH.fullmatch(self._reply(ctx, "acquire.depth"))
        if found is None:
            return None
        return round(float(found[1]) * {"": 1, "K": 1e3, "M": 1e6}[found[2]]) or None

    def timebase_get(self, ctx: SequenceContext) -> Timebase:
        return Timebase(
            seconds_per_div=self._above_0(ctx, "timebase.scale"),
            delay_s=self._middle_s(ctx),
            record_length_nominal=self._depth(ctx),
            record_length_actual=self._recorded(ctx),
        )

    def timebase_set(self, ctx: SequenceContext, change: TimebaseChange) -> Timebase:
        """The depth last, and nothing right after a new time base, which can be lost."""
        if change.seconds_per_div is not None:
            ctx.send("timebase.scale", {"seconds_per_div": change.seconds_per_div})
            # untested: sds1000xe-waits
            self.sleep(AFTER_TIMEBASE_S)
        if change.delay_s is not None:
            ctx.send("timebase.delay", {"seconds": 0.0 - change.delay_s})
            if change.delay_s:
                ctx.note(
                    f"{SIGN} If the trigger isn't where you expect it on the screen, set"
                    " offset_s with the other sign.",
                    once=True,
                )
        if (depth := change.record_length_nominal) is not None:
            ctx.send("acquire.depth", {"points": _LENGTHS[depth]})
        return self.timebase_get(ctx)

    # Trigger

    def _selected(self, ctx: SequenceContext) -> tuple[str, dict[str, str]]:
        """The trigger's type, and what goes with it in pairs (p. 191)."""
        kind, *rest = self._reply(ctx, "trigger.select").split(",")
        return kind, dict(zip(rest[::2], rest[1::2], strict=False))

    def _mode(self, ctx: SequenceContext) -> str | None:
        """None for a stopped scope, which says ``STOP`` in its place, as owners found."""
        said = self._reply(ctx, "trigger.mode")
        if said in ("AUTO", "NORM"):
            self._ran_in = said
        return _MODES.get(said)

    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        """Only what applies to the type: the scope may not answer the rest."""
        kind, with_it = self._selected(ctx)
        source = slope = level = holdoff = None
        if kind == "EDGE":
            source = _SOURCES.get(with_it.get("SR", ""))
            if source is not None and source.startswith("CH"):
                n = int(source[2:])
                slope = self._word(ctx, "trigger.slope", _SLOPES, n)
                level = self._real(ctx, "trigger.level", n)
            if with_it.get("HT") == "TI":
                holdoff = _number(with_it.get("HV", ""))
        return TriggerSettings(
            type=kind.lower() if kind.isalpha() else None,
            mode=self._mode(ctx),
            source=source,
            slope=slope,
            level_v=level,
            holdoff_s=holdoff,
        )

    def trigger_set(
        self, ctx: SequenceContext, change: TriggerChange | LogicChange
    ) -> TriggerSettings:
        assert isinstance(change, TriggerChange)
        # P. 190. Each of these names its source, so that has to be known.
        if change.type or change.source or change.slope or change.holdoff_s:
            self._select(ctx, change)
        if change.mode is not None:
            mode = {"auto": "AUTO", "normal": "NORM"}[change.mode]
            ctx.send("trigger.mode", {"mode": mode})
        return self.trigger_get(ctx)

    def _select(self, ctx: SequenceContext, change: TriggerChange) -> None:
        kind, with_it = self._selected(ctx)
        if change.holdoff_s is not None and (change.type or kind.lower()) != "edge":
            raise ToolError(
                f"holdoff_s is only set for an edge trigger, and the scope's type is"
                f" {kind.lower() or 'not read'}",
                unit=self.unit.name,
                next_step="name the trigger's source too, which selects the edge trigger",
            )
        source = with_it.get("SR", "")
        if change.source is not None:
            line = change.source == "line"
            source = "LINE" if line else f"C{self._n(ctx, change.source)}"
        channel = _SOURCES.get(source, "")
        if not channel or (
            not channel.startswith("CH")
            and (change.slope, change.level_v) != (None, None)
        ):
            raise ToolError(
                "a slope and a level are only set on one of the scope's channels, and the"
                f" trigger's source is {channel or 'not read'}",
                unit=self.unit.name,
                next_step="name the trigger's source too",
            )
        chosen = {"type": "EDGE", "sr": "SR", "source": source}
        ctx.send("trigger.select", chosen)
        if change.slope is not None:
            slope = {"n": int(source[1:]), "slope": _SEND_SLOPE[change.slope]}
            ctx.send("trigger.slope", slope)
        if change.level_v is not None:
            ctx.send("trigger.level", {"n": int(source[1:]), "volts": change.level_v})
        if (
            change.holdoff_s is not None
        ):  # with no unit, as an owner's scope misread one
            held = {"ht": "HT", "hold": "TI", "hv": "HV", "seconds": change.holdoff_s}
            ctx.send("trigger.select", chosen | held)

    def scope_details(
        self, ctx: SequenceContext, trigger: TriggerSettings
    ) -> ScopeDetails:
        """The scope can't say whether its zoom or its sequence mode is on."""
        coupling = None
        if trigger.type == "edge" and (trigger.source or "").startswith("CH"):
            n = int(trigger.source[2:])
            coupling = self._word(ctx, "trigger.coupling", _TRIGGER_COUPLINGS, n)
        xy = self._word(ctx, "acquire.xy", _SWITCH)
        time_mode = {True: "xy", False: "yt"}.get(xy)
        if time_mode == "yt" and self.status_word(ctx) == "Roll":
            time_mode = "roll"
        history = self._word(ctx, "history", _SWITCH)
        other = "its history is on, which shows older recordings" if history else None
        if history is None:  # so that nothing is taken for one plain recording
            time_mode = None
        return ScopeDetails(
            sample_rate_hz=self._above_0(ctx, "acquire.rate"),
            time_mode=time_mode,
            trigger_coupling=coupling,
            points=self._recorded(ctx),
            other_mode=other,
            lengths=self._lengths(ctx),
        )

    def _lengths(self, ctx: SequenceContext) -> tuple[int, ...]:
        """The lengths that it takes with the channels that are on (p. 33). C1 and C2 share a
        converter, and so do C3 and C4. On an SDS1104X-U all four share one."""
        assert ctx.unit.identity is not None
        row = ctx.unit.identity.row
        names = row.channel_names()
        on = [
            self._word(ctx, "channel.switch", _SWITCH, self._n(ctx, c)) for c in names
        ]
        if None in on:
            return ()
        if row.idn_model == "SDS1104X-U":
            return tuple({0: _LONGER, 1: _LONGER, 2: _SHORTER}.get(sum(on), _SHORTEST))
        both = any(len(pair) == 2 and all(pair) for pair in (on[:2], on[2:]))
        return tuple(_SHORTER if both else _LONGER)

    # Acquisition

    def status_word(self, ctx: SequenceContext) -> str | None:
        """An owner's scope left this unanswered after a Single that ended a wait, until the
        next auto. So nothing asks between ``single`` and ``force``."""
        return self._word(ctx, "trigger.status", _STATUS)

    def says_stopped(self, word: str) -> bool:
        return word in ("Stop", "FStop")

    def acquisition_get(self, ctx: SequenceContext) -> AcquisitionSettings:
        word, _, number = self._reply(ctx, "acquire.type").partition(",")
        mode = _ACQUISITIONS.get(word)
        averages = int(number) if mode == "average" and number.isdecimal() else None
        running = self.running(ctx)
        return AcquisitionSettings(mode=mode, averages=averages, running=running)

    def acquisition_set(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> AcquisitionSettings:
        if change.mode == "average" or change.averages is not None:
            raise ToolError(
                "Beamfind doesn't set averages on this scope, which has no way to tell"
                " how many are done",
                unit=self.unit.name,
            )
        if change.mode is not None:
            ctx.send("acquire.type", {"type": _SEND_ACQUISITION[change.mode]})
        return self.acquisition_get(ctx)

    def run(self, ctx: SequenceContext) -> None:
        """Only a trigger mode lets it run, so nothing goes out to one that has a mode. The
        class asks for one if the scope is stopped, so this seldom needs its last one."""
        if self._mode(ctx) is not None:
            return
        if self._ran_in is None:
            raise ToolError(
                "the scope has stopped, and doesn't say which trigger mode it had",
                unit=self.unit.name,
                next_step="call again with a trigger mode, auto or normal, and run true",
            )
        ctx.send("trigger.mode", {"mode": self._ran_in})

    def stop(self, ctx: SequenceContext) -> None:
        self._mode(ctx)  # it can't be asked for afterwards
        ctx.send("acquire.stop")

    def single(self, ctx: SequenceContext) -> None:
        """An owner's scope that waited already ended its wait by this. The class forces the
        first one, which sets that right, and stops the scope before the second."""
        # untested: sds1000xe-stopped
        if (mode := self._mode(ctx)) is not None:
            ctx.note(f"The scope's trigger mode was {mode} before this.", once=True)
        ctx.send("trigger.mode", {"mode": "SINGLE"})

    def force(self, ctx: SequenceContext) -> None:
        """The guide has no command for it. In auto the scope triggers by itself."""
        # untested: sds1000xe-force
        ctx.send("trigger.mode", {"mode": "AUTO"})
        self.doubt(FORCED)

    def stop_after(self, ctx: SequenceContext) -> StopAfter | None:
        mode = self._mode(ctx)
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
        if not self.channel_on(ctx, ch):
            raise ToolError(
                f"{ch} is off, so it isn't on the screen", unit=self.unit.name
            )

    def _about(self, ctx: SequenceContext, ch: str) -> tuple[Any, ...]:
        """What tells the volts and the times of a channel's points."""
        time = [self._above_0(ctx, f"{e}") for e in ("timebase.scale", "acquire.rate")]
        about = self.channel_get(ctx, ch), self.channel_details(ctx, ch)
        return *about, *time, self._middle_s(ctx)

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: int
    ) -> RawWaveform:
        """All points of the recording (pp. 247 to 250)."""
        n = self._n(ctx, ch)
        if width != 1:
            raise ToolError("this scope's points are read as one byte each")
        self._check_on(ctx, ch)
        before = self._about(ctx, ch)
        channel, details, scale_s, rate, middle_s = before
        volts, offset = channel.volts_per_div, channel.offset_v
        if None in (volts, offset, details.unit, scale_s, rate, middle_s):
            raise ToolError(f"couldn't read {ch}'s settings", unit=self.unit.name)
        points = round(DIVISIONS * scale_s * rate)
        if points > self.most_points:
            raise ToolError(
                f"{ch} has {points} points, and Beamfind reads {self.most_points:,} at"
                " most",
                unit=self.unit.name,
                next_step="set a shorter record_length",
            )
        found = re.fullmatch(
            r"SP,(\d+),NP,(\d+),FP,(\d+)", self._reply(ctx, "waveform.setup")
        )
        if found is None:
            raise ToolError(
                "couldn't read which points the scope sends",
                unit=self.unit.name,
                next_step="switch the scope off and on, which resets that",
            )
        part = tuple(int(number) for number in found.groups())
        # A stopped scope can hold far more than its settings of now would give, and a longer
        # answer than there's room for costs the connection. So ask for a little more than
        # should be there, unless even twice its length fits. That says as well if there's
        # more.
        most = 0
        if (self._depth(ctx) or math.inf) * LONGER_BY > self.most_points:
            most = round(1.02 * points) + 2
        change = most or part not in ((0, 0, 0), (1, 0, 0))
        try:
            if change:  # another program's settings, which it gets back
                self._ask_for(ctx, (0, most, 0))
                said = self._reply(ctx, "waveform.setup")
                if not re.fullmatch(rf"SP,[01],NP,{most},FP,0", said):  # both are all
                    raise ToolError(
                        "the scope didn't take which points to send",
                        unit=self.unit.name,
                        next_step=(
                            "set a record_length of 140000 or less while the scope runs:"
                            " Beamfind then asks for no part. If that doesn't help, switch"
                            " the scope off and on, which resets it"
                        ),
                    )
            with ctx.busy(130, f"reading {ch}'s points"):
                self._check_on(ctx, ch)
                reply = ctx.query_bytes("waveform.data", {"n": n, "section": "DAT2"})
        finally:
            if change:
                with ctx.cleanup():
                    self._ask_for(ctx, part)
        codes = _block(reply)
        if (
            self._about(ctx, ch) != before
        ):  # nothing beside the points tells which it was
            raise ToolError(
                f"somebody changed {ch}'s settings or the time while its points were read,"
                " so their volts and times aren't known",
                unit=self.unit.name,
                next_step="take a new recording",
            )
        if abs(len(codes) - points) > 0.01 * points + 1:
            raise Turned(
                f"it has {'over ' * (len(codes) == most)}{len(codes)} points, which doesn't"
                " fit its settings, so what the scope holds may have been taken with others."
                " Let it run first"
            )
        codes = codes[:points]
        self._doubt_numbers(ch, before)
        half = scale_s * DIVISIONS / 2
        kept = {
            "XZERO": repr(middle_s - half),
            "XINCR": repr(1 / rate),
            "YMULT": repr(volts / CODES_PER_DIV),
            "YOFF": "0",
            "YZERO": repr(0.0 - offset),
            "UNIT": details.unit,
            "INVERTED": {None: "", True: "1", False: "0"}[details.inverted],
        }
        return RawWaveform(ch, kept, codes, width, None)

    def _ask_for(self, ctx: SequenceContext, part: tuple[int, ...]) -> None:
        every, points, first = part
        names = {"sp": "SP", "every": every, "np": "NP", "points": points}
        ctx.send("waveform.setup", names | {"fp": "FP", "first": first})

    def _doubt_numbers(self, ch: str, about: tuple[Any, ...]) -> None:
        """Say what the scope's own answers leave open."""
        channel, details, _, rate, middle_s = about
        unit = details.unit
        if middle_s:
            off = 2 * abs(middle_s)
            self.doubt(
                f"{SIGN} If the guide is right, all times here are off by {off:g} s."
            )
        # An answer has three digits, so a large number hides what the screen would show.
        if (hidden := digits_hide(channel.offset_v, DIGITS)) > (
            channel.volts_per_div / CODES_PER_DIV
        ):
            self.doubt(
                f"The scope gives {ch}'s offset with three digits only, so its values can all"
                f" be off by up to {hidden:g} {unit}."
            )
        if (hidden := digits_hide(middle_s, DIGITS)) > 1 / rate:
            self.doubt(
                "The scope gives its delay with three digits only, so all times can be off"
                f" by up to {hidden:g} s."
            )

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
            y_off=0.0,
            y_zero=float(raw.preamble["YZERO"]),
            valid=validity(codes, rails=clipped),
            provenance={"rails": list(clipped)},
        )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """The guide doesn't say where a signal is cut off. The screen has 8 divisions, and
        the codes go a little further, so what's at the screen's edge or beyond isn't taken
        for a reading."""
        # untested: sds1000xe-cut-off
        edge = 4 * CODES_PER_DIV
        inverted = {"1": True, "0": False}.get(raw.preamble["INVERTED"])
        return SampleMeaning((-edge, edge), raw.preamble["UNIT"], inverted)

    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """The scope has no PNG, so its bitmap becomes one (p. 143). It takes no setting."""
        # untested: sds1000xe-picture
        running, taken = self.running(ctx), self.services.wall()
        if running is None:
            raise ToolError("couldn't read whether the scope runs", unit=self.unit.name)
        bitmap = ctx.query_bytes("screen.image")
        try:
            png = png_of(bitmap)
        except ValueError as wrong:
            raise ToolError(
                f"the picture came broken or cut off, in {len(bitmap)} bytes: {wrong}",
                unit=self.unit.name,
                next_step="take it again",
            ) from wrong
        return TimedScreenImage(png, {}, True, running, "unknown", taken)

    def outputs_inventory(self) -> list[str]:
        return [CALIBRATOR, TRIGGER_OUT, GENERATOR]

    def fixed_outputs(self) -> Mapping[str, str]:
        return {"USB generator module": GENERATOR} if self._takes_module else {}


def _number(text: str) -> float | None:
    found = _NUMBER.fullmatch(text)
    return float(found[1]) if found else None


def _block(reply: bytes) -> bytes:
    """What the block holds, behind a few words and before two line feeds (p. 248). With no
    recording an owner got the words with no block."""
    # untested: sds1000xe-volts
    head = re.match(rb"[\x20-\x7e]{0,40}?#([1-9])", reply)
    start = head.end() + int(head[1]) if head else 0
    length = int(reply[head.end() : start]) if head else 0
    if length == 0:
        raise Turned(NO_RECORDING)
    data = reply[start : start + length]
    # An owner's scope sent one byte more when it was asked for more points than it had.
    if len(data) < length or len(reply[start + length :].strip(b"\n")) > 1:
        raise Turned(f"it came as {len(reply) - start} bytes with {length} announced")
    return data
