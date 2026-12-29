"""What the tools of the Fluke 45 family (``fluke45.py``) take and give, and the record of
its settings.

A field that wasn't read is None, which means unknown, never a default: a display whose
state wasn't read isn't "off", and a range that wasn't read isn't the lowest."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from beamfind.instruments.base import SUMMARY_MAX, ToolInput
from beamfind.meter.types import (
    Display,
    MeterModelRow,
    MeterResult,
    Reading,
    ReadResult,
    WireMode,
    _last_reading,
    _Record,
)
from beamfind.workers import Health

FunctionName = Literal[
    "VDC", "VAC", "VACDC", "FREQ", "OHMS", "CONT", "DIODE", "ADC", "AAC", "AACDC"
]
RateName = Literal["S", "M", "F"]
# Where the range that came with a reading in current shows the lead.
Lead = Literal["10A", "mA or no lead", "not checked"]


class DisplayState(_Record):
    """A display as last read: whether it is on (the secondary may be off), its
    function, its range and whether it autoranges. None is unknown."""

    on: bool | None
    function: str | None = None
    range_code: int | None = None
    autorange: bool | None = None

    @model_validator(mode="after")
    def _off_has_nothing(self) -> Self:
        if self.on is False and (
            self.function is not None
            or self.range_code is not None
            or self.autorange is not None
        ):
            raise ValueError("a display that is off has no function or range")
        return self


UNKNOWN_DISPLAY = DisplayState(on=None)


class MeterConfiguration(_Record):
    """The settings that the driver remembers: what Beamfind last set or read, which
    the start of each sequence compares with a fresh read. Unknown (None) before
    the first read and after a power cycle or a reconnect while no session held
    the meter in remote, until read again."""

    primary: DisplayState = UNKNOWN_DISPLAY
    secondary: DisplayState = UNKNOWN_DISPLAY
    rate: str | None = None
    trigger: int | None = None
    modifiers: int | None = None  # the meter's MOD? sum
    format: int | None = None
    # The modifiers' configured values that read back (not their readings): the
    # Touch Hold threshold, the dB reference and the REL base.
    hold_threshold: int | None = None
    db_ref: int | None = None
    rel_base: float | None = Field(default=None, allow_inf_nan=False)
    read_at: float | None = None  # wall time of the read it comes from


class JackStatus(_Record):
    """Where the bench file has the current lead, and where the last reading in current
    that could show it had it. A lead can move with no trace."""

    declared: str | None
    seen: Lead = Field(
        default="not checked",
        description="By the range of a reading in current, in autorange on a DMM4020 or"
        " 8808A. Beamfind can't tell the mA jack from no lead",
    )
    seen_at: float | None = None

    def summary(self) -> str:
        text = f"Current jack: {self.declared or 'unknown'} in the bench file, "
        if self.seen_at is None:
            return text + "not checked."
        return text + f"last seen: {self.seen}, at Unix time {self.seen_at}."


class MeterStatus(MeterResult):
    model: str | None
    firmware: str | None
    serial: str | None
    profile: str | None
    row: MeterModelRow | None
    notice: str | None
    health: Health
    health_reason: str | None
    remote: Literal["local", "held", "taken_back", "unknown"]
    remote_reason: str | None
    configuration: MeterConfiguration
    wire_mode_as_sent: WireMode | None
    jack: JackStatus
    esr: int | None
    local_key: str | None
    last_reading: Reading | None
    last_secondary: Reading | None

    def summary(self) -> str:
        config = self.configuration
        secondary = "off" if config.secondary.on is False else config.secondary.function
        message = (
            f"Meter {self.model or 'model unknown'} ({self.health.value}, {self.remote})."
            f" Profile: {self.profile or 'unknown'}."
            f" Primary: {config.primary.function or 'unknown'}."
            f" Secondary: {secondary or 'unknown'}."
            f" {self.jack.summary()}"
        )
        if self.remote_reason:
            message += f" {self.remote_reason}"
        if self.last_reading is None:
            message += " No reading saved."
        else:
            message += _last_reading(self.last_reading)
            if self.last_secondary:
                message += _last_reading(self.last_secondary)
            message += f" Sample recorded at Unix time {self.last_reading.read_at}."
        if self.notice and self.notice not in self.notes:
            message += f" {self.notice}"
        return self._summary(message)


class MeterReadResult(ReadResult):
    """``jack`` is for a reading in current: where its range shows the lead."""

    jack: Lead | None = Field(default=None, exclude_if=lambda seen: seen is None)

    def summary(self) -> str:
        jack = f"Current jack: {self.jack}. " if self.jack else ""
        return f"{jack}{super().summary()}"[:SUMMARY_MAX]


class ConfigureArgs(ToolInput):
    """meter_configure's settings, each optional. At most one function change: a
    ``function`` on ``display``, or ``clear_secondary``. The rest follow in this
    order: ``wires``, any ``DBCLR`` to clear or switch dB modes, ``range`` or
    ``autorange``, ``rate``, the remaining modifiers, then ``trigger``."""

    display: Display = "primary"
    function: FunctionName | None = None
    clear_secondary: bool = False
    wires: Literal[2, 4] | None = None
    range: Annotated[int, Field(ge=1, le=7)] | None = Field(
        default=None, description="Primary display range code"
    )
    autorange: bool | None = None
    rate: RateName | None = Field(
        default=None, description="Measurement speed (S slow, M medium, F fast)"
    )
    hold_threshold: Annotated[int, Field(ge=1, le=4)] | None = None
    hold: bool | None = None
    db_ref: Annotated[int, Field(ge=1, le=21)] | None = None
    db: Literal["db", "power", "off"] | None = None
    rel: bool | None = None
    rel_base: Annotated[float, Field(allow_inf_nan=False)] | None = None
    minmax: Literal["min", "max", "both", "off"] | None = None
    compare_high: Annotated[float, Field(allow_inf_nan=False)] | None = None
    compare_low: Annotated[float, Field(allow_inf_nan=False)] | None = None
    compare: bool | None = None
    trigger: Annotated[int, Field(ge=1, le=5)] | None = Field(
        default=None, description="1, 2 or 3. 4 and 5 are refused"
    )

    @model_validator(mode="after")
    def _one_way_each(self) -> Self:
        if self.trigger in (4, 5):
            raise ValueError(
                "trigger types 4 and 5 listen on the rear trigger input, which nothing"
                " here drives: use type 1, 2 or 3"
            )
        if self.function is not None and self.clear_secondary:
            raise ValueError(
                "one function change per call: give a function or clear_secondary,"
                " not both"
            )
        if self.range is not None and self.autorange is not None:
            raise ValueError("give range (which fixes it) or autorange, not both")
        if self.rel is not None and self.rel_base is not None:
            raise ValueError("give rel or rel_base (REL with that base), not both")
        if "display" in self.model_fields_set:
            if self.clear_secondary:
                if self.display != "secondary":
                    raise ValueError(
                        "clear_secondary clears the secondary display, not the"
                        " display given"
                    )
            elif self.function is None:
                raise ValueError(
                    "display names the display a function goes on, so it needs a"
                    " function: a range, autorange, rate, modifier or trigger acts on"
                    " the primary display or the whole meter"
                )
        given = self.model_dump(exclude={"display", "clear_secondary"})
        if self.clear_secondary or any(v is not None for v in given.values()):
            return self
        raise ValueError("say what to change: no setting was given")


class ConfigureResult(MeterResult):
    """The settings read back before and after the call. ``sent`` lists the requested
    settings the meter accepted, in order. ``stopped`` explains why the call stopped."""

    before: MeterConfiguration = MeterConfiguration()
    after: MeterConfiguration = MeterConfiguration()
    sent: list[str] = Field(default_factory=list)
    stopped: str | None = None

    def summary(self) -> str:
        return self.settings_summary(self.sent, self.stopped)
