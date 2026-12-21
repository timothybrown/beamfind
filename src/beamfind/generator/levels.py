"""Signed, settled signal levels at the load declared for each output."""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from math import isfinite
from typing import Literal

from beamfind.instruments.base import ModelRow
from beamfind.limits import (
    NONE,
    ChannelPolicy,
    FieldKind,
    LimitField,
    LimitsError,
    LimitsModel,
)

type Load = float | Literal["high_z"]
type Setting = float | int | str | bool
type Settings = dict[str, Setting | None]


@dataclass(frozen=True)
class GeneratorModelRow(ModelRow):
    channels: tuple[str, ...]
    source_ohms: float
    open_peak_v: float
    load_range: tuple[float, float]
    resolution_v: float

    def __post_init__(self) -> None:
        if (
            not isinstance(self.channels, tuple)
            or not self.channels
            or len(set(self.channels)) != len(self.channels)
            or not all(isinstance(name, str) and name.strip() for name in self.channels)
        ):
            raise TypeError("a generator needs distinct channel names")
        if not isinstance(self.load_range, tuple) or len(self.load_range) != 2:
            raise TypeError("give the minimum and maximum load")
        for value in (
            self.source_ohms,
            self.open_peak_v,
            *self.load_range,
            self.resolution_v,
        ):
            if type(value) not in (int, float) or not isfinite(value) or value <= 0:
                raise TypeError("generator ratings must be positive finite numbers")
        if self.load_range[0] > self.load_range[1]:
            raise TypeError("give the minimum and maximum load in order")

    def load_problem(self, load: float) -> str | None:
        """A family may restrict which in-range resistances the display retains."""
        return None

    def minimum_amplitude(self, load: Load) -> float:
        """The smallest programmable swing in Vpp at the display load."""
        return 0.0

    def displayed_levels(self, settings: Settings) -> Settings:
        """Apply the family's display rounding to the projected level settings."""
        return settings

    def readback_errors(
        self,
        signal: Mapping[str, Setting | None],
        instrument_limits: Mapping[str, float | None] | None = None,
    ) -> tuple[Decimal, Decimal] | None:
        """Amplitude and offset rounding errors in volts, or None for conflicting readings."""
        return Decimal(0), Decimal(0)


@dataclass(frozen=True)
class Levels:
    low: float
    high: float


@dataclass(frozen=True)
class SignedLimits:
    load: Load
    window: Levels
    limits: Levels
    none: tuple[str, ...]


def _scale(row: GeneratorModelRow, load: Load) -> Fraction:
    if load == "high_z":
        return Fraction(1)
    resistance = Fraction(str(load))
    return resistance / (resistance + Fraction(str(row.source_ohms)))


def at_load(
    row: GeneratorModelRow, volts: float | Decimal, source: Load, target: Load
) -> float:
    """Undo the display scale, then apply the divider at the actual load."""
    return float(Fraction(str(volts)) * _scale(row, target) / _scale(row, source))


def peaks(
    row: GeneratorModelRow,
    signal: Mapping[str, Setting | None],
    load: Load,
    *,
    readback: bool = True,
    instrument_limits: Mapping[str, float | None] | None = None,
) -> Levels | None:
    """Bound every mode by the full swing, including when noise is added.
    Include the family's rounding uncertainty when bounding a readback.
    DC stays at the offset. These bounds do not cover switching transients.
    """
    shape, panel = signal.get("shape"), signal.get("load")
    amplitude, offset = signal.get("amplitude"), signal.get("offset")
    if (
        signal.get("unit") != "Vpp"
        or not isinstance(shape, str)
        or not shape
        or not _valid_load(row, panel)
        or type(amplitude) not in (float, int)
        or type(offset) not in (float, int)
        or not isfinite(amplitude)
        or not isfinite(offset)
        or amplitude < 0
    ):
        return None
    # Preserve decimal ties through both the offset and the divider.
    center = Fraction(str(offset))
    half = Fraction(str(amplitude)) / 2
    display = _scale(row, panel)
    rating = Fraction(str(row.open_peak_v)) * display
    margin = 0
    if readback:
        errors = row.readback_errors(signal, instrument_limits)
        if errors is None:
            return None
        amp_error, offset_error = errors
        half_error = Fraction(amp_error) / 2
        margin = Fraction(offset_error)
        # Could any signal matching both readings fit the physical window?
        # Even a completely uncertain offset cannot make a wider swing fit.
        if max(0, abs(center) - margin) + max(0, half - half_error) > rating:
            return None
        half += half_error
    if shape == "dc":
        half = 0
    scale = _scale(row, load) / display
    low, high = center - half - margin, center + half + margin
    if readback:
        low, high = max(low, -rating), min(high, rating)
    return Levels(float(low * scale), float(high * scale))


def requested_peaks(
    row: GeneratorModelRow,
    current: Settings,
    changes: Mapping[str, Setting],
    load: Load,
) -> Levels | None:
    """Project the rendered settings from a verified display basis."""
    signal = current | changes
    if "low" in changes or "high" in changes:
        # An endpoint setter preserves the opposite end. In DC only the
        # resulting midpoint matters, even if the offset reply loses digits.
        center = Fraction(str(current["offset"]))
        half = Fraction(str(current["amplitude"])) / 2
        low = Fraction(str(changes["low"])) if "low" in changes else center - half
        high = Fraction(str(changes["high"])) if "high" in changes else center + half
        if signal["shape"] == "dc":
            low = high = (low + high) / 2
        return Levels(float(low), float(high))
    return peaks(row, signal, load, readback=False)


def level(row: GeneratorModelRow, volts: float) -> Decimal:
    """One grid for signal comparisons, including decimal ties."""
    step = Decimal(str(row.resolution_v))
    ticks = (Decimal(str(volts)) / step).to_integral_value(rounding=ROUND_HALF_UP)
    return ticks * step if ticks else Decimal(0)


def contains(
    row: GeneratorModelRow,
    outer: Levels,
    inner: Levels | None,
    *,
    resolved: bool = False,
) -> bool:
    """Keep exact bounds for values already resolved by the instrument."""

    def within(value: float, ceiling: float) -> bool:
        bound = Decimal(str(ceiling))
        if resolved or level(row, ceiling) != bound:
            return Decimal(str(value)) <= bound
        return level(row, value) <= bound

    return (
        inner is not None
        and within(-inner.low, -outer.low)
        and within(inner.high, outer.high)
    )


def moved_settings(
    row: GeneratorModelRow, before: Settings, after: Settings
) -> set[str]:
    """Compare known displayed settings before and after a write."""
    moved = set()
    for name, new in after.items():
        old = before.get(name)
        if old is None or new is None:
            continue
        if name in ("amplitude", "offset", "high", "low"):
            if level(row, old) != level(row, new):
                moved.add(name)
        elif old != new:
            moved.add(name)
    return moved


def _order(policy: ChannelPolicy) -> str | None:
    high, low = policy["high"], policy["low"]
    if high != NONE and low != NONE and high < low:
        return "high must be at least low"
    return None


GENERATOR_LIMITS = LimitsModel(
    fields=(
        LimitField("high", FieldKind.CEILING),
        LimitField("low", FieldKind.FLOOR),
        LimitField("load", FieldKind.FIXED, words=("high_z",), change_is_raise=True),
    ),
    caps=frozenset(),
    cross_check=_order,
)


def _valid_load(row: GeneratorModelRow, load: object) -> bool:
    minimum, maximum = row.load_range
    return load == "high_z" or (
        type(load) in (float, int) and minimum <= load <= maximum
    )


def resolve_limits(row: GeneratorModelRow, policy: ChannelPolicy) -> SignedLimits:
    """Resolve an already parsed policy before connecting or approving a change."""
    load = policy["load"]
    if not _valid_load(row, load):
        minimum, maximum = row.load_range
        raise LimitsError(f"load must be high_z or {minimum:g} to {maximum:g} Ω")
    if load != "high_z" and (problem := row.load_problem(load)):
        raise LimitsError(problem)
    # A copied rating must pass even a gate comparing the exact numbers.
    step = Fraction(str(row.resolution_v))
    rating = Fraction(str(row.open_peak_v)) * _scale(row, load)
    peak = float((rating // step) * step)
    window = Levels(-peak, peak)
    none = tuple(key for key in ("low", "high") if policy[key] == NONE)
    low = window.low if "low" in none else policy["low"]
    high = window.high if "high" in none else policy["high"]
    if high < low:
        raise LimitsError("high must be at least low after resolving none")
    limits = Levels(low, high)
    if low < window.low or high > window.high:
        raise LimitsError("high and low must be within the rated window at this load")
    return SignedLimits(load, window, limits, none)


def load_text(load: Load) -> str:
    return "High Z" if load == "high_z" else f"{Decimal(str(load)).normalize():f} Ω"


def normalize_checked_text(text: str) -> str:
    """Compare copied approval text without changing what the server shows."""
    return unicodedata.normalize("NFKC", text).replace("−", "-")


def _changing(line: str) -> str | None:
    """The first character of ``line`` that normalization changes beyond the
    allowed folds of a minus and a space, or None."""
    for char in line:
        if char.isascii() or char == "−":
            continue
        if normalize_checked_text(char) not in (char, " "):
            return char
    return None


def checked_text_problem(
    given: list[str], expected: list[str], *, mismatch: str
) -> str | None:
    """Allow a minus or a space to fold, but never read e.g. 10³ Ω as 103 Ω.
    A line copied exactly from the server's passes as it is, so the server's
    own text, such as wiring from the bench file with a µ in it, never makes a
    copy refused. Any other line is refused if it holds a character that
    changes under normalization, and a server line that holds one must be
    copied exactly: folded, it could show another meaning.
    """
    for index, line in enumerate(given):
        if index < len(expected) and line == expected[index]:
            continue
        if char := _changing(line):
            return (
                f"Approval text contains {char!r} (U+{ord(char):04X}"
                f" {unicodedata.name(char)}), which changes under Unicode normalization"
            )
        if index < len(expected) and _changing(expected[index]):
            return mismatch
    if [normalize_checked_text(line) for line in given] != [
        normalize_checked_text(line) for line in expected
    ]:
        return mismatch
    return None


def format_range(
    row: GeneratorModelRow,
    channel: str | None,
    bounds: Levels,
    load: Load,
    *,
    none: tuple[str, ...] = (),
) -> str:
    """The same signed range for status, proposed limits and approvals."""

    def volts(value: float) -> str:
        return f"{Decimal(str(value or 0)).normalize():+f} V".replace("-", "−")

    text = f"{volts(bounds.low)} to {volts(bounds.high)} at {load_text(load)}"
    if channel is not None:
        text = f"{channel} {text}"
    if none:
        text += f' ("none" uses the rated window for {" and ".join(none)})'
    return text


def format_change(
    row: GeneratorModelRow,
    unit: str,
    before: Mapping[str, ChannelPolicy],
    after: Mapping[str, ChannelPolicy],
) -> str:
    """Show the changed channels in model order, each side at its own load."""

    def shown(channel: str | None, policy: ChannelPolicy) -> str:
        bounds = resolve_limits(row, policy)
        return format_range(row, channel, bounds.limits, bounds.load, none=bounds.none)

    return " | ".join(
        f"{unit} {shown(ch, before[ch])} → {shown(None, after[ch])}"
        for ch in row.channels
        if ch in after and before[ch] != after[ch]
    )
