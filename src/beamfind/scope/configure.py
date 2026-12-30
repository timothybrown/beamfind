"""``CountingScope``'s configuration requests, checks and read-backs (Design 5.2).

The arguments have what the Tektronix takes built in, such as its record lengths. Another
type has a configure tool with arguments of its own, in the same frame
(``DigitalScope._configure``) and with the same result, ``ConfigureOut``."""

import dataclasses
import math
from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from beamfind.catalog.scpi import quantize_nr3, render_nr3
from beamfind.instruments.base import ToolError, ToolInput, ToolResult
from beamfind.scope.base import ImpedanceIn, unchanged
from beamfind.scope.types import (
    IN_UNIT,
    OWN_NAMES,
    AcquisitionChange,
    AcquisitionMode,
    Channel,
    ChannelChange,
    ChannelSettings,
    Line,
    LogicChange,
    TimebaseChange,
    TriggerChange,
)
from beamfind.words import listed

if TYPE_CHECKING:
    from beamfind.scope.counting import CountingScope
    from beamfind.scope.driver import DigitalScope, ScopeModelRow
    from beamfind.workers import SequenceContext

Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
LENGTHS = {"100k": 100_000, "1m": 1_000_000}
LABELS = {points: label for label, points in LENGTHS.items()}


# The bench, 2026-12-29.
TURNED = (
    "If this changed Invert on {}, the recording on the screen is from before it. That keeps"
    " its sign, though the screen shows it turned, and the acquisition count reads 0 now."
)


def _points(length: str | int | None) -> int | None:
    return LENGTHS[length] if isinstance(length, str) else length


class ChannelIn(ImpedanceIn):
    enabled: StrictBool | None = None
    volts_per_div: Number | None = Field(None, gt=0)
    offset_v: Number | None = None
    position_div: Number | None = Field(
        None, description="Divisions above the centre of the screen"
    )
    coupling: Literal["ac", "dc", "gnd"] | None = None
    probe_ratio: Number | None = Field(None, gt=0)
    bandwidth_limit: Literal["20mhz", "250mhz", "full"] | None = Field(
        None, description="250mhz: TDS only"
    )
    inverted: StrictBool | None = Field(None, description="MSO/DPO2000 only")
    unit: Literal["V", "A"] | None = Field(
        None, description="A for a current probe. MSO/DPO2000 only"
    )
    scale_per_div: Number | None = Field(
        None, gt=0, description="In the channel's unit, as offset is"
    )
    offset: Number | None = None
    amps_per_volt: Number | None = Field(
        None, gt=0, description="With unit A, in place of probe_ratio: 10 for 100 mV/A"
    )

    @model_validator(mode="after")
    def _one_name(self) -> ChannelIn:
        for own, volts in OWN_NAMES.items():
            if None not in (getattr(self, own), getattr(self, volts)):
                raise ValueError(f"give {volts} or {own}, not both")
        return self

    def asked(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True, exclude={"max_v"})

    def change(self) -> ChannelChange:
        """The same with the driver's names, which are those for volts."""
        asked = self.asked()
        return ChannelChange(**{OWN_NAMES.get(k, k): v for k, v in asked.items()})


Pod = Literal["D0-D7", "D8-D15"]
PODS: dict[Pod, Line] = {"D0-D7": "D0", "D8-D15": "D8"}
THRESHOLDS = {"ttl": 1.4, "ecl": -1.3}
Threshold = Annotated[Number, Field(ge=-20, le=20)] | Literal["ttl", "ecl"]


class LineIn(ToolInput):
    enabled: StrictBool | None = None
    # Prog 2-145 gives 30. The bench accepted 31 on 2026-12-21.
    label: str | None = Field(None, max_length=31)

    @field_validator("label")
    @classmethod
    def _printable(cls, label: str | None) -> str | None:
        if label is not None and any(c in '";' or not " " <= c <= "~" for c in label):
            raise ValueError("use printable ASCII without double quotes or semicolons")
        return label


class DigitalIn(ToolInput):
    lines: dict[Line, LineIn] = Field(default_factory=dict)
    thresholds: dict[Pod, Threshold] = Field(default_factory=dict)


class TimebaseIn(ToolInput):
    seconds_per_div: Number | None = None
    delay_s: Number | None = None
    record_length: Literal["100k", "1m"] | StrictInt | None = Field(
        None, description="TDS: in points"
    )
    trigger_percent: Number | None = Field(
        None,
        ge=0,
        le=100,
        description="TDS: trigger's place",
    )


# The scope silently clamped to these endpoints on 2026-12-21.
# Prog 2-322 instead gives 39.6 ns through 10 s.
LogicTime = Annotated[Number, Field(ge=2e-9, le=4)]


class LongerThan(ToolInput):
    longer_than_s: LogicTime


class ShorterThan(ToolInput):
    shorter_than_s: LogicTime


class ClockIn(ToolInput):
    line: Line
    edge: Literal["rising", "falling"]


class TriggerIn(ToolInput):
    type: Literal["edge", "pattern", "state"] | None = None
    pattern: dict[Line, Literal["high", "low"]] | None = Field(None, min_length=1)
    when: Literal["true"] | LongerThan | ShorterThan | None = None
    clock: ClockIn | None = None
    source: Channel | Line | Literal["line"] | None = None
    level_v: Number | None = None
    level: Number | None = Field(None, description="In the source's unit")
    slope: Literal["rising", "falling"] | None = None
    mode: Literal["auto", "normal"] | None = None
    # Within the family's own limits, which check_request knows.
    holdoff_s: Number | None = Field(None, gt=0)

    @field_validator("source", mode="before")
    @classmethod
    def _refuse_aux(cls, value: object) -> object:
        # untested: mso2000-aux-trigger
        if isinstance(value, str) and value.lower() == "aux":
            raise ValueError(
                "no bench scope has an AUX input, so its level query can't be verified"
            )
        return value

    @model_validator(mode="after")
    def _check_fields(self):
        if None not in (self.level_v, self.level):
            raise ValueError("give level_v or level, not both")
        if self.type in ("pattern", "state"):
            if not self.pattern:
                raise ValueError("give a pattern with at least one digital line")
            if any(v is not None for v in (self.source, self.at, self.slope)):
                raise ValueError("source, level_v and slope require an edge trigger")
            if self.type == "state":
                if not self.clock or self.when is not None:
                    raise ValueError("a state trigger takes a clock and no when")
                if self.clock.line in self.pattern:
                    raise ValueError("leave the clock line out of the pattern")
            elif self.clock:
                raise ValueError("a clock requires a state trigger")
        elif (
            self.pattern is not None or self.when is not None or self.clock is not None
        ):
            raise ValueError("pattern, when and clock require type pattern or state")
        return self

    @property
    def at(self) -> float | None:
        """The level, by either name."""
        return self.level if self.level_v is None else self.level_v

    def logic_change(self) -> LogicChange:
        assert self.pattern
        condition, seconds = "true", None
        if isinstance(self.when, LongerThan):
            condition, seconds = "longer_than", self.when.longer_than_s
        elif isinstance(self.when, ShorterThan):
            condition, seconds = "shorter_than", self.when.shorter_than_s
        clock = (self.clock.line, self.clock.edge) if self.clock else None
        return LogicChange(
            self.pattern, condition, seconds, clock, self.mode, self.holdoff_s
        )


class AcquisitionIn(ToolInput):
    mode: AcquisitionMode | None = None
    averages: StrictInt | None = None


class ConfigureIn(ToolInput):
    channels: dict[Channel, ChannelIn] = Field(default_factory=dict)
    digital: DigitalIn | None = None
    timebase: TimebaseIn = TimebaseIn()
    trigger: TriggerIn = TriggerIn()
    acquisition: AcquisitionIn = AcquisitionIn()
    run: StrictBool | None = None

    def empty(self) -> bool:
        if self.digital and self.digital.thresholds:
            return False
        sections = (
            *self.channels.values(),
            *(self.digital.lines.values() if self.digital else ()),
            self.timebase,
            self.trigger,
            self.acquisition,
        )
        return self.run is None and not any(
            s.model_dump(exclude_none=True) for s in sections
        )


class Setting(BaseModel):
    requested: bool | int | float | str
    accepted: bool | int | float | str


class DigitalOut(BaseModel):
    lines: dict[str, dict[str, Setting]] = Field(default_factory=dict)
    thresholds: dict[str, Setting] = Field(default_factory=dict)


class ConfigureOut(ToolResult):
    _generation: int = PrivateAttr()
    channels: dict[str, dict[str, Setting]] = Field(default_factory=dict)
    digital: DigitalOut = Field(
        default_factory=DigitalOut,
        exclude_if=lambda value: not value.lines and not value.thresholds,
    )
    timebase: dict[str, Setting] = Field(default_factory=dict)
    trigger: dict[str, Setting] = Field(default_factory=dict)
    acquisition: dict[str, Setting] = Field(default_factory=dict)
    run: Setting | None = None
    stop_after: Setting | None = None


def _setting(requested, read) -> Setting:
    return Setting(requested=requested, accepted="not read" if read is None else read)


def _settings(asked: dict, read) -> dict[str, Setting]:
    return {name: _setting(value, getattr(read, name)) for name, value in asked.items()}


def _channel_settings(asked: dict, read: ChannelSettings) -> dict[str, Setting]:
    # Status can show individual readings. Confirm a change only if the
    # final read also established the range at that gain and scale.
    scale, offset, unit = read.numbers
    if read.exact_probe_ratio is None:
        scale = None
    if scale is None:
        offset = None
    own = {"scale_per_div": scale, "offset": offset}
    in_volts = {OWN_NAMES[k]: v if unit == "V" else None for k, v in own.items()}
    found = own | in_volts
    return {
        name: _setting(
            value, found[name] if name in found else getattr(read, name, None)
        )
        for name, value in asked.items()
    }


def _check_offset_limit(
    driver: DigitalScope,
    ch: str,
    volts: Fraction,
    input_scale: Fraction | None,
    *,
    source: str,
    evidence: str,
    gain: Fraction,
    next_step: str | None,
    unit: str = "V",
) -> None:
    # Prog 2-102, 2-105. Select the band at the scope input and compare
    # in tip volts. Without a scale only the largest limit can rule it out.
    limit = driver.capabilities.offset_limit(input_scale)
    offset = f"{ch}'s {source} offset {float(volts)} {unit}"
    if limit is None:
        raise ToolError(
            f"no offset range for {offset} with {evidence}", unit=driver.unit.name
        )
    tip = limit / gain
    if abs(volts) > tip:
        raise ToolError(
            f"{offset} exceeds the limit of ±{tip:.17g} {unit} at the probe tip"
            f" (±{float(limit)} V at the scope input) with {evidence}",
            unit=driver.unit.name,
            next_step=next_step,
        )


def check_offset(
    driver: DigitalScope,
    ch: str,
    change: ChannelChange,
    current: ChannelSettings | None = None,
) -> None:
    """Check the decimal request, then account for wire rounding and any
    known scale truncation. The gain is rounded *after* inversion (Tek
    Prog 2-105). Don't render readings again, even after a write."""
    volts = change.offset_v
    if volts is None:
        return
    ratio = change.probe_ratio
    exact_ratio = None if ratio is None else Fraction(str(ratio))
    scale = change.volts_per_div
    live_input = None
    unit = change.unit or "V"
    if current is not None:
        unit = change.unit or current.numbers[2] or "in a unit that wasn't read"
        # A new ratio cannot establish whether a scale read before that
        # change was possible at the old gain.
        scale = scale or current.numbers[0]
        if current.exact_probe_ratio is None or scale is None:
            missing = "probe ratio" if current.exact_probe_ratio is None else "scale"
            raise ToolError(
                f"couldn't read {ch}'s {missing} to check its offset",
                unit=driver.unit.name,
            )
        # A gain change preserves input V/div (bench 2026-12-19).
        # Recover it at the old gain before checking either new gain.
        if change.volts_per_div is None:
            live_input = Fraction(str(scale)) / current.exact_probe_ratio
        exact_ratio = exact_ratio or current.exact_probe_ratio
    if exact_ratio is None:
        return  # Needs a live probe reading.
    exact_scale = None if scale is None else Fraction(str(scale))
    requested = Fraction(str(volts))
    rendered = Fraction(render_nr3(volts))
    probe = (
        f"read gain {float(1 / exact_ratio)} (probe ratio {exact_ratio:.10g})"
        if ratio is None
        else f"requested probe ratio {ratio}"
    )

    for source in ("requested", "rendered"):
        wire_scale = None
        next_step = None
        if source == "rendered":
            if ratio is not None:
                if driver.capabilities.probe_convention == "gain":
                    exact_ratio = 1 / Fraction(render_nr3(1 / ratio))
                    probe = f"rendered gain {render_nr3(1 / ratio)}"
                else:
                    exact_ratio = Fraction(render_nr3(ratio))
                    probe = f"rendered probe ratio {render_nr3(ratio)}"
            if change.volts_per_div is not None:
                wire_scale = render_nr3(change.volts_per_div)
                exact_scale = Fraction(wire_scale)

        input_scale = live_input
        scale_text = "any scale"
        if exact_scale is not None:
            origin = "read" if change.volts_per_div is None else source
            scale_text = f"{origin} scale {float(exact_scale)} {unit}/div"
            if wire_scale is not None:
                predicted = driver.scale_for_offset(wire_scale)
                if predicted != exact_scale:
                    scale_text += f" truncated to {float(predicted)} {unit}/div"
                    exact_scale = predicted
                    if (
                        ratio is not None
                        and driver.capabilities.probe_convention == "gain"
                    ):
                        next_step = (
                            "The scope may round the gain to a step Beamfind can't predict."
                            " Set probe_ratio in its own call first so the next call can"
                            " check the scale and offset against the gain the scope kept."
                        )
            if input_scale is None:
                input_scale = exact_scale / exact_ratio

        # At the wire gain and scale, both the request and what we send
        # must fit, just as they must at read-back. Rounding the offset
        # down can otherwise postpone a known refusal until after a write.
        use_wire = source == "rendered" and abs(rendered) >= abs(requested)
        _check_offset_limit(
            driver,
            ch,
            rendered if use_wire else requested,
            input_scale,
            source="rendered" if use_wire else "requested",
            evidence=f"{probe} and {scale_text}",
            gain=1 / exact_ratio,
            next_step=next_step,
            unit=unit,
        )


def check_models(
    driver: DigitalScope,
    row: ScopeModelRow | None,
    *,
    channels: tuple[str, ...] = (),
    digital: bool = False,
    seconds_per_div: float | None = None,
    record_length: int | Literal["auto"] | None = None,
) -> None:
    """Before identification, at least one row must fit the entire request.
    The worker checks again against the row it identified before framing."""
    unit = driver.unit.name
    rows = driver.models if row is None else (row,)
    if digital:
        rows = tuple(r for r in rows if r.digital_channels)
        if not rows:
            name = row.idn_model if row else driver.family_label
            raise ToolError(f"{name} has no digital lines", unit=unit)
    for ch in channels:
        rows = tuple(r for r in rows if r.source_number(ch) is not None)
        if not rows:
            if row and ch.startswith("D"):
                raise ToolError(f"{row.idn_model} has no digital line {ch}", unit=unit)
            why = (
                f"this model has {row.analog_channels} channels"
                if row
                else f"no model in {driver.family_label} has that channel"
            )
            raise ToolError(f"can't use {ch} because {why}", unit=unit)
    if seconds_per_div is not None:
        wire = quantize_nr3(seconds_per_div)
        ranges = sorted({r.seconds_per_div for r in rows})
        rows = tuple(
            r
            for r in rows
            if r.seconds_per_div[0] <= seconds_per_div <= r.seconds_per_div[1]
            and r.seconds_per_div[0] <= wire <= r.seconds_per_div[1]
        )
        if not rows:
            spans = " or ".join(f"{low} to {high}" for low, high in ranges)
            raise ToolError(
                f"seconds_per_div and its rendered value must be in {spans}"
                f" on {row.idn_model if row else driver.family_label}",
                unit=unit,
            )
    if record_length is not None and not any(
        record_length in r.record_lengths for r in rows
    ):
        lengths = sorted({length for r in rows for length in r.record_lengths})
        raise ToolError(
            f"with these settings the record length must be {' or '.join(map(str, lengths))} points",
            unit=unit,
        )


def check_averages(driver: DigitalScope, count: int | None) -> None:
    counts = driver.capabilities.average_counts
    if count is not None and count not in counts:
        every = len(counts) > 2 and counts[-1] - counts[0] == len(counts) - 1
        choices = (
            f"from {counts[0]} to {counts[-1]}"
            if every
            else f"one of {', '.join(map(str, counts))}"
        )
        raise ToolError(f"averages must be {choices}", unit=driver.unit.name)


def _level_pod(args: ConfigureIn, source: str, unit: str) -> Pod | None:
    level = args.trigger.at
    if level is None or not source.startswith("D"):
        return None
    # One threshold per eight inputs (User pp. 59–60, Prog 2-317).
    pod = "D0-D7" if int(source[1:]) < 8 else "D8-D15"
    if args.digital and pod in args.digital.thresholds:
        raise ToolError(
            f"give either the {pod} threshold or trigger.level_v, not both", unit=unit
        )
    if not -20 <= level <= 20:
        raise ToolError(f"{pod} threshold must be within ±20 V", unit=unit)
    return pod


def check_request(
    driver: CountingScope, args: ConfigureIn, row: ScopeModelRow | None
) -> None:
    """All checks that need no live readings, including later sections."""
    caps = driver.capabilities
    unit = driver.unit.name
    trigger = args.trigger
    channels = tuple(args.channels)
    if args.digital:
        channels += tuple(args.digital.lines)
        channels += tuple(PODS[pod] for pod in args.digital.thresholds)
    if trigger.pattern:
        channels += tuple(trigger.pattern)
    if trigger.clock:
        channels += (trigger.clock.line,)
    if trigger.source and trigger.source != "line":
        channels += (trigger.source,)
    check_models(
        driver,
        row,
        channels=channels,
        digital=args.digital is not None or trigger.pattern is not None,
        seconds_per_div=args.timebase.seconds_per_div,
        record_length=_points(args.timebase.record_length),
    )
    given = {"delay": args.timebase.delay_s, "percent": args.timebase.trigger_percent}
    names = {"delay": "delay_s", "percent": "trigger_percent"}
    own = caps.trigger_place
    if any(value is not None for way, value in given.items() if way != own):
        raise ToolError(
            f"this scope takes timebase.{names[own]} to place the trigger in the record,"
            " and not the other way",
            unit=unit,
        )
    low, high = caps.holdoff_s
    if trigger.holdoff_s is not None and not low <= trigger.holdoff_s <= high:
        raise ToolError(f"holdoff_s must be from {low:g} to {high:g} s", unit=unit)
    if trigger.source == "line" and trigger.at is not None:
        raise ToolError(
            "a trigger level needs a channel source. The source is line", unit=unit
        )
    if trigger.source:
        _level_pod(args, trigger.source, unit)
    check_averages(driver, args.acquisition.averages)
    for ch, asked in args.channels.items():
        for name in ("inverted", "unit", "amps_per_volt"):
            if getattr(asked, name) is not None and not driver.sets_unit:
                raise ToolError(f"Beamfind doesn't set {name} on this scope", unit=unit)
        change = asked.change()
        bw = change.bandwidth_limit
        if bw is not None and bw not in caps.bw_limits:
            raise ToolError(
                f"{ch}'s bandwidth limit must be one of {', '.join(caps.bw_limits)}",
                unit=unit,
            )
        most = caps.position_div
        if change.position_div is not None and abs(change.position_div) > most:
            raise ToolError(
                f"{ch}'s position_div must be from -{most} to {most}", unit=unit
            )
        if change.impedance is not None and not caps.has_50_ohms:
            raise ToolError(
                f"{ch}'s input always has 1 megohm on this scope", unit=unit
            )
        if change.offset_v is not None and not caps.offset_ranges:
            raise ToolError(
                f"this scope has no offset for {ch}. position_div moves its trace",
                unit=unit,
            )
        ratio = change.probe_ratio
        if ratio is None:
            continue
        if caps.probe_ratios and ratio not in caps.probe_ratios:
            choices = ", ".join(map(str, caps.probe_ratios))
            raise ToolError(f"{ch}'s probe ratio must be one of {choices}", unit=unit)
        if caps.probe_convention == "gain" and not math.isfinite(
            quantize_nr3(1 / ratio)
        ):
            raise ToolError(
                f"{ch}'s probe ratio is too small to send as a gain", unit=unit
            )
        if asked.offset is None or asked.unit is not None:  # else its unit isn't known
            check_offset(driver, ch, change)


def _check_unit(
    driver: CountingScope,
    ctx: SequenceContext,
    ch: str,
    names: set[str],
    unit: str | None = None,
) -> None:
    """Refuse volts for a channel that would take them for amps, and amps for one in volts.
    ``names`` are those asked for, and ``unit`` the one that this call sets."""
    unit = unit or driver.channel_unit(ctx, ch)
    volts = {"volts_per_div", "offset_v", "level_v", "probe_ratio"}
    if driver.ratio_for_volts_alone:
        volts -= {"probe_ratio"}
    if unit == "V":
        wrong = names & {"amps_per_volt"}
        use = 'give unit "A" with it, or probe_ratio in its place'
    elif unit is None:
        wrong = names & (volts | {"amps_per_volt"})
        use = "try again, or look at the channel's unit at the scope"
    elif driver.sets_unit:
        wrong = names & (volts if unit == "A" else volts | {"amps_per_volt"})
        use = (
            "use scale_per_div, offset and the trigger's level, which are in the channel's"
            ' unit, and amps_per_volt for the probe. Or set its unit to "V"'
        )
    else:
        wrong = names & (volts | {"scale_per_div", "level"})
        use = (
            f"set it at the scope, or in {unit} with the scope's own command and"
            f' command_set, such as "{ch}:SCAle 0.5"'
        )
    if wrong:
        raise ToolError(
            f"{ch} is set to {unit or 'a unit that could not be read'}, so"
            f" {listed(sorted(wrong))} would be taken for something else;"
            f" {unchanged(ctx)}",
            unit=driver.unit.name,
            next_step=use,
        )


def _check_live(
    driver: CountingScope, ctx: SequenceContext, args: ConfigureIn
) -> str | None:
    """Check every dependency before writing even the first channel."""
    for ch, asked in args.channels.items():
        change = asked.change()
        ratio, scale = change.probe_ratio, change.volts_per_div
        if names := asked.asked().keys() & IN_UNIT:
            _check_unit(driver, ctx, ch, names, asked.unit)
        if ratio is not None:
            driver.require_probe_ratio(ctx, ch)
        if change.offset_v is not None and (
            None in (ratio, scale) or asked.offset is not None
        ):
            check_offset(driver, ch, change, driver.channel_get(ctx, ch))
    source = args.trigger.source
    if args.trigger.at is not None and source is None:
        source = driver.level_channel(ctx)
    if args.trigger.at is not None and source.startswith("CH"):
        name = "level_v" if args.trigger.level is None else "level"
        given = args.channels.get(source)
        _check_unit(driver, ctx, source, {name}, given and given.unit)
    return source


def apply_changes(
    driver: CountingScope, ctx: SequenceContext, args: ConfigureIn
) -> ConfigureOut:
    source = _check_live(driver, ctx, args)
    level_pod = _level_pod(args, source, driver.unit.name) if source else None
    result = ConfigureOut()
    result._generation = ctx.unit.generation
    # An analog trigger level is held to about the screen, which moves with its
    # channel's position (assumed). A level asked for in this call goes after it.
    scales = driver.capabilities.scale_moves_level
    changes = {ch: asked.change() for ch, asked in args.channels.items()}
    moved = {
        ch
        for ch, c in changes.items()
        if c.position_div is not None
        or (scales and (c.volts_per_div or c.probe_ratio or c.impedance))
    }
    before = None
    if moved and args.trigger.at is None:
        before = driver.trigger_get(ctx)
    for ch, channel in args.channels.items():
        asked, change = channel.asked(), changes[ch]
        if not asked:
            continue
        if change.offset_v is not None and (
            change.volts_per_div is not None or change.probe_ratio is not None
        ):
            # Rounding alone can put the offset in a different band. Check the
            # accepted basis before sending the offset (Prog 2-102, 2-109).
            basis = ChannelChange(
                volts_per_div=change.volts_per_div,
                probe_ratio=change.probe_ratio,
                impedance=change.impedance,
                inverted=change.inverted,
                unit=change.unit,
            )
            read = driver.channel_set(ctx, ch, basis)
            sent = dict.fromkeys(
                ("volts_per_div", "probe_ratio", "impedance", "inverted", "unit")
            )
            change = dataclasses.replace(change, **sent)
            check_offset(driver, ch, change, read)
        read = driver.channel_set(ctx, ch, change)
        result.channels[ch] = _channel_settings(asked, read)
        if channel.impedance == "50ohm" and channel.volts_per_div is None:
            now = (
                "not read"
                if read.volts_per_div is None
                else f"{read.volts_per_div:g} V"
            )
            result.notes.append(
                f"{ch}'s volts per division: {now}. At 50 ohms the scope lowers a larger scale"
                " by itself, and it stays there."
            )
    old, unit = before.reading if before is not None else (None, "")
    if before is not None and before.source in moved and old is not None:
        level, now_in = driver.trigger_get(ctx).reading
        name, was = f"{before.source}'s trigger level", f"{old:g} {unit}"
        if level is None:
            result.notes.append(
                f"{name} was {was}, and couldn't be read after these settings."
            )
        elif level != old:
            result.notes.append(
                f"{name} changed from {was} to {level:g} {now_in} with these settings. The"
                " scope rounds it and keeps it on the screen."
            )

    if digital := args.digital:
        for pod, value in digital.thresholds.items():
            volts = THRESHOLDS[value] if isinstance(value, str) else value
            read = driver.line_set(ctx, PODS[pod], threshold_v=volts)
            result.digital.thresholds[pod] = _setting(value, read.threshold_v)
            if read.threshold_v is not None and read.threshold_v != volts:
                result.notes.append(
                    f"{pod} threshold read back as {read.threshold_v} V instead of {volts} V."
                )
        for line, settings in digital.lines.items():
            if asked := settings.model_dump(exclude_none=True):
                result.digital.lines[line] = _settings(
                    asked, driver.line_set(ctx, line, **asked)
                )

    acquisition = args.acquisition.model_dump(exclude_none=True)
    change = AcquisitionChange(**acquisition)
    early = bool(acquisition) and driver.mode_limits_length
    if early:
        driver.acquisition_write(ctx, change)

    if timebase := args.timebase.model_dump(exclude_none=True):
        length = timebase.pop("record_length", None)
        read = driver.timebase_set(
            ctx, TimebaseChange(**timebase, record_length_nominal=_points(length))
        )
        result.timebase = _settings(timebase, read)
        if length is not None:
            kept = read.record_length_nominal
            if isinstance(length, str):
                kept = LABELS.get(kept, kept)
            result.timebase["record_length"] = _setting(length, kept)
        if "delay_s" in timebase and read.delay_on is not True:
            mode = "off" if read.delay_on is False else "not read"
            result.notes.append(f"Delay mode was {mode} on read-back.")

    if args.trigger.pattern:
        logic = args.trigger.logic_change()
        asked = {
            k: v
            for k, v in dataclasses.asdict(logic.settings()).items()
            if v is not None
        }
        result.trigger = _settings(asked, driver.trigger_set(ctx, logic))
        for key, label in (("when", "pattern condition"), ("holdoff_s", "holdoff")):
            setting = result.trigger.get(key)
            if setting and setting.requested != setting.accepted:
                result.notes.append(
                    f"The {label} read back as {setting.accepted} instead of"
                    f" {setting.requested} (times in seconds)."
                )
    elif trigger := args.trigger.model_dump(exclude_none=True):
        if trigger.keys() & {"source", "level_v", "level", "slope"}:
            trigger.setdefault("type", "edge")
        sent = {"level_v" if k == "level" else k: v for k, v in trigger.items()}
        expected = source if args.trigger.source is None else None
        read = driver.trigger_set(ctx, TriggerChange(**sent, expected_source=expected))
        result.trigger = _settings(
            {k: v for k, v in trigger.items() if k != "level"}, read
        )
        if "level" in trigger:
            result.trigger["level"] = _setting(trigger["level"], read.reading[0])
        if (
            before is not None
            and read.source in moved
            and read.source != before.source
            and (now := read.reading)[0] is not None
        ):
            result.notes.append(
                f"{read.source}'s trigger level is {now[0]:g} {now[1]} after the move."
            )
        if level_pod:
            result.notes.append(
                f"The trigger level sets the threshold for all eight lines on {level_pod}."
            )
            if read.level_v is not None and read.level_v != args.trigger.at:
                result.notes.append(
                    f"{level_pod} threshold read back as {read.level_v} V instead of {args.trigger.at} V."
                )

    if acquisition:
        if args.run is False:
            # STOP straight after the writes, then read what the scope kept.
            if not early:
                driver.acquisition_write(ctx, change)
            _, running = driver.stop_and_check(ctx)
            read_back = driver.acquisition_get(ctx)
            result.run = _setting(False, running)
        elif early:
            read_back = driver.acquisition_get(ctx)
        else:
            read_back = driver.acquisition_set(ctx, change)
        result.acquisition = _settings(acquisition, read_back)
    elif args.run is False:
        _, running = driver.stop_and_check(ctx)
        result.run = _setting(False, running)

    turned = [ch for ch, change in changes.items() if change.inverted is not None]
    if turned and args.run is None and driver.running(ctx) is False:
        result.notes.append(TURNED.format(listed(turned)))
    if args.run:
        driver.run(ctx)
        after = driver.stop_after(ctx)
        result.stop_after = _setting("runstop", after)
        if after != "runstop":
            result.notes.append("The scope didn't confirm continuous mode.")
        running = driver.running(ctx)
        result.run = _setting(True, running)
        if after == "runstop" and running and driver.stopped_single_wall is not None:
            driver.count_restarted()
    return result
