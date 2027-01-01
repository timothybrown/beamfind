"""The meter class's records: a reading, and the results that carry it.

Every field that wasn't read is None, which means unknown, never a default. A reading's
value is a number only when it is one: an overload or an underload is its validity, never
a value.
"""

from dataclasses import dataclass
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from beamfind.instruments.base import (
    SUMMARY_MAX,
    ModelRow,
    Shown,
    ToolInput,
    ToolResult,
)

# What every multimeter calls its functions and its units, whatever the meter's own names.
# ``ohms`` is for when the number of wires isn't known.
FunctionWord = Literal[
    *("dc_volts", "ac_volts", "ac_dc_volts", "dc_current", "ac_current"),
    *("ac_dc_current", "ohms", "ohms_2w", "ohms_4w", "frequency", "period"),
    *("continuity", "diode", "temperature", "capacitance", "dc_ratio"),
]
UnitWord = Literal[
    *("V", "A", "ohm", "Hz", "s", "F", "dB", "dBm", "W", "V/V", "°C", "°F", "K"),
]

# One of a meter's displays. A family with channels later adds its own names.
Display = Literal["primary", "secondary"]
# What a reading's value is: a measured number; beyond the range either way (the
# meter's overload or underload text, never a number); or no reading at all (a
# display with nothing on it).
Validity = Literal["ok", "overload", "underload", "no_data"]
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

    ``function`` is the display's function, a multimeter's by ``FunctionWord``, and
    ``unit`` the unit of its value, by ``UnitWord``. ``range`` is its range as a number in the
    same unit, which frequency and period have none of, and ``range_code`` the same as the
    family's table numbers it, which only Beamfind uses. Each is None when unknown.
    ``value`` is set exactly
    when ``validity`` is ``"ok"``. ``read_at`` records the wall time when Beamfind
    received the reply. For ``no_data``, it marks when the read attempt ended or Beamfind
    skipped the sample.
    ``measured_at`` is the wall time the meter took the measurement, where the
    family can tell, else None. ``not_the_input`` says why the number isn't the input's
    own, such as REL being on."""

    display: Display
    function: str | None
    unit: str | None
    range_code: SkipJsonSchema[int | None] = Field(default=None, exclude=True)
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


class StatusArgs(ToolInput):
    pass


def shown(range: str | float | None) -> str:
    """A range in a text: 2e+06 or auto."""
    return f"{range:g}" if isinstance(range, float) else str(range)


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

    def settings_summary(self, sent: list[str], stopped: str | None) -> str:
        message = (
            "Beamfind stopped changing the meter. Requested settings accepted: "
            if stopped
            else "Meter settings checked. Requested settings sent: "
        )
        message += (", ".join(sent) or "none") + "."
        if stopped and not any(stopped in note for note in self.notes):
            message += f" {stopped}"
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

    def to_show(self) -> list[Shown]:
        """The last reading of each display."""
        last = {reading.display: reading for reading in self.readings}
        return [
            Shown(
                reading.function or "reading",
                None if reading.not_the_input else reading.value,
                reading.unit,
                text=(
                    "not the input's own value"
                    if reading.not_the_input
                    else None
                    if reading.validity == "ok"
                    else reading.validity
                ),
                read_at=reading.read_at,
                may_be_older=reading.may_be_arbitrarily_old,
                resolution=reading.resolution,
            )
            for reading in last.values()
        ]

    def summary(self) -> str:
        noun = "sample" if self.samples == 1 else "samples"
        message = f"Meter {self.mode} read returned {self.samples} {noun}."
        if self.reason:
            message += f" {self.reason}"
        for r in self.readings[-2:]:
            if r.sample_index == self.samples:
                message += _last_reading(r)
        return self._summary(message)


class SetAndReadResult(ReadResult):
    """Settings, and the new readings after them. ``sent`` has the settings that read back
    as asked, and ``stopped`` says why the call stopped, if it did. Then it has no
    reading."""

    sent: list[str]
    stopped: str | None = None

    def summary(self) -> str:
        if self.stopped or not (self.samples or self.reason):
            return self.settings_summary(self.sent, self.stopped)
        done = f"Set and read back: {', '.join(self.sent)}. " if self.sent else ""
        return f"{done}{super().summary()}"[:SUMMARY_MAX]


NEW_READINGS = "New readings to take once the settings are in effect. 0 only sets"


def none_read(stopped: str | None) -> dict[str, Any]:
    """A ``ReadResult``'s fields where no reading was taken."""
    return {
        "mode": "fresh",
        "partial": stopped is not None,
        "reason": stopped,
        "samples": 0,
        "elapsed_s": 0.0,
        "samples_per_s": None,
        "settled": None,
        "tolerance": None,
        "statistics": {},
        "readings": [],
    }


def new_readings(count: int, left_s: float) -> ReadArgs:
    """What ``take_readings`` takes for a measure call's ``count``, with ``left_s`` of the
    call left, some of which its last steps need."""
    timeout_s = min(60.0, max(1.0, left_s - 10))
    return ReadArgs(
        mode="burst" if count > 1 else "fresh", count=count, timeout_s=timeout_s
    )
