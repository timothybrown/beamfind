"""Turning a generator on and changing its live signal: the envelope a person
approves, the cover it leaves the caller, the order of live writes, and the text
the server writes for each approval.

**The envelope** is a signed range per channel, in volts at the declared load. A
turn-on's must contain the configured peaks and lie within the signed limits in
force; the preview proposes the peaks plus a margin, clipped to the limits (and
to a grant), which is only a proposal.

**The cover** is what a turn-on or a live change leaves its session: the
envelope, usable while its connection, bench_safe epoch, deadline and grant all
stand and the channel hasn't read anything but on since. It lives in memory only,
in the shared book (``beamfind.cover``).

**Live writes** keep every state they leave behind inside a bound: the cover and
the limits for an unmarked change, the hull of the starting peaks and the new
envelope within the limits for an approved one (and the grant too, under one).
The order of the level writes is chosen so that each predicted state is inside;
each write is then read back, and the next is predicted again from what was read.

Nothing here talks to an instrument or knows a family's commands.
"""

import time
from collections.abc import Callable, Iterable, Mapping
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from fractions import Fraction
from itertools import permutations
from pathlib import Path
from typing import Any

from beamfind import service_timer
from beamfind.cover import Cover, CoverReasons  # noqa: F401 - Cover by its old path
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
# The timer a preview proposes under a grant, which needs one, when none is asked for.
DEFAULT_TIMER_S = 600
# What a preview leaves between an armed call's timer and its grant's end, for
# the calls in between. The generator's own, at least a second.
GRANT_SLACK_S = 30
# Why a session can't use a cover on a channel, in the generator's words.
COVER_REASONS = CoverReasons(
    missing="this session has no current approval to change {channel} while it is on",
    other_session="the approval for {channel} belongs to another session",
    reconnected="{name} reconnected since the range for {channel} was approved",
    stopped="a stop ran since the range for {channel} was approved",
    deadline="{channel}'s timer deadline has passed",
    grant_ended="the grant that authorized changes to {channel} has ended",
)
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


class TimerBook(service_timer.TimerBook):
    """A generator's book: the shared one, whose texts call the instrument a
    generator and name its output_off tool, on the suspend-counting clock unless
    given ``clock``. The rest of its arguments are the shared book's."""

    def __init__(
        self,
        unit: str,
        serial: str,
        channels: Iterable[str],
        state_dir: Path,
        *,
        clock: Callable[[], float] | None = None,
        **options: Any,
    ) -> None:
        super().__init__(
            unit,
            serial,
            channels,
            state_dir,
            instrument="generator",
            off_tool=f"{unit}_output_off",
            clock=service_timer.suspend_counting_clock() if clock is None else clock,
            **options,
        )


def hull(*bounds: Levels) -> Levels:
    return Levels(min(b.low for b in bounds), max(b.high for b in bounds))


def intersect(*bounds: Levels) -> Levels | None:
    """The levels inside every bound, or None if they share none."""
    low, high = max(b.low for b in bounds), min(b.high for b in bounds)
    return Levels(low, high) if low <= high else None


def _apply(settings: Settings, name: str, value: Setting) -> Settings:
    """The settings after one write, as the class expects them: an endpoint keeps
    the other end, and amplitude, offset, high and low follow one another."""
    after = dict(settings)
    after[name] = value
    if name not in ("amplitude", "offset", "high", "low"):
        return after
    amplitude, offset = settings.get("amplitude"), settings.get("offset")
    if not isinstance(amplitude, int | float) or not isinstance(offset, int | float):
        return after
    center, half = Fraction(str(offset)), Fraction(str(amplitude)) / 2
    low, high = center - half, center + half
    if name == "high":
        high = Fraction(str(value))
    elif name == "low":
        low = Fraction(str(value))
    else:
        center = Fraction(str(after["offset"]))
        half = Fraction(str(after["amplitude"])) / 2
        low, high = center - half, center + half
    after.update(
        amplitude=float(high - low),
        offset=float((high + low) / 2),
        high=float(high),
        low=float(low),
    )
    return after


def predict(
    row: GeneratorModelRow, current: ChannelStatus, changes: Mapping[str, Setting]
) -> ChannelStatus:
    """Project the display after these writes from a verified reading.

    Apply the settings before rounding. An endpoint setter retains the other
    end, including any extra digits from an earlier write in this order.

    A projection of level writes is judged exactly against a bound: only a
    reading's peaks may lie up to half a display step past one. Writes that
    leave the levels alone leave the reading's peaks, judged as that reading.
    """
    settings = current.settings
    for name, value in changes.items():
        settings = _apply(settings, name, value)
    load = current.declared_load
    possible = not {"amplitude", "high", "low"}.intersection(changes) or (
        settings["amplitude"] >= row.minimum_amplitude(load)
    )
    displayed = row.displayed_levels(settings)
    limits = {key: current.instrument_limits.get(key) for key in ("high", "low")}
    signal = peaks(row, displayed, load, instrument_limits=limits) if possible else None
    state = current.model_copy(
        update={
            "settings": displayed,
            "peaks": signal,
            "nominal_peaks": peaks(row, displayed, load, readback=False)
            if signal
            else None,
        }
    )
    if any(name in LEVEL_SETTINGS for name in changes):
        return state.as_prediction()
    return state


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
        state = current
        for name in order:
            if name in LEVEL_SETTINGS:
                written[name] = changes[name]
                state = predict(row, current, written)
            if not state.within(row, bound):
                break
        else:
            return order
    return None


def _decimal(value: float) -> Decimal:
    return Decimal(str(value))


def proposed_envelope(
    row: GeneratorModelRow, signal: Levels, clips: Iterable[Levels]
) -> Levels:
    """The signal's own peaks, out to the row's resolution, then clipped to each of
    ``clips``: a wider one is only for who asks. It may fail to contain the peaks when they lie
    outside a clip: the caller checks."""
    step = _decimal(row.resolution_v)
    low, high = _decimal(signal.low), _decimal(signal.high)
    low = (low / step).to_integral_value(ROUND_FLOOR) * step
    high = (high / step).to_integral_value(ROUND_CEILING) * step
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


def _sweep(settings: Settings) -> str:
    ends = f"{_hertz(settings['sweep_start'])} to {_hertz(settings['sweep_stop'])}"
    time = settings["sweep_time"]
    said = "an unknown time" if time is None else seconds_text(time)
    words = [f"sweep {ends} in {said}"]
    if settings["sweep_mode"] == "manual":
        words[0] += " on request"
    if settings["sweep_spacing"] != "linear":
        words.append(settings["sweep_spacing"] or "unknown spacing")
    if settings["sweep_direction"] != "up":
        words.append(settings["sweep_direction"] or "unknown direction")
    return ", ".join(words)


def _fm(settings: Settings) -> str:
    rate, shape = settings["fm_frequency"], settings["fm_shape"]
    at = "an unknown frequency" if rate is None else _hertz(rate)
    named = "" if shape == "sine" else f" ({shape or 'unknown shape'})"
    return f"FM {_hertz(settings['fm_deviation'])} at {at}{named}".replace("_", " ")


def _burst(settings: Settings) -> str:
    cycles, how = settings["burst_cycles"], "on request"
    if settings["trigger_source"] == "timer":
        timer = settings["trigger_timer"]
        how = f"every {seconds_text(timer)}" if timer else "at an unknown interval"
    words = [f"{cycles} cycle{'s' * (cycles != 1)} {how}"]
    count, delay = settings.get("burst_count", 1), settings.get("burst_delay", 0.0)
    if count != 1:
        words.append(f"{count or 'an unknown number of'} bursts for one trigger")
    if delay != 0:
        late = "an unknown time" if delay is None else seconds_text(delay)
        words.append(f"delayed by {late}")
    return ", ".join(words)


def describe(
    row: GeneratorModelRow, settings: Settings, nominal: Levels, load: Load
) -> str:
    """A channel's signal in words, with its peaks at the declared load: "sine
    1 kHz, 1 Vpp, offset 0 V: peaks −0.5 V to +0.5 V at High Z". Everything it
    names is read; its peaks are the displayed ones."""
    shape = settings.get("shape")
    parts = [str(shape)]
    modes = {key: word for key, word in _MODES if settings.get(key) is True}
    if row.names_modes and modes.pop("sweep", None):
        parts.append(_sweep(settings))
    elif shape != "dc" and isinstance(settings.get("frequency"), int | float):
        parts[0] += f" {_hertz(settings['frequency'])}"
    if row.names_modes and modes.pop("fm", None):
        parts.append(_fm(settings))
    if row.names_modes and modes.pop("burst", None):
        parts.append(_burst(settings))
    modes = [*modes.values()]
    if settings.get("noise_add") is True:
        modes.append("noise added")
    if modes:
        parts[0] += f" with {' and '.join(modes)}"
    if shape != "dc":
        parts.append(f"{_number(settings['amplitude'])} Vpp")
    parts.append(f"offset {_number(settings['offset'])} V")
    return f"{', '.join(parts)}: peaks {format_range(row, None, nominal, load)}"


def timer_note(
    channel: str,
    timer_s: float | str | None,
    *,
    change: bool = False,
    link: str = "USB",
    ends: str | None = None,
) -> str:
    """``timer_s`` None keeps the channel's timer, which ``ends`` then, if it has one."""
    if timer_s == "none" or (timer_s is None and ends is None):
        return f"Beamfind won't turn {channel} off by itself."
    if timer_s is None:
        starts = f"{channel}'s timer stays as it is and ends at {ends}. Beamfind then"
    else:
        after = f"changing {channel}" if change else f"turning {channel} on"
        starts = (
            f"Beamfind starts the {seconds_text(timer_s)} timer before {after}."
            " At the deadline it"
        )
    return (
        f"{starts} tries to turn {channel} off, even after panel changes."
        f" This needs Beamfind running, the computer awake and {link} connected."
        f" {channel} can stay on past the deadline."
    )


def envelope_note(
    row: GeneratorModelRow,
    channel: str,
    envelope: Levels,
    load: Load,
    settings: Settings,
) -> str:
    return (
        f"Within {format_range(row, channel, envelope, load)},"
        f" {row.may_change_now(settings)} may change without asking."
    )


def approval_notes(
    row: GeneratorModelRow,
    envelopes: Mapping[str, Levels],
    loads: Mapping[str, Load],
    timer_s: float | str | None,
    always_live: Iterable[str],
    *,
    change: bool = False,
    link: str = "USB",
    settings: Mapping[str, Settings] | None = None,
    ends: Mapping[str, str | None] | None = None,
) -> list[str]:
    """The consequence lines a turn-on or a live change is approved with: each
    channel's timer and envelope, then each output that is always live. ``link`` is what
    lies between them and the computer, and ``settings`` what each channel shows."""
    lines = []
    for channel, envelope in envelopes.items():
        end = (ends or {}).get(channel)
        lines.append(timer_note(channel, timer_s, change=change, link=link, ends=end))
        shows = (settings or {}).get(channel, {})
        lines.append(envelope_note(row, channel, envelope, loads[channel], shows))
    lines.extend(f"{line}." for line in always_live)
    return lines


def clock_text(wall: float | None) -> str | None:
    if wall is None:
        return None
    return time.strftime("%H:%M:%S", time.localtime(wall))
