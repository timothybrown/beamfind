"""The meter class's records: a reading, a display's state and the configuration the
class remembers.

Every field that wasn't read is None, which means unknown, never a default: a
display whose state wasn't read isn't "off", and a range that wasn't read isn't the
lowest. A reading's value is a number only when it is one: an overload or an
underload is its validity, never a value.
"""

from dataclasses import dataclass
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from beamfind.instruments.base import SUMMARY_MAX, ModelRow, ToolInput, ToolResult
from beamfind.workers import Health

# One of a meter's displays. A family with channels later adds its own names.
Display = Literal["primary", "secondary"]
# What a reading's value is: a measured number; beyond the range either way (the
# meter's overload or underload text, never a number); or no reading at all (a
# display with nothing on it).
Validity = Literal["ok", "overload", "underload", "no_data"]
# The trigger types a family's tools may set: 1 is the meter's own continuous
# triggering, 2 and 3 a trigger from the host, without and with a settling delay.
TriggerType = Literal[1, 2, 3]
ReadMode = Literal["fresh", "latest", "settled", "burst"]
WireMode = Literal[2, 4]


@dataclass(frozen=True)
class MeterModelRow(ModelRow):
    """A meter model and the profile that verifies its queries in the catalog."""

    profile: str


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Reading(_Record):
    """One value from one display, with what the meter was doing when it gave it.

    ``function`` is the display's function as its command mnemonic (``VDC``),
    ``unit`` the unit the reply carried (format 2) or the function implies, and
    ``range_code`` the display's range as the family's table numbers it; each None
    when unknown. ``range`` is that range as a number, from a family that gives it: in
    the function's unit, or in volts for frequency and period. ``value`` is set exactly
    when ``validity`` is ``"ok"``. ``read_at`` records the wall time when Beamfind
    received the reply. For ``no_data``, it marks when the read attempt ended or Beamfind
    skipped the sample.
    ``measured_at`` is the wall time the meter took the measurement, where the
    family can tell, else None. ``not_the_input`` says why the number isn't the input's
    own, such as REL being on."""

    display: Display
    function: str | None
    unit: str | None
    range_code: int | None
    range: float | None = Field(default=None, exclude_if=lambda given: given is None)
    value: float | None = Field(allow_inf_nan=False)
    validity: Validity
    read_at: float
    measured_at: float | None = None
    acquisition: Literal["fresh", "latest"]
    may_be_arbitrarily_old: bool
    sample_index: int  # from 1, shared by the two displays in the same reply
    wire_mode_as_sent: WireMode | None = None
    modifiers: int | None = None
    not_the_input: str | None = Field(default=None, exclude_if=lambda why: why is None)
    resolution: float | None = None

    @model_validator(mode="after")
    def _value_only_when_ok(self) -> Self:
        if (self.value is not None) != (self.validity == "ok"):
            raise ValueError(
                f"a reading has a value exactly when its validity is ok, not a value"
                f" of {self.value!r} with validity {self.validity!r}"
            )
        return self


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
    """The configuration the class remembers: what Beamfind last set or read, which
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


# The current jack: what the bench file declares, the last probe and the record.

# A refusal of the 10 A range contradicts only a declared 10 A jack.
ProbeOutcome = Literal["10A", "10A range refused", "mismatch", "inconclusive"]


class ProbeRecord(_Record):
    """A probe of the current jack as it was when it ran: never what the jack is
    now, since a lead can move with no trace. ``probed_at`` is the wall time it ran,
    ``function`` the primary's current function then, and ``detail`` what it saw or
    what blocked it."""

    outcome: ProbeOutcome
    function: str | None
    probed_at: float
    detail: str


class JackMismatch(_Record):
    """The wiring-mismatch record as last loaded: ``none``; ``recorded`` (with the
    bench file's ``current_jack`` and ``wiring_date`` it was recorded against, when,
    and whether it is saved on disk); ``unreadable`` (the file couldn't be read, so a
    mismatch counts as recorded, and the record was replaced); or ``not loaded``."""

    state: Literal["none", "recorded", "unreadable", "not loaded"]
    current_jack: str | None = None
    wiring_date: str | None = None
    recorded_at: float | None = None
    saved: bool | None = None
    note: str | None = None


class JackStatus(_Record):
    """The current jack: as the bench file declares it, the last probe (None if
    none since Beamfind started or since a direct set), and the mismatch record."""

    declared: str | None
    last_probe: ProbeRecord | None
    mismatch: JackMismatch


class StatusArgs(ToolInput):
    pass


def _last_reading(reading: Reading) -> str:
    value = reading.validity
    if reading.value is not None:
        value = f"{reading.value} {reading.unit or '(scale unknown)'}"
    text = f" Last {reading.display} reading: {value}."
    if reading.not_the_input:
        text += f" {reading.not_the_input}"
    if reading.may_be_arbitrarily_old:
        text += " This value may be arbitrarily old."
    return text


class MeterResult(ToolResult):
    """Keep warnings in the text alongside the full structured result."""

    def _summary(self, message: str) -> str:
        text = " ".join([message, *self.notes])
        return text if len(text) <= SUMMARY_MAX else text[: SUMMARY_MAX - 1] + "…"

    def settings_summary(
        self, sent: list[str], stopped: str | None, probes: list[ProbeRecord]
    ) -> str:
        message = (
            "Beamfind stopped changing the meter. Requested settings accepted: "
            if stopped
            else "Meter settings checked. Requested settings sent: "
        )
        message += (", ".join(sent) or "none") + "."
        for probe in probes:
            message += f" Jack probe: {probe.outcome} ({probe.detail})."
        if stopped and not any(stopped in note for note in self.notes):
            message += f" {stopped}"
        return self._summary(message)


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
            f" Declared jack: {self.jack.declared or 'unknown'}."
            f" Wiring mismatch: {self.jack.mismatch.state}."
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


class ReadArgs(ToolInput):
    mode: ReadMode = "fresh"
    count: int = Field(default=10, strict=True, ge=1, description="Samples in a burst")
    timeout_s: float = Field(
        default=60,
        strict=True,
        gt=0,
        le=60,
        description="Time to keep sampling in settled or burst mode, in seconds",
    )


class Statistics(_Record):
    """Only numeric readings count. An empty display has no statistics."""

    count: int
    minimum: float | None
    maximum: float | None
    mean: float | None


class ReadResult(MeterResult):
    mode: ReadMode
    partial: bool
    reason: str | None
    samples: int
    elapsed_s: float
    samples_per_s: float | None
    settled: bool | None
    tolerance: float | None
    statistics: dict[Display, Statistics]
    readings: list[Reading]

    def summary(self) -> str:
        noun = "sample" if self.samples == 1 else "samples"
        message = f"Meter {self.mode} read returned {self.samples} {noun}."
        if self.reason:
            message += f" {self.reason}"
        for r in self.readings[-2:]:
            if r.sample_index == self.samples:
                message += _last_reading(r)
        return self._summary(message)
