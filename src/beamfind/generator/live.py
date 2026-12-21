"""Turning a generator on and changing its live signal: the envelope a person
approves, the cover it leaves the caller, the order of live writes, and the text
the server writes for each approval.

**The envelope** is a signed range per channel, in volts at the declared load. A
turn-on's must contain the configured peaks and lie within the signed limits in
force; the preview proposes the peaks plus a margin, clipped to the limits (and
to a grant), which is only a proposal.

**The cover** is what a turn-on or a live change leaves its session: the
envelope, usable while its connection, bench_safe epoch, deadline and grant all
stand and the channel hasn't read anything but on since. It lives in memory only.

**Live writes** keep every state they leave behind inside a bound: the cover and
the limits for an unmarked change, the hull of the starting peaks and the new
envelope for an approved one (and the grant too, under one). The order of the
level writes is chosen so that each predicted state is inside; each write is then
read back, and the next is predicted again from what was read.

Nothing here talks to an instrument or knows a family's commands.
"""

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from fractions import Fraction
from itertools import permutations

from beamfind.generator.levels import (
    GeneratorModelRow,
    Levels,
    Load,
    Setting,
    Settings,
    format_range,
    peaks,
)
from beamfind.generator.types import ChannelStatus

# The settings whose writes can move a channel's peaks. Every other setting a
# generator takes leaves the settled peaks where they are.
LEVEL_SETTINGS = ("shape", "amplitude", "offset", "high", "low")
# The settings that set the levels, each derived from the others.
LEVELS = ("amplitude", "offset", "high", "low")
# The preview's proposed margin around the peaks: a tenth of the larger peak
# magnitude, and at least this much. Only a proposal: the server accepts any
# envelope that contains the peaks and lies within the limits.
MARGIN = Decimal("0.1")
MIN_MARGIN_V = Decimal("0.05")
# The timer a preview proposes when none is asked for.
DEFAULT_TIMER_S = 600
# What a preview leaves between an armed call's timer and its grant's end, for
# the calls in between. The generator's own, at least a second.
GRANT_SLACK_S = 30
# The run modes a description names when they read on.
_MODES = (
    ("am", "AM"),
    ("fm", "FM"),
    ("pm", "PM"),
    ("fsk", "FSK"),
    ("pwm", "PWM"),
    ("sweep", "sweep"),
    ("burst", "burst"),
)


@dataclass(frozen=True)
class Cover:
    """What a turn-on or a live change approved for its session on one channel."""

    channel: str
    session: str | None
    op_id: str
    generation: int
    safe_epoch: int
    # On the service timer's clock; None for a timer of "none".
    deadline: float | None
    envelope: Levels
    grant_id: str | None


def hull(*bounds: Levels) -> Levels:
    return Levels(min(b.low for b in bounds), max(b.high for b in bounds))


def intersect(*bounds: Levels) -> Levels | None:
    """The levels inside every bound, or None if they share none."""
    low, high = max(b.low for b in bounds), min(b.high for b in bounds)
    return Levels(low, high) if low <= high else None


def _after(
    center: Fraction, amplitude: Fraction, name: str, value: Setting
) -> tuple[Fraction, Fraction]:
    """The offset and amplitude after one level write: an endpoint keeps the
    other end, and an offset or amplitude keeps the other of the two."""
    if name == "offset":
        return Fraction(str(value)), amplitude
    if name == "amplitude":
        return center, Fraction(str(value))
    low, high = center - amplitude / 2, center + amplitude / 2
    if name == "high":
        high = Fraction(str(value))
    else:
        low = Fraction(str(value))
    return (high + low) / 2, high - low


def _levels(center: Fraction, amplitude: Fraction) -> Settings:
    return {
        "amplitude": float(amplitude),
        "offset": float(center),
        "high": float(center + amplitude / 2),
        "low": float(center - amplitude / 2),
    }


def _apply(settings: Settings, name: str, value: Setting) -> Settings:
    """The settings after one write, as the class expects them: an endpoint keeps
    the other end, and amplitude, offset, high and low follow one another."""
    after = dict(settings)
    after[name] = value
    if name not in LEVELS:
        return after
    amplitude, offset = settings.get("amplitude"), settings.get("offset")
    if not isinstance(amplitude, int | float) or not isinstance(offset, int | float):
        return after
    center, swing = _after(Fraction(str(offset)), Fraction(str(amplitude)), name, value)
    after.update(_levels(center, swing))
    return after


def _shown(
    row: GeneratorModelRow,
    current: ChannelStatus,
    settings: Settings,
    changes: Mapping[str, Setting],
) -> ChannelStatus:
    """The reading the generator would give with these settings: rounded as it
    displays them, with peaks at the declared load."""
    load = current.declared_load
    possible = not {"amplitude", "high", "low"}.intersection(changes) or (
        settings["amplitude"] >= row.minimum_amplitude(load)
    )
    displayed = row.displayed_levels(settings)
    limits = {key: current.instrument_limits.get(key) for key in ("high", "low")}
    signal = peaks(row, displayed, load, instrument_limits=limits) if possible else None
    return current.model_copy(
        update={
            "settings": displayed,
            "peaks": signal,
            "nominal_peaks": peaks(row, displayed, load, readback=False)
            if signal
            else None,
        }
    )


def predict(
    row: GeneratorModelRow, current: ChannelStatus, changes: Mapping[str, Setting]
) -> ChannelStatus:
    """Project the display after these writes from a verified reading.

    Apply the settings before rounding. An endpoint setter retains the other
    end, including any extra digits from an earlier write in this order.
    """
    settings = current.settings
    for name, value in changes.items():
        settings = _apply(settings, name, value)
    return _shown(row, current, settings, changes)


def _starts(
    row: GeneratorModelRow, current: ChannelStatus, known: Mapping[str, Setting]
) -> list[tuple[Fraction, Fraction]] | None:
    """Offset and amplitude pairs whose hull holds every signal the reading
    allows: the displayed pair with its rounding either way, narrowed by an
    endpoint ``known`` exactly because this call wrote it. None if unreadable."""
    settings = current.settings
    offset, amplitude = settings.get("offset"), settings.get("amplitude")
    if not isinstance(amplitude, int | float) or not isinstance(offset, int | float):
        return None
    errors = row.readback_errors(settings)
    if errors is None:
        return None
    amp_error, offset_error = Fraction(errors[0]), Fraction(errors[1])
    center, swing = Fraction(str(offset)), Fraction(str(amplitude))
    ends = {k: Fraction(str(v)) for k, v in known.items() if k in ("high", "low")}
    if len(ends) == 2:
        return [((ends["high"] + ends["low"]) / 2, ends["high"] - ends["low"])]
    for end, sign in (("high", 1), ("low", -1)):
        if end in ends:
            value = ends[end]
            # The other end as the offset reads, and as the amplitude reads.
            lowest = max(
                2 * (center - offset_error) - value, value - sign * swing - amp_error
            )
            highest = min(
                2 * (center + offset_error) - value, value - sign * swing + amp_error
            )
            if lowest <= highest:
                return [
                    ((value + other) / 2, sign * (value - other))
                    for other in (lowest, highest)
                ]
    return [
        (center + i * offset_error, max(Fraction(0), swing + j * amp_error))
        for i in (-1, 1)
        for j in (-1, 1)
    ]


def predictions(
    row: GeneratorModelRow,
    current: ChannelStatus,
    changes: Mapping[str, Setting],
    known: Mapping[str, Setting] | None = None,
) -> list[ChannelStatus]:
    """Every display these writes could leave, from a verified reading. Judge
    a write by all of them.

    An amplitude or offset write keeps the other of the two as it is, so its
    display follows exactly from the reading. An endpoint write keeps the other
    end as the generator holds it, which can carry digits the display doesn't
    show: the result is projected for the whole range the reading allows, and
    the corners of the offsets and amplitudes it can lead to are displayed.
    Each displayed peak moves one way with the offset and one way with the
    amplitude, so those corners bound every display in between. ``known``
    names endpoints this call has already written, which the generator holds
    exactly.
    """
    if not {"high", "low"}.intersection(changes):
        return [predict(row, current, changes)]
    starts = _starts(row, current, known or {})
    if starts is None:
        return [current.model_copy(update={"peaks": None, "nominal_peaks": None})]
    settings = dict(current.settings)
    finals = []
    for center, swing in starts:
        for name, value in changes.items():
            if name in LEVELS:
                center, swing = _after(center, swing, name, value)
            else:
                settings[name] = value
        finals.append((center, swing))
    # A swing below the generator's minimum is refused and changes nothing,
    # so it is no outcome to judge. Whether the write is possible at all
    # follows the reading, as for every other write.
    nominal = predict(row, current, changes)
    if nominal.peaks is None:
        return [nominal]
    least = Fraction(str(row.minimum_amplitude(current.declared_load)))
    centers = [c for c, _ in finals]
    swings = [max(s, least) for _, s in finals]
    return [
        _shown(row, current, settings | _levels(c, s), changes)
        for c in sorted({min(centers), max(centers)})
        for s in sorted({min(swings), max(swings)})
    ]


def predicted_within(
    row: GeneratorModelRow,
    current: ChannelStatus,
    changes: Mapping[str, Setting],
    bound: Levels,
    known: Mapping[str, Setting] | None = None,
) -> bool:
    return all(
        state.within(row, bound) for state in predictions(row, current, changes, known)
    )


def predicted_peaks(
    row: GeneratorModelRow, states: Iterable[ChannelStatus]
) -> Levels | None:
    """The judged peaks of every state, as one range; None if any is unknown."""
    found = [state.judged_peaks(row) for state in states]
    if not found or any(levels is None for levels in found):
        return None
    return hull(*[levels for levels in found if levels is not None])


def level_order(
    row: GeneratorModelRow,
    current: ChannelStatus,
    changes: Mapping[str, Setting],
    bound: Levels,
    setting_order: Callable[[dict[str, Setting], Settings], list[str]],
) -> list[str] | None:
    """Try each level order with the family's coupled controls in place.
    The family sees the entire change, including the requested shape."""
    names = [name for name in changes if name in LEVEL_SETTINGS]
    for levels in permutations(names):
        candidate = {name: changes[name] for name in levels}
        candidate.update(changes)
        order = setting_order(candidate, current.settings)
        written = {}
        states = [current]
        for name in order:
            if name in LEVEL_SETTINGS:
                written[name] = changes[name]
                states = predictions(row, current, written)
            if not all(state.within(row, bound) for state in states):
                break
        else:
            return order
    return None


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def proposed_envelope(
    row: GeneratorModelRow, signal: Levels, clips: Iterable[Levels]
) -> Levels:
    """The signal's peaks with the margin, out to the row's resolution, then
    clipped to each of ``clips``. It may fail to contain the peaks when they lie
    outside a clip: the caller checks."""
    step = _decimal(row.resolution_v)
    low, high = _decimal(signal.low), _decimal(signal.high)
    margin = max(MARGIN * max(abs(low), abs(high)), MIN_MARGIN_V)
    low = ((low - margin) / step).to_integral_value(ROUND_FLOOR) * step
    high = ((high + margin) / step).to_integral_value(ROUND_CEILING) * step
    proposal = Levels(float(low), float(high))
    for clip in clips:
        proposal = Levels(max(proposal.low, clip.low), min(proposal.high, clip.high))
    return proposal


def _number(value: float) -> str:
    text = f"{_decimal(value).normalize():f}"
    return "0" if text in ("-0", "0") else text.replace("-", "−")


def seconds_text(timer_s: float) -> str:
    return f"{_number(timer_s)} s"


def _hertz(value: float) -> str:
    hertz = _decimal(value)
    for scale, prefix in ((Decimal(10) ** 6, "M"), (Decimal(1000), "k")):
        if abs(hertz) >= scale:
            return f"{_number(float(hertz / scale))} {prefix}Hz"
    return f"{_number(value)} Hz"


def describe(
    row: GeneratorModelRow, settings: Settings, nominal: Levels, load: Load
) -> str:
    """A channel's signal in words, with its peaks at the declared load: "sine
    1 kHz, 1 Vpp, offset 0 V: peaks −0.5 V to +0.5 V at High Z". Everything it
    names is read; its peaks are the displayed ones."""
    shape = settings.get("shape")
    parts = [str(shape)]
    if shape != "dc" and isinstance(settings.get("frequency"), int | float):
        parts[0] += f" {_hertz(settings['frequency'])}"
    modes = [word for key, word in _MODES if settings.get(key) is True]
    if settings.get("noise_add") is True:
        modes.append("noise added")
    if modes:
        parts[0] += f" with {' and '.join(modes)}"
    if shape != "dc":
        parts.append(f"{_number(settings['amplitude'])} Vpp")
    parts.append(f"offset {_number(settings['offset'])} V")
    return f"{', '.join(parts)}: peaks {format_range(row, None, nominal, load)}"


def timer_note(channel: str, timer_s: float | str, *, change: bool = False) -> str:
    if timer_s == "none":
        return f"Beamfind won't turn {channel} off by itself."
    after = "this change" if change else "it turns on"
    return (
        f"Beamfind turns {channel} off {seconds_text(timer_s)} after {after}, even"
        " if you change it at the panel; it can only act while Beamfind is running"
        " and the computer is awake."
    )


def envelope_note(
    row: GeneratorModelRow, channel: str, envelope: Levels, load: Load
) -> str:
    return (
        f"Within {format_range(row, channel, envelope, load)}, levels, frequency,"
        " shape and modulation may change without asking."
    )


def approval_notes(
    row: GeneratorModelRow,
    envelopes: Mapping[str, Levels],
    loads: Mapping[str, Load],
    timer_s: float | str,
    always_live: Iterable[str],
    *,
    change: bool = False,
) -> list[str]:
    """The consequence lines a turn-on or a live change is approved with, in the
    owner's wording: each channel's timer and envelope, then each output that is
    always live."""
    lines = []
    for channel, envelope in envelopes.items():
        lines.append(timer_note(channel, timer_s, change=change))
        lines.append(envelope_note(row, channel, envelope, loads[channel]))
    lines.extend(f"{line}." for line in always_live)
    return lines


def clock_text(wall: float | None) -> str | None:
    if wall is None:
        return None
    return time.strftime("%H:%M:%S", time.localtime(wall))
