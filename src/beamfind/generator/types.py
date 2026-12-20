"""Generator arguments and readbacks. An unread setting is always null."""

from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from beamfind.generator.levels import (
    GeneratorModelRow,
    Levels,
    Load,
    Settings,
    at_load,
    contains,
)
from beamfind.instruments.base import OutputState, ToolInput, ToolResult

Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Source = Literal["internal", "external"]
LimitTables = dict[str, dict[str, StrictInt | Number | Literal["none", "high_z"]]]


class StatusArgs(ToolInput):
    after: LimitTables | None = Field(
        None, description="Proposed high, low and load for every channel"
    )


class LowerArgs(ToolInput):
    limits: LimitTables = Field(min_length=1)


class RaiseArgs(ToolInput):
    before: LimitTables = Field(min_length=1)
    after: LimitTables = Field(min_length=1)
    change: str = Field(description="Copy the proposed change line from status exactly")


class LimitsResult(ToolResult):
    op_id: str
    change: str
    before: LimitTables
    after: LimitTables


class ConfigureArgs(ToolInput):
    """One channel. Frequencies in Hz, times in seconds and phases in radians."""

    channel: str | None = None
    shape: str | None = Field(
        None, description="Waveform name, edit memory or user slot"
    )
    frequency: Number | None = None
    amplitude: Number | None = Field(None, description="Peak-to-peak volts")
    offset: Number | None = None
    high: Number | None = None
    low: Number | None = None
    phase: Number | None = None
    polarity: Literal["normal", "inverted"] | None = None
    ramp_symmetry: Number | None = None
    pulse_hold: Literal["width", "duty"] | None = None
    pulse_period: Number | None = None
    pulse_width: Number | None = None
    pulse_duty: Number | None = None
    pulse_delay: Number | None = None
    pulse_leading: Number | None = None
    pulse_trailing: Number | None = None
    am_source: Source | None = None
    am_depth: Number | None = None
    am_frequency: Number | None = None
    am_shape: str | None = None
    fm_source: Source | None = None
    fm_deviation: Number | None = None
    fm_frequency: Number | None = None
    fm_shape: str | None = None
    pm_source: Source | None = None
    pm_deviation: Number | None = None
    pm_frequency: Number | None = None
    pm_shape: str | None = None
    fsk_source: Source | None = None
    fsk_frequency: Number | None = None
    fsk_rate: Number | None = None
    pwm_source: Source | None = None
    pwm_deviation: Number | None = None
    pwm_frequency: Number | None = None
    pwm_shape: str | None = None
    sweep_start: Number | None = None
    sweep_stop: Number | None = None
    sweep_center: Number | None = None
    sweep_span: Number | None = None
    sweep_mode: Literal["auto", "manual"] | None = None
    sweep_spacing: Literal["linear", "logarithmic"] | None = None
    sweep_time: Number | None = None
    sweep_hold: Number | None = None
    sweep_return: Number | None = None
    burst_mode: Literal["triggered", "gated"] | None = None
    burst_cycles: StrictInt | Literal["infinite"] | None = None
    burst_delay: Number | None = None
    trigger_source: Literal["timer", "external"] | None = None
    trigger_timer: Number | None = None
    trigger_slope: Literal["positive", "negative"] | None = None
    trigger_output: Literal["trigger", "sync"] | None = None
    noise_level: Number | None = None
    noise_add: StrictBool | Literal["external"] | None = None
    am: StrictBool | None = None
    fm: StrictBool | None = None
    pm: StrictBool | None = None
    fsk: StrictBool | None = None
    pwm: StrictBool | None = None
    sweep: StrictBool | None = None
    burst: StrictBool | None = None

    @model_validator(mode="after")
    def _levels(self) -> Self:
        if self.high is not None or self.low is not None:
            if self.amplitude is not None or self.offset is not None:
                raise ValueError("give amplitude and offset or high and low")
            if self.high is not None and self.low is not None and self.high < self.low:
                raise ValueError("high must be at least low")
        return self


class ArbLoadArgs(ToolInput):
    points: list[StrictInt] = Field(
        default_factory=list, description="One cycle in integer sample codes"
    )


class ArbLoadResult(ToolResult):
    points: int


class ArbSaveArgs(ToolInput):
    slot: str | None = Field(
        None, description="Destination user slot, named as in the shape setting"
    )


class ArbSaveResult(ToolResult):
    slot: str
    op_id: str


class OutputOffArgs(ToolInput):
    """A turn-off is never refused for its shape: one name may come bare."""

    channels: list[str] | None = Field(
        None, description="Channel names; leave out to turn every output off"
    )

    @field_validator("channels", mode="before")
    @classmethod
    def _one_name(cls, value: object) -> object:
        return [value] if isinstance(value, str) else value


@dataclass(frozen=True)
class InstrumentError:
    kind: Literal["refusal", "fault"]
    text: str


class ChannelStatus(BaseModel):
    output: OutputState
    output_reason: str | None
    external_inputs: dict[str, bool | None]
    declared_load: Load
    nominal_peaks: Levels | None = Field(
        description="Calculated from the displayed settings"
    )
    peaks: Levels | None = Field(
        description="Settled bounds including readback rounding"
    )
    peaks_reason: str | None
    limits: str
    instrument_limits: dict[str, float | str | None]
    cover: Levels | None = None
    timer: dict | None = None
    settings: Settings

    def within(self, row: GeneratorModelRow, bounds: Levels) -> bool:
        """Compare the readings at the row's resolution, keeping coarser uncertainty."""
        if self.peaks is None:
            return False
        errors = row.readback_errors(self.settings)
        if errors is None:
            return False
        # A reading already resolved to a step or better needs no second
        # rounding allowance at that step. A coarser display can conceal
        # whole steps. Keep the full bounds in the report in either case.
        amplitude, offset = errors
        error = offset if self.settings["shape"] == "dc" else max(amplitude, offset)
        step = at_load(row, 2 * error, self.settings["load"], self.declared_load)
        signal = self.nominal_peaks if step <= row.resolution_v else self.peaks
        return contains(row, bounds, signal, resolved=True)


class GeneratorStatus(ToolResult):
    change: str | None = None
    model: str
    firmware: str
    serial: str
    row: GeneratorModelRow
    notices: list[str]
    fixed_outputs: dict[str, str]
    panel_locked: bool | None
    power_on: str | None
    errors: list[str]
    channels: dict[str, ChannelStatus]


class ConfigureResult(ToolResult):
    channel: str
    side_effects: list[str]
    unexpected: list[str]
    after: ChannelStatus
    before: ChannelStatus
