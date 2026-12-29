"""The settings and records a scope family's hooks hand the class (Design 6).

Every type is a frozen dataclass. In the settings types, every field defaults to
None, which means "not read": a reply in none of the family's known forms, or a
setting the family has no way to read. None is the only default: no type makes up
a value for a field nobody read. In a change (``ChannelChange`` and the others),
None means "leave it as it is".

A field holds a reading or None, and each type checks it: a number is finite (a
whole number is kept as a float, so a reading's type never depends on its value), a
count is a whole number, and a word is non-empty text. A record length is a count
of points, or ``"auto"`` for a family whose memory depth has an automatic setting
(the Rigol DS1000Z's ``AUTO``, its programming guide p. 2-5).
"""

import math
import zlib
from collections.abc import Iterator, Mapping
from dataclasses import InitVar, asdict, dataclass, fields
from fractions import Fraction
from typing import Annotated, Any, ClassVar, Literal, get_args

from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

Channel = Literal["CH1", "CH2", "CH3", "CH4"]
Line = Literal[
    "D0",
    "D1",
    "D2",
    "D3",
    "D4",
    "D5",
    "D6",
    "D7",
    "D8",
    "D9",
    "D10",
    "D11",
    "D12",
    "D13",
    "D14",
    "D15",
]
Source = Channel | Line | Literal["digital"]
AcquisitionMode = Literal["sample", "average"]


# What the class makes of a trigger state reply: on the Tek, ARMED (filling
# pre-trigger data), READY, TRIGGER, AUTO and SAVE (not acquiring) (Prog 2-347);
# "unknown" for a reply in none of the family's known forms. In InstaVu and FastFrame a
# TDS says that in place of its trigger's state (TDS PM p. 2-342), and a TDS2000 in scan mode.
TriggerState = Literal[
    "armed",
    "ready",
    "triggered",
    "auto",
    "saved",
    "instavu",
    "fastframe",
    "scan",
    "unknown",
]
TRIGGER_STATES: tuple[str, ...] = get_args(TriggerState)

AUTO = "auto"
# The PNG file signature: a screen image is a PNG.
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def whole_png(data: bytes) -> bool:
    """Every part there, unspoiled, from the first to the last."""
    at, kinds = len(PNG_SIGNATURE), []
    while (
        kinds[-1:] != [b"IEND"]
        and data.startswith(PNG_SIGNATURE)
        and at + 12 <= len(data)
    ):
        size = int.from_bytes(data[at : at + 4])
        body, end = data[at + 4 : at + 8 + size], at + 12 + size
        if data[end - 4 : end] != zlib.crc32(body).to_bytes(4):
            return False
        kinds.append(body[:4])
        at = end
    return kinds[:1] == [b"IHDR"] and b"IDAT" in kinds and kinds[-1] == b"IEND"


def _real(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _word(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


# Each kind of field: what it holds, the test, and whether a whole number becomes a
# float.
_KINDS: dict[str, tuple[str, object, bool]] = {
    "flag": ("True or False", lambda v: isinstance(v, bool), False),
    "number": ("a finite number", _real, True),
    "positive": ("a finite number above 0", lambda v: _real(v) and v > 0, True),
    "duration": (
        "a finite number of seconds, not negative",
        lambda v: _real(v) and v >= 0,
        True,
    ),
    "count": ("a whole number, not negative", lambda v: _whole(v) and v >= 0, False),
    "points": ("a whole number above 0", lambda v: _whole(v) and v > 0, False),
    "points_or_auto": (
        f"a whole number above 0, or {AUTO!r}",
        lambda v: v == AUTO or (_whole(v) and v > 0),
        False,
    ),
    "word": ("non-empty text", _word, False),
    "label": ("text", lambda v: isinstance(v, str), False),
    "word_or_frequency": (
        "non-empty text, or a frequency above 0",
        lambda v: _word(v) or (_real(v) and v > 0),
        True,
    ),
}


def _check(obj: object, kinds: Mapping[str, str]) -> None:
    """Check each field of ``obj`` against its kind; None passes. A whole number in
    a number field is kept as a float."""
    for field in fields(obj):  # type: ignore[arg-type]
        value = getattr(obj, field.name)
        if value is None:
            continue
        wanted, valid, as_float = _KINDS[kinds[field.name]]
        if not valid(value):  # type: ignore[operator]
            raise ValueError(
                f"{type(obj).__name__}.{field.name} must be {wanted} or None (not"
                f" read), not {value!r}"
            )
        if as_float and _real(value):
            object.__setattr__(obj, field.name, float(value))


_CHANNEL = {
    "enabled": "flag",
    "volts_per_div": "positive",
    "offset_v": "number",
    "scale_per_div": "positive",
    "offset": "number",
    "amps_per_volt": "positive",
    "position_div": "number",
    "coupling": "word",
    "probe_ratio": "positive",
    "probe_type": "word",
    "bandwidth_limit": "word_or_frequency",
    "impedance": "word",
    "inverted": "flag",
    "unit": "word",
}


type Bounds = tuple[Fraction, Fraction]
type OffsetRanges = tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class OffsetBasis:
    """Possible gain and tip scale behind two rounded readings."""

    gain: Bounds
    scale: Bounds

    def _bands(
        self, ranges: OffsetRanges, *, reading: Fraction | None = None
    ) -> Iterator[tuple[Fraction, Fraction]]:
        """Yield each possible input limit and the largest compatible gain.

        A band covers (previous, top]. The same gain converts both scale
        and offset. For a read-back, intersect with the gains that could
        also explain the smallest reported offset magnitude.
        """
        low, high = self.gain
        small, large = self.scale
        previous = Fraction(0)
        for top, volts in ranges:
            limit = Fraction(str(volts))
            upper = high if math.isinf(top) else min(high, Fraction(str(top)) / small)
            if reading:
                upper = min(upper, limit / reading)
            if low <= upper and previous < large * upper:
                yield limit, upper
            if math.isinf(top):
                break
            previous = Fraction(str(top))

    def possible(self, ranges: OffsetRanges, magnitude: Fraction) -> bool:
        return any(self._bands(ranges, reading=magnitude))

    def unproven_limit(
        self, ranges: OffsetRanges, magnitude: Fraction
    ) -> Fraction | None:
        """A write must fit even at the highest gain in every possible band."""
        return max(
            (limit for limit, gain in self._bands(ranges) if magnitude * gain > limit),
            default=None,
        )


@dataclass(frozen=True)
class ChannelSettings:
    """A channel as read: on or off, volts per division and offset in volts (at the
    probe tip), vertical position in divisions above the screen's centre, coupling, the probe's attenuation ratio (10 for a 10× probe,
    whatever the family's own convention), the probe's type as the scope names it,
    and the bandwidth limit (one of the family's ``bw_limits`` words, or the
    frequency read when it is none of them)."""

    enabled: bool | None = None
    volts_per_div: float | None = None
    offset_v: float | None = None
    position_div: float | None = None
    coupling: str | None = None
    probe_ratio: float | None = None
    probe_type: str | None = None
    bandwidth_limit: str | float | None = None

    # A gain-reading family can supply its reading directly. Keep the exact
    # inverse for range checks. InitVar omits the gain from results and
    # SkipJsonSchema omits it from the schema published by tool discovery.
    probe_gain: InitVar[SkipJsonSchema[float | None]] = None
    gain_bounds: InitVar[SkipJsonSchema[Bounds | None]] = None
    basis: InitVar[SkipJsonSchema[OffsetBasis | None]] = None
    # Preserve the precision of individual queries for restore comparisons.
    scale_bounds: InitVar[SkipJsonSchema[Bounds | None]] = None
    offset_bounds: InitVar[SkipJsonSchema[Bounds | None]] = None

    def __post_init__(
        self,
        probe_gain: float | None,
        gain_bounds: Bounds | None,
        basis: OffsetBasis | None,
        scale_bounds: Bounds | None,
        offset_bounds: Bounds | None,
    ) -> None:
        _check(self, _CHANNEL)
        ratio = None if self.probe_ratio is None else Fraction(str(self.probe_ratio))
        if probe_gain is not None:
            if self.probe_ratio is not None or not _real(probe_gain) or probe_gain <= 0:
                raise ValueError("supply a positive probe_gain alone or a probe_ratio")
            ratio = 1 / Fraction(str(probe_gain))
            try:
                object.__setattr__(self, "probe_ratio", float(ratio))
            except OverflowError:
                ratio = None
        object.__setattr__(self, "_exact_ratio", ratio)
        object.__setattr__(self, "_gain_bounds", gain_bounds)
        object.__setattr__(self, "_basis", basis)
        object.__setattr__(self, "_scale_bounds", scale_bounds)
        object.__setattr__(self, "_offset_bounds", offset_bounds)

    @property
    def reported_scale(self) -> Bounds | None:
        return self._scale_bounds

    @property
    def reported_offset(self) -> Bounds | None:
        return self._offset_bounds

    @property
    def reported_gain(self) -> Bounds | None:
        """The gain reply alone, independent of the old scale."""
        return self._gain_bounds

    @property
    def offset_basis(self) -> OffsetBasis | None:
        return self._basis

    @property
    def exact_probe_ratio(self) -> Fraction | None:
        return self._exact_ratio

    @property
    def numbers(self) -> tuple[float | None, float | None, str | None]:
        """The scale, the offset and the unit that both are in."""
        return self.volts_per_div, self.offset_v, "V"


# A channel's settings in its own unit, each with its name for volts.
OWN_NAMES = {
    "scale_per_div": "volts_per_div",
    "offset": "offset_v",
    "amps_per_volt": "probe_ratio",
}
IN_UNIT = {*OWN_NAMES, *OWN_NAMES.values()}
# Left out of a result while it's None.
_IfGiven = Annotated[float | None, Field(exclude_if=lambda value: value is None)]


@dataclass(frozen=True)
class TerminatedChannel(ChannelSettings):
    """A channel of a scope whose input can be 50 ohms, and which has no name for a
    probe."""

    left_out: ClassVar = ("probe_type",)
    impedance: Literal["1Mohm", "50ohm"] | None = None
    probe_type: Annotated[str | None, Field(exclude=True)] = None


@dataclass(frozen=True)
class UnitChannel(ChannelSettings):
    """A channel of a scope that says its ``unit``, such as "V" or "A", and whether it's
    ``inverted``. In another unit than volts, or one that wasn't read, the scale and the
    offset are ``scale_per_div`` and ``offset``, and what's named for volts is None. In amps
    the probe's ratio is ``amps_per_volt``: 10 for one that gives 100 mV for each amp."""

    inverted: bool | None = None
    unit: str | None = None
    scale_per_div: _IfGiven = None
    offset: _IfGiven = None
    amps_per_volt: _IfGiven = None

    def __post_init__(self, *readings: Any) -> None:
        super().__post_init__(*readings)
        if self.unit != "V":
            for own, volts in OWN_NAMES.items():
                if (value := getattr(self, volts)) is not None:
                    if own != "amps_per_volt" or self.unit == "A":
                        object.__setattr__(self, own, value)
                    object.__setattr__(self, volts, None)

    @property
    def numbers(self) -> tuple[float | None, float | None, str | None]:
        own = self.scale_per_div, self.offset, self.unit
        return super().numbers if self.unit == "V" else own


@dataclass(frozen=True)
class PlainChannel(ChannelSettings):
    """A channel with no offset, whose probe is what somebody set. ``unit`` is "V" or "A",
    as set too."""

    left_out: ClassVar = ("offset_v", "probe_type")
    inverted: bool | None = None
    unit: str | None = None
    offset_v: Annotated[float | None, Field(exclude=True)] = None
    probe_type: Annotated[str | None, Field(exclude=True)] = None


@dataclass(frozen=True)
class ChannelChange:
    """A change to a channel: the fields of ``ChannelSettings``, each None to leave
    it as it is."""

    enabled: bool | None = None
    volts_per_div: float | None = None
    offset_v: float | None = None
    position_div: float | None = None
    coupling: str | None = None
    probe_ratio: float | None = None
    probe_type: str | None = None
    bandwidth_limit: str | float | None = None
    impedance: str | None = None
    inverted: bool | None = None
    unit: str | None = None

    def __post_init__(self) -> None:
        _check(self, _CHANNEL)


@dataclass(frozen=True)
class LineSettings:
    """An empty label is a reading. Only None means the label wasn't read."""

    enabled: bool | None = None
    label: str | None = None
    threshold_v: float | None = None

    def __post_init__(self) -> None:
        _check(self, {"enabled": "flag", "label": "label", "threshold_v": "number"})


@dataclass(frozen=True)
class DigitalSettings:
    """All digital inputs and the main digital timebase, even with no line on."""

    lines: dict[str, LineSettings]
    record_length: int | None
    sample_rate_hz: float | None


_TIMEBASE = {
    "seconds_per_div": "positive",
    "delay_s": "number",
    "delay_on": "flag",
    "record_length_nominal": "points_or_auto",
    "record_length_actual": "points",
    "trigger_percent": "number",
}


@dataclass(frozen=True)
class Timebase:
    """The timebase as read: seconds per division, the delay in seconds and whether
    it is on, and the record length both as set (nominal) and as acquired (actual,
    which can differ: the Tek's 100k setting acquires 125,000 points at some
    timebases, Prog B-1)."""

    seconds_per_div: float | None = None
    delay_s: float | None = None
    delay_on: bool | None = None
    record_length_nominal: int | Literal["auto"] | None = None
    record_length_actual: int | None = None

    scale_bounds: InitVar[SkipJsonSchema[Bounds | None]] = None

    def __post_init__(self, scale_bounds: Bounds | None) -> None:
        _check(self, _TIMEBASE)
        object.__setattr__(self, "_scale_bounds", scale_bounds)

    @property
    def reported_scale(self) -> Bounds | None:
        return self._scale_bounds


@dataclass(frozen=True)
class PlacedTimebase(Timebase):
    """The timebase of a scope without a delay, which gives the trigger's place in the
    record instead: 0 percent is its first point."""

    left_out: ClassVar = ("delay_s", "delay_on")
    trigger_percent: float | None = None
    delay_s: Annotated[float | None, Field(exclude=True)] = None
    delay_on: Annotated[bool | None, Field(exclude=True)] = None


def shown(settings: Any) -> dict[str, Any]:
    """Settings by name, without those that this kind of scope hasn't got. One that
    couldn't be read is there as None."""
    left_out = getattr(settings, "left_out", ())
    return {k: v for k, v in asdict(settings).items() if k not in left_out}


@dataclass(frozen=True)
class RecordPlace:
    """How long a whole record takes, in seconds, and which share of it, from 0 to 1,
    comes before the trigger, for a scope that gives both."""

    seconds: float
    before: float

    def __post_init__(self) -> None:
        if not (0 < self.seconds < math.inf and 0 <= self.before <= 1):
            raise ValueError(f"a record can't lie like this: {self}")

    @property
    def before_s(self) -> float:
        return self.seconds * self.before

    @property
    def after_s(self) -> float:
        return self.seconds - self.before_s


@dataclass(frozen=True)
class TimebaseChange:
    """A change to the timebase, each field None to leave it as it is. The actual
    record length isn't a setting: the scope decides it."""

    seconds_per_div: float | None = None
    delay_s: float | None = None
    delay_on: bool | None = None
    record_length_nominal: int | Literal["auto"] | None = None
    trigger_percent: float | None = None

    def __post_init__(self) -> None:
        _check(self, _TIMEBASE)


_TRIGGER = {
    "type": "word",
    "mode": "word",
    "source": "word",
    "slope": "word",
    "level_v": "number",
    "level": "number",
    "level_unit": "word",
    "holdoff_s": "duration",
    "holdoff_by": "word",
    "expected_source": "word",
    "pattern": "word",
    "when": "word",
    "clock": "word",
}


@dataclass(frozen=True)
class TriggerSettings:
    """The trigger as read: its type (such as edge), its mode (auto or normal; the
    family's word, where a single is a mode too), source, slope, level in volts and
    holdoff in seconds. Named for the operation, never a family's word: Tek's mode
    is ``TRIGger:A:MODe``, Rigol's is ``:TRIGger:SWEep``."""

    type: str | None = None
    mode: str | None = None
    source: str | None = None
    slope: str | None = None
    level_v: float | None = None
    holdoff_s: float | None = None

    level_bounds: InitVar[SkipJsonSchema[Bounds | None]] = None

    def __post_init__(self, level_bounds: Bounds | None) -> None:
        _check(self, _TRIGGER)
        object.__setattr__(self, "_level_bounds", level_bounds)

    @property
    def reported_level(self) -> Bounds | None:
        return self._level_bounds

    @property
    def reading(self) -> tuple[float | None, str]:
        """The level, and its unit in words."""
        return self.level_v, "V"


@dataclass(frozen=True)
class UnitTrigger(TriggerSettings):
    """The edge trigger on a channel in another unit than volts, or one that wasn't read.
    ``level`` is in ``level_unit``, and ``level_v`` is None."""

    level: float | None = None
    level_unit: str | None = None

    @property
    def reading(self) -> tuple[float | None, str]:
        return self.level, self.level_unit or "in a unit that wasn't read"


@dataclass(frozen=True)
class HeldTrigger(TriggerSettings):
    """The trigger of a scope that can choose its holdoff by itself: ``holdoff_by`` is
    "time" or "default", and ``holdoff_s`` counts only by time."""

    holdoff_by: str | None = None


@dataclass(frozen=True)
class LogicSettings(TriggerSettings):
    """Active digital conditions, in line order. A state has no time qualifier."""

    pattern: str | None = None
    when: str | None = None
    clock: str | None = None

    @classmethod
    def from_inputs(
        cls,
        inputs: Mapping[Line, str],
        condition: str,
        seconds: float | None,
        clock: tuple[Line, str] | None,
        mode: str | None,
        holdoff_s: float | None,
    ) -> LogicSettings:
        pattern = " ".join(
            f"{line}={inputs[line]}" for line in get_args(Line) if line in inputs
        )
        if seconds is not None:
            condition += " " + str(seconds).removesuffix(".0")
        return cls(
            type="state" if clock else "pattern",
            pattern=pattern,
            when=None if clock else condition,
            clock=" ".join(clock) if clock else None,
            mode=mode,
            holdoff_s=holdoff_s,
        )


@dataclass(frozen=True)
class LogicChange:
    """A complete AND trigger. Omitted inputs are don't-care inputs."""

    pattern: dict[Line, Literal["high", "low"]]
    condition: Literal["true", "longer_than", "shorter_than"]
    seconds: float | None
    clock: tuple[Line, Literal["rising", "falling"]] | None
    mode: str | None
    holdoff_s: float | None

    def settings(self) -> LogicSettings:
        return LogicSettings.from_inputs(
            self.pattern,
            self.condition,
            self.seconds,
            self.clock,
            self.mode,
            self.holdoff_s,
        )


@dataclass(frozen=True)
class TriggerChange:
    """A change to the trigger: the fields of ``TriggerSettings``, each None to
    leave it as it is."""

    type: str | None = None
    mode: str | None = None
    source: str | None = None
    slope: str | None = None
    level_v: float | None = None
    holdoff_s: float | None = None
    # Recheck a level-only request against the source used in preflight.
    expected_source: str | None = None

    def __post_init__(self) -> None:
        _check(self, _TRIGGER)


_ACQUISITION = {
    "mode": "word",
    "averages": "points",
    "numacq": "count",
    "running": "flag",
}


@dataclass(frozen=True)
class AcquisitionSettings:
    """The acquisition as read: its mode (such as sample or average), the average
    count, the acquisition counter (``NUMACq`` on the Tek; None on a family without
    one) and whether it is running."""

    mode: str | None = None
    averages: int | None = None
    numacq: int | None = None
    running: bool | None = None

    def __post_init__(self) -> None:
        _check(self, _ACQUISITION)


@dataclass(frozen=True)
class AcquisitionChange:
    """A change to the acquisition's mode or average count, each None to leave it
    as it is. Running and stopping have their own hooks."""

    mode: str | None = None
    averages: int | None = None

    def __post_init__(self) -> None:
        _check(self, _ACQUISITION)


@dataclass(frozen=True)
class RawWaveform:
    """One channel's record as transferred: the family's preamble, field by field
    as text, the sample codes as bytes, ``width`` bytes each (1 or 2), and the
    filter frequency the scope applied, in Hz (None: not read). ``to_waveform``
    turns it into a ``Waveform``."""

    channel: str
    preamble: dict[str, str]
    codes: bytes
    width: int
    filter_hz: float | None
    # A live mode reading, independent of the transfer format.
    mode: AcquisitionMode | None = None

    def __post_init__(self) -> None:
        if self.mode is not None and self.mode not in get_args(AcquisitionMode):
            raise ValueError(f"unknown acquisition mode {self.mode!r}")
        if not _word(self.channel):
            raise ValueError(
                f"RawWaveform.channel must be its name, not {self.channel!r}"
            )
        if not isinstance(self.preamble, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in self.preamble.items()
        ):
            raise TypeError(
                f"RawWaveform.preamble maps each field's name to its text, not"
                f" {self.preamble!r}"
            )
        object.__setattr__(self, "preamble", dict(self.preamble))
        if not isinstance(self.codes, bytes):
            raise TypeError(
                f"RawWaveform.codes are bytes, not {type(self.codes).__name__}"
            )
        if type(self.width) is not int or self.width not in (1, 2):
            raise ValueError(f"RawWaveform.width is 1 or 2 bytes, not {self.width!r}")
        if len(self.codes) % self.width:
            raise ValueError(
                f"RawWaveform.codes hold {len(self.codes)} bytes, not whole"
                f" {self.width}-byte points"
            )
        if self.filter_hz is not None and not (
            _real(self.filter_hz) and self.filter_hz > 0
        ):
            raise ValueError(
                f"RawWaveform.filter_hz must be a frequency above 0 or None (not"
                f" read), not {self.filter_hz!r}"
            )


@dataclass(frozen=True)
class SampleMeaning:
    """What a transferred channel's samples are, beside their scaling. Nothing here has
    a default, since a wrong guess gives wrong data without an error.

    - ``clipped``: two codes (low, high), as ``RawWaveform`` holds them. A sample at or
      below the low one, or at or above the high one, is clipped.
    - ``unit``: what the scaled values are in, such as ``"V"``.
    - ``inverted``: whether the scope inverted the channel. None: not read."""

    clipped: tuple[int, int]
    unit: str
    inverted: bool | None

    def __post_init__(self) -> None:
        low, high = self.clipped
        if not (_whole(low) and _whole(high) and low < high):
            raise ValueError(
                f"SampleMeaning.clipped is (low, high), not {self.clipped}"
            )
        if not _word(self.unit):
            raise ValueError(f"SampleMeaning.unit is a unit, not {self.unit!r}")
        if self.inverted is not None and type(self.inverted) is not bool:
            raise ValueError(
                "SampleMeaning.inverted is True, False or None (not read), not"
                f" {self.inverted!r}"
            )


@dataclass(frozen=True)
class RawDigital:
    """The digital record as transferred: the lines asked for, each read as on
    just before the transfer, the family's preamble, field by field as text, the
    samples of every line as the scope packed them, and the record length read
    before the transfer. ``to_digital`` turns it into ``DigitalSamples``."""

    lines: tuple[Line, ...]
    preamble: dict[str, str]
    data: bytes
    record_length: int


@dataclass(frozen=True)
class DigitalSamples:
    """A digital record as it is stored. ``data`` holds a little-endian 16-bit
    word for each point, with bit n for line Dn, whichever lines were asked for.
    Point i is at ``t0_s`` + i × ``dt_s`` seconds from the trigger. ``raw`` is the
    transfer's preamble."""

    data: bytes
    t0_s: float
    dt_s: float
    points: int
    record_length: int
    raw: dict[str, str]


@dataclass(frozen=True)
class LearnCheck:
    """What a family found checking a stored setup before it is sent back: ``ok``
    with the ``body`` to send, or not, with the ``problem``; and the model the
    setup names, where it names one (``model_hint``)."""

    ok: bool
    problem: str | None
    body: str | None
    model_hint: str | None
    # Numeric restore targets by the family's resolved learn-string paths.
    targets: tuple[tuple[str, float], ...] = ()
    clock_source: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise TypeError(f"LearnCheck.ok is True or False, not {self.ok!r}")
        if self.ok and (self.problem is not None or not _word(self.body)):
            raise ValueError(
                "a LearnCheck that passed has a non-empty body to send and no problem"
            )
        if not self.ok and (not _word(self.problem) or self.body is not None):
            raise ValueError(
                "a LearnCheck that failed says why, and has nothing to send"
            )
        if self.model_hint is not None and not _word(self.model_hint):
            raise ValueError(
                f"LearnCheck.model_hint is a model's name or None, not"
                f" {self.model_hint!r}"
            )


@dataclass(frozen=True)
class ScreenImage:
    """The scope's screen as a PNG, each setting changed to take it, as ``(before,
    after)``, and whether every one was put back."""

    png: bytes
    changed: dict[str, tuple[str, str]]
    put_back_ok: bool

    def __post_init__(self) -> None:
        if not isinstance(self.png, bytes) or not self.png.startswith(PNG_SIGNATURE):
            raise ValueError("ScreenImage.png must be a PNG's bytes")
        if not isinstance(self.changed, dict) or not all(
            isinstance(name, str)
            and isinstance(pair, tuple)
            and len(pair) == 2
            and all(isinstance(part, str) for part in pair)
            for name, pair in self.changed.items()
        ):
            raise TypeError(
                "ScreenImage.changed maps each setting to its (before, after) text,"
                f" not {self.changed!r}"
            )
        object.__setattr__(self, "changed", dict(self.changed))
        if not isinstance(self.put_back_ok, bool):
            raise TypeError(
                f"ScreenImage.put_back_ok is True or False, not {self.put_back_ok!r}"
            )
