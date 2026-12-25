"""Rigol's DS1000Z oscilloscopes: the DS1054Z, DS1104Z, DS1074Z Plus and DS1104Z Plus.

Nobody on the project owns one. Every command is from Rigol's DS1000Z Programming Guide
of May 2019, PGA19110-1110 (DS1000Z PG). The loader doesn't offer this driver yet."""

import math
import re
import time
import zlib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from beamfind.config import UnitConfig
from beamfind.instruments.base import IdentitySequence, ToolError
from beamfind.scope.driver import (
    PanelLock,
    ScopeCapabilities,
    ScopeModelRow,
    StopAfter,
    TimedScreenImage,
)
from beamfind.scope.types import (
    AUTO,
    PNG_SIGNATURE,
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
    ChannelDetails,
    ChannelIn,
    ScopeDetails,
    ScreenStatus,
    SettingsIn,
    Turned,
    UncountedScope,
    amount,
)
from beamfind.scope.waveform import Waveform, validity
from beamfind.transports.base import ContractViolation
from beamfind.workers import SequenceContext

# What the replies say, and the words that go out for them.
_SWITCH = {"1": True, "0": False}
_COUPLINGS = {"AC": "ac", "DC": "dc", "GND": "gnd"}
_BANDWIDTHS = {"20M": "20mhz", "OFF": "full"}
_UNITS = {"VOLT": "V", "WATT": "W", "AMP": "A", "UNKN": "unknown"}
_TIME_MODES = {"MAIN": "yt", "XY": "xy", "ROLL": "roll"}
_SWEEPS = {"AUTO": "auto", "NORM": "normal", "SING": "single"}
_SLOPES = {"POS": "rising", "NEG": "falling", "RFAL": "either"}
_ACQUISITIONS = {
    "NORM": "sample", "AVER": "average", "PEAK": "peak", "HRES": "high_resolution",
}  # fmt: skip
_TRIGGER_COUPLINGS = {
    "AC": "ac", "DC": "dc", "LFR": "low-frequency reject", "HFR": "high-frequency reject",
}  # fmt: skip
_SOURCES = (
    {f"CHAN{n}": f"CH{n}" for n in range(1, 5)}
    | {f"D{n}": f"D{n}" for n in range(16)}
    | {"AC": "line"}
)
# DS1000Z PG p. 2-163. The holdoff isn't there for the second row (p. 2-165).
_HOLDOFF_TYPES = ("EDGE", "PULS", "RUNT", "WIND", "SLOP", "PATT", "DEL", "DUR")
_OTHER_TYPES = ("NEDG", "VID", "TIM", "SHOL", "RS232", "IIC", "SPI")
_TYPES = {word: word.lower() for word in _HOLDOFF_TYPES + _OTHER_TYPES}
_STATUS = ("TD", "WAIT", "RUN", "AUTO", "STOP")  # none explained, p. 2-164
_SEND = {
    "slope": {"rising": "POSitive", "falling": "NEGative", "either": "RFALl"},
    "mode": {"auto": "AUTO", "normal": "NORMal"},
    "acquisition": {
        "sample": "NORMal", "peak": "PEAK", "high_resolution": "HRESolution",
    },
}  # fmt: skip
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?")
_WHOLE = re.compile(r"[+-]?\d+")
_ERROR = re.compile(r'([+-]?\d+)\s*,\s*"?(.*?)"?')
_MOST_ERRORS = 30  # the guide doesn't say how many there can be

PROBES = tuple(float(f"{s}e{p}") for p in range(-2, 3) for s in (1, 2, 5)) + (1000.0,)
TIMES = tuple(float(f"{s}e{p}") for p in range(-9, 2) for s in (1, 2, 5))[2:]
SCALES = tuple(float(f"{s}e{p}") for p in range(-3, 2) for s in (1, 2, 5))[:13]  # at 1X
LENGTHS = (12_000, 120_000)  # with one channel on, and no more than one read can take
SLOW_S = 0.2  # s/div, from where the time offset has other limits, p. 2-161
CODES_PER_DIV = 25  # p. 2-228
SCREEN_POINTS = 1200

ABSENT_NEXT_STEP = (
    "check that the scope is on and connected, then call again: that opens a new"
    " connection. If it still doesn't answer, unplug its USB cable and plug it in again,"
    " and if that doesn't help, switch it off and on"
)
TRIGGER_OUT = (
    "The Trigger Out connector on the rear. Beamfind doesn't switch it. It can pulse if a"
    " pass/fail test was left running at the panel (DS1000Z PG p. 2-114)."
)
GENERATOR = (
    "it has a signal generator, which is an output that Beamfind wouldn't switch off,"
    " so this driver doesn't take it"
)


@dataclass(frozen=True, kw_only=True)
class RigolScopeRow(ScopeModelRow):
    """``refused`` is why Beamfind only recognises the model."""

    refused: str | None = None

    @property
    def supported(self) -> bool:
        return self.refused is None


def _row(model: str, megahertz: int, refused: str | None = None) -> RigolScopeRow:
    return RigolScopeRow(
        idn_maker="RIGOL TECHNOLOGIES",
        idn_model=model,
        pid="04ce",  # p. 1-4
        name_seen=False,
        bench_checked=frozenset(),
        from_manual=True,
        profile="ds1000z",
        analog_channels=4,
        bandwidth_hz=megahertz * 1e6,
        record_lengths=LENGTHS,
        seconds_per_div=(TIMES[0], TIMES[-1]),
        refused=refused,
    )


# P. II, and p. 1-4 for the DS1104Z.
_ROWS = (
    _row("DS1054Z", 50),
    _row("DS1104Z", 100),
    _row("DS1074Z Plus", 70),
    _row("DS1104Z Plus", 100),
    _row("DS1074Z-S Plus", 70, GENERATOR),
    _row("DS1104Z-S Plus", 100, GENERATOR),
)


def _plain(model: str) -> str:
    """The guide doesn't say how *IDN? writes "Plus"."""
    return re.sub("[ -]+", " ", model).upper()


def _off_step(
    what: str, value: float | None, choices: tuple[float, ...], unit: str | None
) -> str | None:
    """Both of these name the nearest values that work. None as a value isn't asked."""
    if value is None or any(math.isclose(c, value, rel_tol=1e-6) for c in choices):
        return None
    near = [
        *[c for c in choices if c < value][-1:],
        *[c for c in choices if c > value][:1],
    ]
    nearest = " and ".join(amount(c, unit) for c in near)
    return f"{what} can't be {amount(value, unit)}. The nearest it can be: {nearest}"


def _outside(
    what: str,
    value: float | None,
    ends: tuple[float, float],
    unit: str | None,
    why: str,
) -> str | None:
    slack = 1e-9 * max(map(abs, ends))
    if value is None or ends[0] - slack <= value <= ends[1] + slack:
        return None
    low, high = (amount(end, unit) for end in ends)
    return f"{what} can't be {amount(value, unit)}. {why}, it goes from {low} to {high}"


def _whole_png(data: bytes) -> bool:
    """Every part there, unspoiled, from the first to the last, and nothing behind it."""
    at, kinds = len(PNG_SIGNATURE), []
    while data.startswith(PNG_SIGNATURE) and at + 12 <= len(data):
        size = int.from_bytes(data[at : at + 4])
        body, end = data[at + 4 : at + 8 + size], at + 12 + size
        if data[end - 4 : end] != zlib.crc32(body).to_bytes(4):
            return False
        kinds.append(body[:4])
        at = end
    ends = at == len(data) and kinds[:1] == [b"IHDR"] and kinds[-1:] == [b"IEND"]
    return ends and b"IDAT" in kinds


class RigolDS1000Z(UncountedScope):
    model = "rigol_ds1000z"
    models = _ROWS
    vid = "1ab1"  # p. 1-4
    catalog_file = "rigol_ds1000z.json"
    family_label = "Rigol DS1000Z"
    checked_text = None
    untested_sentence = (
        "Compare what it reads with the scope's screen before you rely on it."
    )
    identity_sequence = IdentitySequence()
    absent_next_step = ABSENT_NEXT_STEP
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to a DS1000Z, since nobody has seen"
        " what one does there"
    )
    capabilities = ScopeCapabilities(
        header_mode="none",
        probe_convention="attenuation",
        sentinels={},
        # At 1X, p. 2-11. From 500 mV a division up it's 100 V.
        offset_ranges=((math.nextafter(0.5, 0), 2.0), (math.inf, 100.0)),
        average_counts=tuple(2**n for n in range(1, 11)),
        bw_limits=("20mhz", "full"),
        record_divisions=12,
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
        from beamfind.sim.rigol_ds1000z import SimRigolDS1000Z

        return SimRigolDS1000Z("DS1054Z", serial=unit.instrument_serial, clock=clock)

    # Who it is

    @classmethod
    def row_for(cls, maker: str, model: str) -> ScopeModelRow | None:
        for row in cls.models:
            if _plain(row.idn_model) == _plain(model):
                return super().row_for(maker, row.idn_model)
        return None

    @classmethod
    def unlisted(cls, maker: str, model: str, reply: str) -> str:
        said = super().unlisted(maker, model, reply)
        if _plain(model) == "DS1074Z":
            return f"{said}: Rigol's programming guide has it only as a DS1074Z Plus"
        if _plain(model).startswith("MSO1"):
            return (
                f"{said}: Rigol's programming guide for the DS1000Z doesn't name it, and"
                " this driver knows no digital channels"
            )
        return said

    def row_problem(self, row: ScopeModelRow) -> str | None:
        assert isinstance(row, RigolScopeRow)
        return row.refused and f"model {row.idn_model}: {row.refused}"

    # Replies. One in none of the known forms is None: not read.

    def _reply(self, ctx: SequenceContext, entry: str, n: int | None = None) -> str:
        try:
            return ctx.query(entry, n and {"n": n}).strip()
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

    def _whole(self, ctx: SequenceContext, entry: str) -> int | None:
        reply = self._reply(ctx, entry)
        return int(reply) if _WHOLE.fullmatch(reply) else None

    def _n(self, ch: str) -> int:
        found = re.fullmatch("CH([1-4])", ch)
        if found is None:
            raise ToolError(
                f"{self.unit.name} has CH1 to CH4, and no {ch}", unit=self.unit.name
            )
        return int(found[1])

    # Session

    def on_connect(self, ctx: SequenceContext) -> None:
        """Reads only: the errors from before, so that no call takes them for its own,
        and whether the keys are locked."""
        for error in self.read_errors(ctx):
            ctx.note(f"The scope had this error from before: {error}")
        lock = self.panel_lock_state(ctx)
        notice = {
            "unlocked": None,
            "locked": "The keys at the scope's panel are locked, and not by Beamfind.",
            "unknown": "Whether the keys at the scope's panel are locked couldn't be read.",
        }

        def edit(notices: list[str]) -> list[str]:
            kept = [n for n in notices if n not in notice.values()]
            return kept if notice[lock] is None else [*kept, notice[lock]]

        ctx.edit_notices(edit)

    def collect_errors(self, ctx: SequenceContext) -> list[str]:
        return self.read_errors(ctx)

    def read_errors(self, ctx: SequenceContext) -> list[str]:
        """Each query takes one off (p. 2-150). 0 is taken for none left, which the guide
        doesn't say."""
        found = []
        while len(found) < _MOST_ERRORS:
            try:
                reply = ctx.query("system.error").strip()
            except ContractViolation as error:
                ctx.poison(str(error))
            error = _ERROR.fullmatch(reply)
            if error is None:
                ctx.poison(f":SYSTem:ERRor? read {reply!r}, not a number and a text")
            if int(error[1]) == 0:
                break
            found.append(f"{error[1]} {error[2]}")
        return found

    def panel_lock_state(self, ctx: SequenceContext) -> PanelLock:
        locked = self._word(ctx, "system.lock", _SWITCH)
        return {None: "unknown", True: "locked", False: "unlocked"}[locked]

    def panel_release(self, ctx: SequenceContext) -> None:
        ctx.send("system.lock", {"state": "OFF"})

    # Channels

    def channel_get(self, ctx: SequenceContext, ch: str) -> ChannelSettings:
        n = self._n(ch)
        return ChannelSettings(
            enabled=self._word(ctx, "channel.display", _SWITCH, n),
            volts_per_div=self._above_0(ctx, "channel.scale", n),
            offset_v=self._real(ctx, "channel.offset", n),
            coupling=self._word(ctx, "channel.coupling", _COUPLINGS, n),
            probe_ratio=self._above_0(ctx, "channel.probe", n),
            bandwidth_limit=self._word(ctx, "channel.bandwidth", _BANDWIDTHS, n),
        )

    def channel_details(self, ctx: SequenceContext, ch: str) -> ChannelDetails:
        n = self._n(ch)
        return ChannelDetails(
            unit=self._word(ctx, "channel.unit", _UNITS, n),
            inverted=self._word(ctx, "channel.invert", _SWITCH, n),
            fine_scale=self._word(ctx, "channel.fine_scale", _SWITCH, n),
        )

    def channel_set(
        self, ctx: SequenceContext, ch: str, change: ChannelChange
    ) -> ChannelSettings:
        """The probe ratio first, which moves the others (p. 2-14)."""
        n = self._n(ch)
        sends = (
            ("probe", "ratio", change.probe_ratio),
            ("scale", "volts_per_div", change.volts_per_div),
            ("offset", "volts", change.offset_v),
            ("coupling", "coupling", change.coupling and change.coupling.upper()),
            (
                "bandwidth",
                "limit",
                {word: sent for sent, word in _BANDWIDTHS.items()}.get(
                    change.bandwidth_limit
                ),
            ),
            ("display", "state", change.enabled),
        )
        for entry, name, value in sends:
            if value is not None:
                ctx.send(f"channel.{entry}", {"n": n, name: value})
        return self.channel_get(ctx, ch)

    def probe_ratio_settable(self, ctx: SequenceContext, ch: str) -> bool:
        """The scope knows no probe that sets its own."""
        return bool(self._n(ch))

    # Time

    def timebase_get(self, ctx: SequenceContext) -> Timebase:
        depth = self._reply(ctx, "acquire.depth")
        points = int(depth) if depth.isdecimal() and int(depth) else None
        return Timebase(
            seconds_per_div=self._above_0(ctx, "timebase.scale"),
            delay_s=self._real(ctx, "timebase.offset"),
            record_length_nominal=AUTO if depth == "AUTO" else points,
            record_length_actual=points,
        )

    def timebase_set(self, ctx: SequenceContext, change: TimebaseChange) -> Timebase:
        if change.seconds_per_div is not None:
            ctx.send("timebase.scale", {"seconds_per_div": change.seconds_per_div})
        if change.record_length_nominal is not None:
            points = str(change.record_length_nominal).upper()
            ctx.send("acquire.depth", {"points": points})
        if change.delay_s is not None:
            ctx.send("timebase.offset", {"seconds": change.delay_s})
        return self.timebase_get(ctx)

    # Trigger

    def trigger_get(self, ctx: SequenceContext) -> TriggerSettings:
        """Only what applies to the type: the scope may not answer the rest."""
        kind = self._reply(ctx, "trigger.type")
        source = slope = level = None
        if kind == "EDGE":
            source = self._word(ctx, "trigger.edge.source", _SOURCES)
            slope = self._word(ctx, "trigger.edge.slope", _SLOPES)
            if source is not None and source.startswith("CH"):  # p. 2-168
                level = self._real(ctx, "trigger.edge.level")
        holdoff = None
        if kind in _HOLDOFF_TYPES:
            holdoff = self._above_0(ctx, "trigger.holdoff")
        return TriggerSettings(
            type=_TYPES.get(kind),
            mode=self._word(ctx, "trigger.sweep", _SWEEPS),
            source=source,
            slope=slope,
            level_v=level,
            holdoff_s=holdoff,
        )

    def trigger_set(
        self, ctx: SequenceContext, change: TriggerChange | LogicChange
    ) -> TriggerSettings:
        assert isinstance(change, TriggerChange)
        source = change.source
        if source is not None:
            source = "AC" if source == "line" else f"CHANnel{self._n(source)}"
        sends = (
            ("trigger.type", "type", change.type and change.type.upper()),
            ("trigger.edge.source", "source", source),
            ("trigger.edge.slope", "slope", _SEND["slope"].get(change.slope)),
            ("trigger.edge.level", "volts", change.level_v),
            ("trigger.holdoff", "seconds", change.holdoff_s),
            ("trigger.sweep", "sweep", _SEND["mode"].get(change.mode)),
        )
        for entry, name, value in sends:
            if value is not None:
                ctx.send(entry, {name: value})
        return self.trigger_get(ctx)

    def scope_details(
        self, ctx: SequenceContext, trigger: TriggerSettings
    ) -> ScopeDetails:
        coupling = noise = None
        if trigger.source is not None and trigger.source.startswith("CH"):
            coupling = self._word(ctx, "trigger.coupling", _TRIGGER_COUPLINGS)
            noise = self._word(ctx, "trigger.noise_reject", _SWITCH)
        return ScopeDetails(
            sample_rate_hz=self._above_0(ctx, "acquire.rate"),
            time_mode=self._word(ctx, "timebase.mode", _TIME_MODES),
            zoom=self._word(ctx, "timebase.zoom", _SWITCH),
            trigger_coupling=coupling,
            noise_reject=noise,
            trigger_position=self._whole(ctx, "trigger.position"),
        )

    # Acquisition

    def status_word(self, ctx: SequenceContext) -> str | None:
        return self._word(ctx, "trigger.status", {word: word for word in _STATUS})

    def says_stopped(self, word: str) -> bool:
        """The guide calls the state after a :STOP by this word (pp. 2-114, 2-224)."""
        return word == "STOP"

    def acquisition_get(self, ctx: SequenceContext) -> AcquisitionSettings:
        mode = self._word(ctx, "acquire.type", _ACQUISITIONS)
        averages = self._whole(ctx, "acquire.averages") if mode == "average" else None
        running = self.running(ctx)
        return AcquisitionSettings(mode=mode, averages=averages, running=running)

    def acquisition_set(
        self, ctx: SequenceContext, change: AcquisitionChange
    ) -> AcquisitionSettings:
        if change.mode not in _SEND["acquisition"] or change.averages is not None:
            raise ToolError(
                "Beamfind doesn't set averages on this scope, which has no way to tell"
                " how many are done",
                unit=self.unit.name,
            )
        ctx.send("acquire.type", {"type": _SEND["acquisition"][change.mode]})
        return self.acquisition_get(ctx)

    def run(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.run")

    def stop(self, ctx: SequenceContext) -> None:
        ctx.send("acquire.stop")

    def stop_after(self, ctx: SequenceContext) -> StopAfter | None:
        sweep = self._word(ctx, "trigger.sweep", _SWEEPS)
        if sweep is None:
            return None
        return "sequence" if sweep == "single" else "runstop"

    # What the scope can take

    def problem(self, args: SettingsIn, now: ScreenStatus | None) -> str | None:
        """The guide has the ranges for 1X and 10X alone. For other ratios they're worked
        out, by the way that those two go (pp. 2-11, 2-14)."""
        return next(filter(None, self._problems(args, now)), None)

    def _problems(
        self, args: SettingsIn, now: ScreenStatus | None
    ) -> Iterator[str | None]:
        time, trigger = args.timebase, args.trigger
        for ch, asked in args.channels.items():
            yield _off_step(f"{ch}'s probe ratio", asked.probe_ratio, PROBES, None)
        yield _off_step("seconds_per_div", time.seconds_per_div, TIMES, "s")
        yield _outside("holdoff_s", trigger.holdoff_s, (16e-9, 10.0), "s", "Here")
        if trigger.source == "line" and trigger.level is not None:
            yield "a trigger level needs a channel as its source, not the mains"
        if time.record_length not in (None, AUTO):
            yield self._length_problem(args, now)
        if now is None:
            return
        if args.run and (trigger.mode or now.trigger.mode) == "single":
            yield (
                "in the single mode the scope takes one recording and stops. To let it"
                " run, set the trigger mode to auto or normal too"
            )
        for ch in args.channels:
            yield from self._channel_problems(args, now, ch)
        if trigger.level is not None:
            yield self._level_problem(args, now)
        if time.offset_s is not None:
            yield self._offset_problem(args, now)

    def _length_problem(self, args: SettingsIn, now: ScreenStatus | None) -> str | None:
        length, shares = args.timebase.record_length, (1, 2, 4)
        if now is not None:
            on = {ch: channel.enabled for ch, channel in now.channels.items()}
            on |= {
                c: a.enabled for c, a in args.channels.items() if a.enabled is not None
            }
            count = sum(state is not False for state in on.values())
            shares = ({0: 1, 1: 1, 2: 2}.get(count, 4),)
        if length in [n // share for share in shares for n in LENGTHS]:
            return None
        named = {1: "one channel", 2: "two channels", 4: "three or four"}
        choices = "; ".join(
            f"{LENGTHS[0] // share} or {LENGTHS[1] // share} with {named[share]} on"
            for share in shares
        )
        return (
            f"record_length can't be {length}. It can be auto, or {choices}. The larger is"
            " the longest that Beamfind takes, since a recording is read in one piece"
        )

    @staticmethod
    def _basis(
        args: SettingsIn, now: ScreenStatus, ch: str
    ) -> tuple[float | None, float | None, float | None]:
        """A channel's probe ratio, scale and offset after the call. None: that can't be
        told before it."""
        was, asked = now.channels[ch], args.channels.get(ch, ChannelIn())
        ratio, scale, offset = asked.probe_ratio, asked.scale_per_div, asked.offset
        if offset is None and ratio is None and scale is None:
            offset = was.offset
        if scale is None and was.scale_per_div and was.probe_ratio:
            scale = was.scale_per_div * (ratio or was.probe_ratio) / was.probe_ratio
        return ratio or was.probe_ratio, scale, offset

    def _channel_problems(
        self, args: SettingsIn, now: ScreenStatus, ch: str
    ) -> Iterator[str | None]:
        asked, was, unit = args.channels[ch], now.channels[ch], now.channels[ch].unit
        if asked.scale_per_div is None and asked.offset is None:
            return
        ratio, scale, _ = self._basis(args, now, ch)
        if ratio is None or scale is None:
            yield f"{ch}'s probe ratio or scale couldn't be read to check the request"
            return
        steps = tuple(float(f"{step * ratio:.6g}") for step in SCALES)
        name, probe = f"{ch}'s scale_per_div", f"With a {ratio:g}X probe"
        ends = (steps[0], steps[-1])
        yield _outside(name, asked.scale_per_div, ends, unit, probe)
        if not was.fine_scale and (
            off := _off_step(name, asked.scale_per_div, steps, unit)
        ):
            yield f"{off}. For one between them, switch the fine scale on at the scope"
        input_scale = Fraction(str(scale)) / Fraction(str(ratio))
        most = float(self.capabilities.offset_limit(input_scale)) * ratio
        why = f"{probe} and {amount(scale, unit)} per division"
        yield _outside(f"{ch}'s offset", asked.offset, (-most, most), unit, why)

    def _level_problem(self, args: SettingsIn, now: ScreenStatus) -> str | None:
        """It follows from its source's scale and offset (p. 2-168)."""
        source = args.trigger.source or now.trigger.source
        if source not in now.channels:
            return "a trigger level needs a channel as its source, so name one"
        _, scale, offset = self._basis(args, now, source)
        if scale is None or offset is None:
            return None  # what this call sets decides it, so it's checked again after
        ends = (-5 * scale - offset, 5 * scale - offset)
        why = f"With {source}'s scale and offset"
        unit = now.channels[source].unit
        return _outside("the trigger level", args.trigger.level, ends, unit, why)

    def _offset_problem(self, args: SettingsIn, now: ScreenStatus) -> str | None:
        """The time offset (p. 2-161)."""
        time, read = args.timebase, now.timebase
        switched = [asked.enabled for asked in args.channels.values()]
        if (time.seconds_per_div, time.record_length, args.run) != (None,) * 3 or any(
            state is not None for state in switched
        ):
            return None  # each moves the range, so it's checked again after
        scale = read.seconds_per_div
        if scale is None or now.running is None:
            return "the time per division or the run state couldn't be read"
        screen = self.capabilities.record_divisions * scale
        length = screen  # points / rate, p. 2-5
        if isinstance(read.record_length, int) and read.sample_rate_hz:
            length = read.record_length / read.sample_rate_hz
        if read.mode == "roll" and now.running:
            return "offset_s can't be set in roll mode while the scope runs"
        if read.mode == "roll":
            ends = (-screen, 0.0)
        elif now.running:
            ends = (-length / 2, 10 * scale if scale >= SLOW_S else 1.0)
        else:
            ends = (-length, 1 + length / 2)
        state = "running" if now.running else "stopped"
        why = f"At {scale:g} s per division and {state}"
        return _outside("offset_s", time.offset_s, ends, "s", why)

    # The screen's points

    def channel_on(self, ctx: SequenceContext, ch: str) -> bool:
        on = self._word(ctx, "channel.display", _SWITCH, self._n(ch))
        if on is None:
            raise ToolError(f"couldn't read whether {ch} is on", unit=self.unit.name)
        return on

    def _check_on(self, ctx: SequenceContext, ch: str) -> None:
        if not self.channel_on(ctx, ch):
            raise ToolError(
                f"{ch} is off, so it isn't on the screen", unit=self.unit.name
            )

    def waveform_read(
        self, ctx: SequenceContext, ch: str, *, width: int
    ) -> RawWaveform:
        """The 1200 points of the screen (pp. 2-222 to 2-230), and beside them what tells
        their volts and times. Samples and offset lose 128, since a recording's are
        signed. The numbers are read before and after, and have to fit the scale: a
        channel that isn't in the recording may answer with noise."""
        n = self._n(ch)
        if width != 1:
            raise ToolError("this scope's points are read as one byte each")
        self._check_on(ctx, ch)
        for entry, name, value, reads in (
            ("source", "source", f"CHANnel{n}", f"CHAN{n}"),
            ("mode", "mode", "NORMal", "NORM"),
            ("format", "format", "BYTE", "BYTE"),
            ("start", "point", 1, "1"),
            ("stop", "point", SCREEN_POINTS, str(SCREEN_POINTS)),
        ):
            ctx.send(f"waveform.{entry}", {name: value})
            if (reply := self._reply(ctx, f"waveform.{entry}")) != reads:
                raise ToolError(
                    f"the scope didn't take the waveform's {entry}: it reads {reply!r},"
                    f" not {reads}",
                    unit=self.unit.name,
                )
        preamble = self._reply(ctx, "waveform.preamble")
        with ctx.busy(10, f"reading {ch} from the screen"):
            self._check_on(ctx, ch)
            codes = ctx.query_bytes("waveform.data")
        if len(codes) != SCREEN_POINTS:
            raise ToolError(
                f"{ch}'s points came as {len(codes)} bytes, not {SCREEN_POINTS}",
                unit=self.unit.name,
            )
        after = self._reply(ctx, "waveform.preamble")
        scale = self._above_0(ctx, "channel.scale", n)
        details = self.channel_details(ctx, ch)
        fields = preamble.split(",")
        numbers = [float(f) if _NUMBER.fullmatch(f) else math.nan for f in fields]
        if len(fields) != 10 or numbers[:3] != [0, 0, SCREEN_POINTS] or numbers[6] != 0:
            raise ToolError(
                f"{ch}'s preamble isn't that of the screen's {SCREEN_POINTS} points:"
                f" {preamble!r}",
                unit=self.unit.name,
            )
        if after != preamble:
            raise Turned("somebody was changing it while it was read")
        step, origin, reference = numbers[7:]
        fits = scale is not None and math.isclose(
            step, scale / CODES_PER_DIV, rel_tol=1e-3
        )
        if not fits or not math.isfinite(origin + reference + numbers[4] + numbers[5]):
            raise Turned(
                f"its numbers don't fit its scale ({fields[7]} a step), so it may not be"
                " in the recording that the scope holds"
            )
        if details.unit is None:
            raise ToolError(f"couldn't read {ch}'s unit", unit=self.unit.name)
        kept: dict[str, Any] = {
            "XZERO": fields[5],
            "XINCR": fields[4],
            "YMULT": fields[7],
            "YOFF": f"{origin + reference - 128:g}",
            "YZERO": "0",
            "UNIT": details.unit,
            "INVERTED": {None: "", True: "1", False: "0"}[details.inverted],
            "PREAMBLE": preamble,
        }
        signed = bytes(code ^ 128 for code in codes)  # the same as taking 128 off
        return RawWaveform(ch, kept, signed, 1, None)

    def to_waveform(self, raw: RawWaveform) -> Waveform:
        import numpy as np

        codes = np.frombuffer(raw.codes, dtype=np.int8)
        clipped = self.sample_meaning(raw).clipped
        return Waveform(
            channel=raw.channel,
            codes=codes,
            t0=float(raw.preamble["XZERO"]),
            dt=float(raw.preamble["XINCR"]),
            y_mult=float(raw.preamble["YMULT"]),
            y_off=float(raw.preamble["YOFF"]),
            y_zero=0.0,
            valid=validity(codes, rails=clipped),
            provenance={"rails": list(clipped)},
        )

    def sample_meaning(self, raw: RawWaveform) -> SampleMeaning:
        """0 is the bottom of the screen's range and 255 its top (p. 2-229)."""
        inverted = {"1": True, "0": False}.get(raw.preamble["INVERTED"])
        return SampleMeaning((0 - 128, 255 - 128), raw.preamble["UNIT"], inverted)

    def screen_image(self, ctx: SequenceContext) -> TimedScreenImage:
        """A PNG in colour, not inverted (p. 2-63). It takes no setting."""
        running, taken = self.running(ctx), self.services.wall()
        if running is None:
            raise ToolError("couldn't read whether the scope runs", unit=self.unit.name)
        asked = {"colour": True, "inverted": False, "format": "PNG"}
        png = ctx.query_bytes("screen.image", asked)
        if not _whole_png(png):
            raise ToolError(
                f"the picture came broken or cut off, in {len(png)} bytes",
                unit=self.unit.name,
                next_step="take it again",
            )
        return TimedScreenImage(png, {}, True, running, "unknown", taken)

    def outputs_inventory(self) -> list[str]:
        return [TRIGGER_OUT]
