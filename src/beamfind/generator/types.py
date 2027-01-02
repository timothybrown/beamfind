"""Generator arguments and readbacks. An unread setting is always null."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    model_serializer,
    model_validator,
)

from beamfind.arming import LevelRange
from beamfind.generator.levels import (
    GeneratorModelRow,
    Levels,
    Load,
    Settings,
    at_load,
    contains,
)
from beamfind.instruments.base import (
    OutputState,
    Shown,
    ToolInput,
    ToolResult,
    TurnOffArgs,
)
from beamfind.service_timer import MAX_TIMER_S, MIN_TIMER_S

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


class SignalChange(ToolInput):
    """Signal settings. Frequencies in Hz, times in seconds and phases in radians."""

    @model_serializer(mode="wrap")
    def _asked_for(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Only what was asked for: a preview hands this on, and the user has to find
        the change in the approval prompt."""
        return {name: v for name, v in handler(self).items() if v is not None}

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
    burst_idle: Literal["low", "center", "high"] | None = Field(
        None, description="Where a burst waits for its next one, not on every generator"
    )
    trigger_source: Literal["timer", "external", "manual"] | None = None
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


class ConfigureArgs(SignalChange):
    """One channel. Frequencies in Hz, times in seconds and phases in radians."""

    channel: str | None = None


class ArbLoadArgs(ToolInput):
    points: list[StrictInt] = Field(
        default_factory=list, description="One cycle in integer sample codes"
    )
    file: str | None = Field(
        None, description="Absolute path on the machine where Beamfind runs"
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


class OutputOffArgs(TurnOffArgs):
    channels: list[str] | None = Field(
        None,
        description="Omit channel names to request a stop on all switchable outputs",
    )


@dataclass(frozen=True)
class InstrumentError:
    kind: Literal["refusal", "fault", "power on"]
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

    # Set on a projection of writes not yet made; a reading leaves it unset.
    _predicted: bool = PrivateAttr(default=False)

    def _judged(self, row: GeneratorModelRow) -> tuple[Levels | None, Decimal]:
        """The judged peaks, and how far past a bound a reading's may lie."""
        if self.peaks is None:
            return None, Decimal(0)
        errors = row.readback_errors(self.settings)
        if errors is None:
            return None, Decimal(0)
        # The displayed peaks, however coarse the display; the report keeps the
        # readback's full bounds. The generator can hold digits its display
        # rounds away, so a reading's displayed peak up to half its own display
        # step past a bound counts as at the bound. A prediction of writes not
        # yet made gets no such allowance.
        amplitude, offset = errors
        error = offset if self.settings["shape"] == "dc" else max(amplitude, offset)
        load, declared = self.settings["load"], self.declared_load
        step = at_load(row, 2 * error, load, declared)
        half = Decimal(0) if self._predicted else Decimal(str(step / 2))
        return self.nominal_peaks, half

    def as_prediction(self) -> Self:
        """This status as a projection of writes not yet made."""
        state = self.model_copy()
        state._predicted = True
        return state

    def judged_peaks(self, row: GeneratorModelRow) -> Levels | None:
        """The peaks every check compares: the displayed ones, at whatever step
        the display shows. None if unknown."""
        return self._judged(row)[0]

    def within(self, row: GeneratorModelRow, bounds: Levels) -> bool:
        """Compare the displayed peaks with ``bounds``. A reading's count as at
        a bound up to half its own display step past it, and exactly half a step
        is inside; a prediction's get no such allowance."""
        judged, half = self._judged(row)
        return contains(row, bounds, judged, resolved=True, slack=half)


def shown_signal(name: str, channel: ChannelStatus) -> list[Shown]:
    settings, found = channel.settings, []
    if shape := settings.get("shape"):
        found.append(Shown("shape", text=str(shape), output=name))
    units = {"frequency": "Hz", "amplitude": "Vpp", "offset": "V"}
    if shape == "dc":  # the others are left over from the last wave
        units = {"offset": "V"}
    return found + [
        Shown(what, float(value), unit, output=name)
        for what, unit in units.items()
        if (value := settings.get(what)) is not None
        # An amplitude in Vrms or dBm is another number.
        and (what != "amplitude" or settings.get("unit") == unit)
    ]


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

    def to_show(self) -> list[Shown]:
        return [
            one for name, c in self.channels.items() for one in shown_signal(name, c)
        ]


class ConfigureResult(ToolResult):
    channel: str
    side_effects: list[str]
    unexpected: list[str]
    after: ChannelStatus
    before: ChannelStatus

    def to_show(self) -> list[Shown]:
        return shown_signal(self.channel, self.after)


# Seconds from 1 to 60,000, or "none" (prompted calls only: a grant refuses it).
TimerSeconds = (
    Annotated[
        float,
        Field(strict=True, ge=MIN_TIMER_S, le=MAX_TIMER_S, allow_inf_nan=False),
    ]
    | Literal["none"]
)
Envelope = dict[str, LevelRange]


class OutputOnArgs(ToolInput):
    channels: list[str] = Field(min_length=1, description="The channels to turn on")
    envelope: Envelope = Field(
        description="High and low per channel in volts at the declared load"
    )
    timer_s: TimerSeconds = Field(
        description='Seconds until Beamfind tries to turn the output off, or "none" for no automatic stop'
    )
    expect: dict[str, str] = Field(description="Copy exactly from the preview")
    notes: list[str] = Field(description="Copy exactly from the preview")


class PreviewOnArgs(ToolInput):
    channels: list[str] | None = Field(
        None, description="The channels to turn on; leave out for every channel"
    )
    envelope: Envelope | None = Field(
        None, description="Your own high and low per channel, at the declared load"
    )
    timer_s: TimerSeconds | None = Field(
        None,
        description="Only if the user asks for a time. Left out, it's the bench file's"
        " timer_default_s, or none",
    )
    grant: Envelope | None = Field(
        None, description="A grant's high and low per channel, for its notes"
    )


class PreviewOnResult(ToolResult):
    arguments: OutputOnArgs | None = Field(
        description="The exact output_on arguments, or null while blocked"
    )
    blocked: list[str]
    peaks: dict[str, Levels | None]
    grant_notes: list[str] | None = None


class OutputOnResult(ToolResult):
    op_id: str
    outputs: dict[str, OutputState]
    envelope: Envelope
    timer_s: float | Literal["none"]
    deadline: str | None


class SetLiveArgs(ToolInput):
    channel: str
    change: SignalChange
    before: str = Field(description="Copy exactly from the preview")
    envelope: LevelRange = Field(
        description="The new high and low in volts at the declared load"
    )
    timer_s: TimerSeconds | None = Field(
        None,
        description="Leave out to keep the timer that the channel has",
        exclude_if=lambda timer_s: timer_s is None,  # as in ``SignalChange``
    )
    notes: list[str] = Field(description="Copy exactly from the preview")


class PreviewSetLiveArgs(ToolInput):
    channel: str | None = None
    change: SignalChange
    envelope: LevelRange | None = None
    timer_s: TimerSeconds | None = Field(
        None,
        description="Only if the user asks for a time. Left out, the channel keeps the"
        " timer that it has",
    )
    grant: Envelope | None = Field(
        None, description="A grant's high and low per channel, for its notes"
    )


class PreviewSetLiveResult(ToolResult):
    arguments: SetLiveArgs | None = Field(
        description="The exact set_live arguments, or null while blocked"
    )
    blocked: list[str]
    peaks: Levels | None = Field(description="The new peaks, as the change sets them")
    grant_notes: list[str] | None = None


class SetLiveResult(ToolResult):
    op_id: str
    channel: str
    sent: list[str]
    envelope: LevelRange
    timer_s: float | Literal["none"]
    deadline: str | None
    before: ChannelStatus
    after: ChannelStatus

    def to_show(self) -> list[Shown]:
        return shown_signal(self.channel, self.after)


class TriggerArgs(ToolInput):
    channel: str | None = None


class TriggerResult(ToolResult):
    channel: str
    output: OutputState
