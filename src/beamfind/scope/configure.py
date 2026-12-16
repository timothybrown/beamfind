"""Scope configuration requests, checks and read-backs (Design 5.2)."""

import dataclasses
import math
from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    StrictBool,
    StrictInt,
    field_validator,
)

from beamfind.catalog.scpi import quantize_nr3, render_nr3
from beamfind.instruments.base import ToolError, ToolInput, ToolResult
from beamfind.scope.types import (
    AcquisitionChange,
    ChannelChange,
    ChannelSettings,
    OffsetBasis,
    TimebaseChange,
    TriggerChange,
)

if TYPE_CHECKING:
    from beamfind.scope.driver import ScopeDriver, ScopeModelRow
    from beamfind.workers import SequenceContext

Channel = Literal["CH1", "CH2", "CH3", "CH4"]
Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
LENGTHS = {"100k": 100_000, "1m": 1_000_000}
LABELS = {points: label for label, points in LENGTHS.items()}


class ChannelIn(ToolInput):
    enabled: StrictBool | None = None
    volts_per_div: Number | None = Field(None, gt=0)
    offset_v: Number | None = None
    coupling: Literal["ac", "dc", "gnd"] | None = None
    probe_ratio: Number | None = Field(None, gt=0)
    bandwidth_limit: Literal["20mhz", "full"] | None = None


class TimebaseIn(ToolInput):
    seconds_per_div: Number | None = None
    delay_s: Number | None = None
    record_length: Literal["100k", "1m"] | None = None


class TriggerIn(ToolInput):
    source: Channel | Literal["line"] | None = None
    level_v: Number | None = None
    slope: Literal["rising", "falling"] | None = None
    mode: Literal["auto", "normal"] | None = None
    # Prog 2-315.
    holdoff_s: Number | None = Field(None, ge=20e-9, le=8)

    @field_validator("source", mode="before")
    @classmethod
    def _refuse_aux(cls, value: object) -> object:
        if isinstance(value, str) and value.lower() == "aux":
            raise ValueError(
                "no bench scope has an AUX input, so its level query can't be verified"
            )
        return value


class AcquisitionIn(ToolInput):
    mode: Literal["sample", "average"] | None = None
    averages: StrictInt | None = None


class ConfigureIn(ToolInput):
    channels: dict[Channel, ChannelIn] = Field(default_factory=dict)
    timebase: TimebaseIn = TimebaseIn()
    trigger: TriggerIn = TriggerIn()
    acquisition: AcquisitionIn = AcquisitionIn()
    run: StrictBool | None = None

    def empty(self) -> bool:
        sections = (
            *self.channels.values(),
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


class ConfigureOut(ToolResult):
    _generation: int = PrivateAttr()
    channels: dict[str, dict[str, Setting]] = Field(default_factory=dict)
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
    if read.probe_ratio is None:
        read = dataclasses.replace(read, volts_per_div=None, offset_v=None)
    elif read.volts_per_div is None:
        read = dataclasses.replace(read, offset_v=None)
    return _settings(asked, read)


def _check_offset_limit(
    driver: ScopeDriver,
    ch: str,
    volts: Fraction,
    basis: OffsetBasis | None,
    *,
    source: str,
    evidence: str,
    gain: Fraction,
) -> None:
    caps = driver.capabilities
    offset = f"{ch}'s {source} offset {float(volts)} V"
    magnitude = abs(volts)
    if basis is None:
        # No scale until preflight. Only the largest limit can rule it out.
        limit = caps.offset_limit(None)
        if limit is not None and magnitude * gain <= limit:
            return
    else:
        if caps.offset_limit(basis.scale[1] * basis.gain[1]) is None:
            raise ToolError(
                f"no offset range covers all possible input scales for {offset}"
                f" with {evidence}",
                unit=driver.unit.name,
            )
        limit = basis.unproven_limit(caps.offset_ranges, magnitude)
        if limit is None:
            return
        if basis.possible(caps.offset_ranges, magnitude):
            raise ToolError(
                f"{offset} may exceed the {float(limit)} V input limit."
                f" The precision of the readings is insufficient to decide"
                f" with {evidence}",
                unit=driver.unit.name,
            )
    if limit is None:
        raise ToolError(
            f"no offset range for {offset} with {evidence}", unit=driver.unit.name
        )
    raise ToolError(
        f"{offset} exceeds the applicable input limit (at most {float(limit)} V)"
        f" with {evidence}",
        unit=driver.unit.name,
    )


def check_offset(
    driver: ScopeDriver,
    ch: str,
    change: ChannelIn | ChannelChange,
    current: ChannelSettings | None = None,
) -> None:
    """Check both the decimal request and the exact numbers on the wire.
    The gain is rounded *after* inversion (Tek Prog 2-105). Don't render
    readings again, including when rechecking the basis after a write."""
    volts = change.offset_v
    if volts is None:
        return
    ratio = change.probe_ratio
    exact_ratio = None if ratio is None else Fraction(str(ratio))
    scale = change.volts_per_div
    if current is not None:
        # A new ratio cannot establish whether a scale read before that
        # change was possible at the old gain.
        scale = scale or current.volts_per_div
        if current.exact_probe_ratio is None or scale is None:
            missing = "probe ratio" if current.exact_probe_ratio is None else "scale"
            raise ToolError(
                f"couldn't read {ch}'s {missing} to check its offset",
                unit=driver.unit.name,
            )
        exact_ratio = exact_ratio or current.exact_probe_ratio
    if exact_ratio is None:
        return  # Needs a live probe reading.
    exact_scale = None if scale is None else Fraction(str(scale))
    # A replacement scale uses the gain reply alone, even if the old scale
    # was lost. Only two live readings can constrain each other.
    live = current.offset_basis if current and change.volts_per_div is None else None
    read_gain = current.reported_gain if current and ratio is None else None
    if live is not None and ratio is None:
        read_gain = live.gain
    probe = (
        f"read gain {float(1 / exact_ratio)} (probe ratio {exact_ratio:.10g})"
        if ratio is None
        else f"requested probe ratio {ratio}"
    )

    for source in ("requested", "rendered"):
        if source == "rendered":
            if ratio is not None:
                if driver.capabilities.probe_convention == "gain":
                    exact_ratio = 1 / Fraction(render_nr3(1 / ratio))
                    probe = f"rendered gain {render_nr3(1 / ratio)}"
                else:
                    exact_ratio = Fraction(render_nr3(ratio))
                    probe = f"rendered probe ratio {render_nr3(ratio)}"
            if change.volts_per_div is not None:
                exact_scale = Fraction(render_nr3(change.volts_per_div))

        gain = 1 / exact_ratio
        basis = None
        scale_text = "any scale"
        if exact_scale is not None:
            origin = "read" if change.volts_per_div is None else source
            scale_text = f"{origin} scale {float(exact_scale)} V/div"
            basis = OffsetBasis(
                read_gain or (gain, gain),
                live.scale if live else (exact_scale, exact_scale),
            )

        _check_offset_limit(
            driver,
            ch,
            Fraction(str(volts) if source == "requested" else render_nr3(volts)),
            basis,
            source=source,
            evidence=f"{probe} and {scale_text}",
            gain=gain,
        )


def check_models(
    driver: ScopeDriver,
    row: ScopeModelRow | None,
    *,
    channels: tuple[str, ...] = (),
    seconds_per_div: float | None = None,
    record_length: int | Literal["auto"] | None = None,
) -> None:
    """Before identification, at least one row must fit the entire request.
    The worker checks again against the row it identified before framing."""
    unit = driver.unit.name
    rows = driver.models if row is None else (row,)
    for ch in channels:
        rows = tuple(r for r in rows if int(ch[2:]) <= r.analog_channels)
        if not rows:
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


def check_averages(driver: ScopeDriver, count: int | None) -> None:
    counts = driver.capabilities.average_counts
    if count is not None and count not in counts:
        choices = ", ".join(map(str, counts))
        raise ToolError(f"averages must be one of {choices}", unit=driver.unit.name)


def check_request(
    driver: ScopeDriver, args: ConfigureIn, row: ScopeModelRow | None
) -> None:
    """All checks that need no live readings, including later sections."""
    caps = driver.capabilities
    unit = driver.unit.name
    trigger = args.trigger
    channels = tuple(args.channels)
    if trigger.source and trigger.source != "line":
        channels += (trigger.source,)
    check_models(
        driver,
        row,
        channels=channels,
        seconds_per_div=args.timebase.seconds_per_div,
        record_length=LENGTHS.get(args.timebase.record_length),
    )
    if trigger.source == "line" and trigger.level_v is not None:
        raise ToolError(
            "a trigger level needs a channel source. The source is line", unit=unit
        )
    check_averages(driver, args.acquisition.averages)
    for ch, change in args.channels.items():
        bw = change.bandwidth_limit
        if bw is not None and bw not in caps.bw_limits:
            raise ToolError(
                f"{ch}'s bandwidth limit must be one of {', '.join(caps.bw_limits)}",
                unit=unit,
            )
        ratio = change.probe_ratio
        if ratio is None:
            continue
        if caps.probe_convention == "gain" and not math.isfinite(
            quantize_nr3(1 / ratio)
        ):
            raise ToolError(
                f"{ch}'s probe ratio is too small to send as a gain", unit=unit
            )
        check_offset(driver, ch, change)


def _check_live(driver: ScopeDriver, ctx: SequenceContext, args: ConfigureIn) -> None:
    """Check every dependency before writing even the first channel."""
    for ch, change in args.channels.items():
        ratio, scale = change.probe_ratio, change.volts_per_div
        if ratio is not None:
            driver.require_probe_ratio(ctx, ch)
        if change.offset_v is not None and (ratio is None or scale is None):
            check_offset(driver, ch, change, driver.channel_get(ctx, ch))
    if args.trigger.level_v is not None and args.trigger.source is None:
        driver.level_channel(ctx)


def apply_changes(
    driver: ScopeDriver, ctx: SequenceContext, args: ConfigureIn
) -> ConfigureOut:
    _check_live(driver, ctx, args)
    result = ConfigureOut()
    result._generation = ctx.unit.generation
    for ch, channel in args.channels.items():
        asked = channel.model_dump(exclude_none=True)
        if not asked:
            continue
        change = ChannelChange(**asked)
        if change.offset_v is not None and (
            change.volts_per_div is not None or change.probe_ratio is not None
        ):
            # Rounding alone can put the offset in a different band. Check the
            # accepted basis before sending the offset (Prog 2-102, 2-109).
            basis = ChannelChange(
                volts_per_div=change.volts_per_div, probe_ratio=change.probe_ratio
            )
            read = driver.channel_set(ctx, ch, basis)
            change = dataclasses.replace(change, volts_per_div=None, probe_ratio=None)
            check_offset(driver, ch, change, read)
        result.channels[ch] = _channel_settings(
            asked, driver.channel_set(ctx, ch, change)
        )

    if timebase := args.timebase.model_dump(exclude_none=True):
        length = timebase.pop("record_length", None)
        read = driver.timebase_set(
            ctx, TimebaseChange(**timebase, record_length_nominal=LENGTHS.get(length))
        )
        result.timebase = _settings(timebase, read)
        if length is not None:
            nominal = read.record_length_nominal
            result.timebase["record_length"] = _setting(length, LABELS.get(nominal))
        if "delay_s" in timebase and read.delay_on is not True:
            mode = "off" if read.delay_on is False else "not read"
            result.notes.append(f"Delay mode was {mode} on read-back.")

    if trigger := args.trigger.model_dump(exclude_none=True):
        trigger["type"] = "edge"
        result.trigger = _settings(
            trigger, driver.trigger_set(ctx, TriggerChange(**trigger))
        )

    if acquisition := args.acquisition.model_dump(exclude_none=True):
        result.acquisition = _settings(
            acquisition, driver.acquisition_set(ctx, AcquisitionChange(**acquisition))
        )

    if args.run is not None:
        if args.run:
            driver.run(ctx)
            after = driver.stop_after(ctx)
            result.stop_after = _setting("runstop", after)
            if after != "runstop":
                result.notes.append("The scope didn't confirm continuous mode.")
        else:
            driver.stop(ctx)
        result.run = _setting(args.run, driver.running(ctx))
    return result
