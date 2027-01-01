"""A saved recording as the door gives it: one channel, ready to draw.

It reads what ``capture_window`` reads, so units, gaps and doubts are those that Claude gets.
Every field is chosen here by name, and every refusal is a sentence of this file. So no path
on this computer and no session goes out.
"""

from fractions import Fraction
from typing import Any

from pydantic import MISSING

from beamfind.capture_tools import (
    CHANGES_CUT,
    MAX_POINTS,
    CaptureWindowResult,
    WindowArgs,
    _window,
)
from beamfind.scope.captures import (
    CaptureGone,
    CaptureRecord,
    CaptureStore,
    digital_time,
)
from beamfind.words import listed


class Unanswered(Exception):
    """Why there's nothing to give, in words for whoever asked."""


def recording(
    store: CaptureStore | None,
    capture_id: str,
    channel: str,
    start_s: float | None,
    stop_s: float | None,
) -> dict[str, Any]:
    """One channel between two times, or all of it. It reads the disk, so call it in a
    thread."""
    if start_s is not None and stop_s is not None and stop_s < start_s:
        raise Unanswered("stop_s must be at or after start_s")
    name = f"recording {capture_id!r}"
    if store is None:
        raise Unanswered(f"{name} can't be read")
    try:
        with store.reader(capture_id) as record:
            if channel not in record.channels:
                raise Unanswered(
                    f"{name} has no channel {channel!r}. It has {listed(record.channels)}"
                )
            first, last = _span(record, channel)
            # A time that's given alone may lie outside. Then the window does, too.
            if stop_s is None:
                stop_s = last if start_s is None else max(last, start_s)
            if start_s is None:
                start_s = min(first, stop_s)
            args = WindowArgs(
                capture_id=capture_id,
                channel=channel,
                start_s=start_s,
                stop_s=stop_s,
                max_points=MAX_POINTS,
            )
            window = _window(store, args)
    except CaptureGone as e:
        raise Unanswered(
            f"there's no {name} any more, or there never was. Beamfind deletes them after"
            " 7 days, or sooner when they pass 2 GiB"
        ) from e
    except (KeyError, ValueError, ArithmeticError) as e:  # CaptureRefused too
        raise Unanswered(f"{name} can't be read") from e
    # Between two samples the digital lines still have a level.
    if not (window.digital.index if window.mode == "digital" else window.points):
        raise Unanswered(
            f"{name} has nothing there. It goes from {first:g} s to {last:g} s"
        )
    return {
        "instrument": record.unit,
        "taken_at": record.taken_wall,
        "may_be_older": record.label == "reused",
        "trigger": record.label,
        # After an arm, ``taken_at`` is when it was fetched, maybe hours later.
        "triggered_between": record.bracket if record.label == "triggered" else None,
        "channel": channel,
        "from_s": max(start_s, first),
        "to_s": min(stop_s, last),
        **_drawn(window, min(stop_s, last)),
        "recording_notes": [*record.warnings, *record.notes],
    }


def _span(record: CaptureRecord, channel: str) -> tuple[float, float]:
    """The times of its first and last sample."""
    if channel == "digital" and (digital := record.digital) is not None:
        time = digital_time(digital.t0_s, digital.dt_s)
        return time(0), time(digital.points - 1)
    info = record.channels[channel]
    preamble = {key.upper(): value for key, value in info.preamble.items()}
    first, step = Fraction(preamble["XZERO"]), Fraction(preamble["XINCR"])
    return float(first), float(first + (info.points - 1) * step)


def _drawn(window: CaptureWindowResult, end: float) -> dict[str, Any]:
    if window.mode == "digital":
        changes = window.digital
        cut = changes.change_count > MAX_POINTS
        path = CHANGES_CUT.format(MAX_POINTS)  # it points to a file on this computer
        return {
            "lines": list(changes.lines),
            "times_s": changes.time_s,
            "words": [int(word, 16) for word in changes.word],
            "shown_to_s": changes.time_s[-1] if cut else end,
            "cut": cut,
            "notes": [note for note in window.notes if note != path],
        }
    in_volts = window.unit is MISSING
    drawn: dict[str, Any] = {"unit": "V" if in_volts else window.unit}
    if window.mode == "buckets":
        drawn |= {
            "low": window.buckets.min,
            "high": window.buckets.max,
            "low_times_s": window.buckets.min_times_s,
            "high_times_s": window.buckets.max_times_s,
            "gaps": window._gaps,
        }
    else:
        values = window.volts if in_volts else window.values
        drawn |= {"times_s": window.times_s, "values": values}
    return drawn | {"notes": window.notes}
