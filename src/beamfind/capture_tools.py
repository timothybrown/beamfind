"""Built-in tools for reading stored captures without accessing the instrument."""

import math
import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from fractions import Fraction
from functools import partial
from typing import Annotated, Literal

import anyio.to_thread
from pydantic import MISSING, BaseModel, Field, FiniteFloat, PrivateAttr

from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, ToolInput, ToolResult, ToolSpec
from beamfind.scope.captures import (
    SIGN_UNKNOWN,
    CaptureChannel,
    CaptureRecord,
    CaptureRefused,
    CaptureStore,
    DigitalPaths,
    DigitalRecord,
    digital_changes,
    digital_time,
)
from beamfind.scope.summary import (
    ChannelSummary,
    DigitalSummary,
    channel_summary,
    clipped_codes,
    digital_summary,
    empty_codes,
    preview,
)
from beamfind.scope.waveform import Waveform, signed_rails, validity
from beamfind.workers import Refused

MAX_POINTS = 2_000
# Reserve space for MCP framing and labels. A point has two numbers, either a
# voltage and time or one half of a bucket's four values. Allow 25 characters
# per JSON float (sign, 17 digits, decimal point and signed exponent), plus a comma.
# A digital row fits too: a seven-digit index, a 12-significant-digit time and
# two quoted hex words, in separate columns.
_DEFAULT_WINDOW_POINTS = (30_000 - 1_024) // (2 * 26)
# Keep a minimum tolerance even near zero, where the endpoint ULP is tiny.
_SAMPLE_TOLERANCE_DIGITS = 6
_SAMPLE_TOLERANCE = Fraction(1, 10**_SAMPLE_TOLERANCE_DIGITS)
CHANGES_CUT = (
    "Changes after the first {} are not shown."
    " The file path is on the machine running Beamfind."
)


class ListArgs(ToolInput):
    pass


class InfoArgs(ToolInput):
    capture_id: str
    preview: bool = Field(default=False, strict=True)


class WindowArgs(ToolInput):
    capture_id: str
    channel: str
    start_s: FiniteFloat
    stop_s: FiniteFloat
    max_points: int = Field(
        default=_DEFAULT_WINDOW_POINTS, ge=1, le=MAX_POINTS, strict=True
    )


class CaptureEntry(BaseModel):
    id: str
    taken_wall: float
    label: str
    channels: dict[str, int]


class CaptureListResult(ToolResult):
    captures: list[CaptureEntry]

    def summary(self) -> str:
        if not self.captures:
            return "No saved captures."
        lines = []
        for record in self.captures:
            when = datetime.fromtimestamp(record.taken_wall, UTC).isoformat()
            channels = ", ".join(
                f"{name} ({points} points)" for name, points in record.channels.items()
            )
            lines.append(f"{record.id}  {when}  {record.label}  {channels}")
        return "\n".join(lines)


class ChannelPreview(BaseModel):
    """The lowest and highest volts in each of up to 100 equal parts of the record."""

    min: list[float | None]
    max: list[float | None]


@dataclass(frozen=True)
class CaptureChannelInfo(CaptureChannel):
    """``unit`` is only there if it isn't volts, and ``inverted`` if it is."""

    summary: ChannelSummary
    preview: Annotated[
        ChannelPreview | None, Field(exclude_if=lambda preview: preview is None)
    ] = None
    unit: Annotated[str | None, Field(exclude_if=lambda unit: unit is None)] = None
    inverted: Annotated[bool, Field(exclude_if=lambda inverted: not inverted)] = False


@dataclass(frozen=True)
class DigitalInfo:
    record: DigitalRecord
    summary: DigitalSummary
    paths_on_beamfind: DigitalPaths


class CaptureInfoResult(ToolResult):
    id: str
    unit: str
    model: str
    firmware: str
    taken_wall: float
    session_public_id: str
    label: str
    bracket: tuple[float, float] | None
    stimulus: tuple[str, float, str] | None
    numacq: int | None
    averages: int | None
    settings: dict
    channels: dict[str, CaptureChannelInfo]
    digital: DigitalInfo | None = Field(
        default=None, exclude_if=lambda info: info is None
    )
    warnings: list[str]
    job_id: str | None

    def summary(self) -> str:
        names = []
        for name, channel in self.channels.items():
            said = ", ".join(_unusual(channel.settings))
            names.append(f"{name} ({said})" if said else name)
        note = ""
        if self.digital:
            names.append("digital (paths on the machine running Beamfind)")
            if self.digital.record.changes.state == "too busy":
                note = ". The record is too busy for a change list. digital.bin has every sample."
            elif self.digital.paths_on_beamfind.changes is None:
                note = ". The change list is missing. digital.bin has every sample."
        return f"{self.id}  {self.unit} ({self.model})  {self.label}  {', '.join(names)}{note}"


class WindowBuckets(BaseModel):
    min: list[float | None]
    max: list[float | None]
    min_times_s: list[float | None]
    max_times_s: list[float | None]


class DigitalWindow(BaseModel):
    """The starting sample, then changes. A nonzero starting mask counts once."""

    lines: tuple[str, ...]
    index: list[int] = []
    time_s: list[float] = []
    word: list[str] = []
    changed: list[str] = []
    change_count: int = 0
    path_on_beamfind: str | None = None


class CaptureWindowResult(ToolResult):
    capture_id: str
    channel: str
    points: int
    mode: Literal["raw", "screen", "buckets", "digital"]
    times_s: list[float] | None | MISSING = None
    volts: list[float | None] | None | MISSING = None
    unit: str | MISSING = MISSING
    values: list[float | None] | MISSING = MISSING
    buckets: WindowBuckets | None | MISSING = None
    # The window's points where the scope's range ends, if there are any.
    clipped: int | MISSING = MISSING
    digital: DigitalWindow | MISSING = MISSING
    _unusual: tuple[str, ...] = PrivateAttr(default=())
    # For the door: the buckets with gaps.
    _gaps: list[bool] = PrivateAttr(default=[])

    def summary(self) -> str:
        if self.digital is not MISSING:
            count = self.digital.change_count
            noun = "change" if count == 1 else "changes"
            return " ".join(
                [f"{self.capture_id}  digital  {count} {noun}.", *self.notes]
            )
        what = ", ".join([f"{self.points} points ({self.mode})", *self._unusual])
        return " ".join([f"{self.capture_id}  {self.channel}  {what}", *self.notes])


def _unit(settings: dict) -> str | None:
    """A channel's unit, or None for volts."""
    return None if settings.get("unit") in (None, "V") else settings["unit"]


def _unusual(settings: dict) -> tuple[str, ...]:
    """What a reader of a channel's numbers has to know first."""
    said = []
    if unit := _unit(settings):
        said.append("in an unknown unit" if unit == "unknown" else f"in {unit}")
    if settings.get("inverted"):
        said.append("inverted")
    return tuple(said)


def _described(
    result: CaptureWindowResult, settings: dict, record: CaptureRecord
) -> CaptureWindowResult:
    """Name a unit other than volts, an inverted channel, and points that aren't the
    scope's own samples but its screen's. Repeat what's in doubt about this channel or
    about the whole ``record``."""
    result._unusual = _unusual(settings)
    if unit := _unit(settings):
        result.unit = unit
        if result.volts is not None:
            result.values = result.volts
        result.volts = MISSING
    if settings.get("inverted"):
        result.notes.append(
            f"The scope inverted {result.channel}, so its values have the opposite sign"
            " of the signal."
        )
    elif "inverted" in settings and settings["inverted"] is None:
        result.notes.append(f"{result.channel}'s recording {SIGN_UNKNOWN}")
    result.notes += [*record.settings.get("doubts", ()), *settings.get("doubts", ())]
    if settings.get("points") == "screen":
        if result.mode == "raw":
            result.mode = "screen"
        result.notes.append(
            "These are the points that the scope's screen showed, not its own samples."
            " What happened between two of them may not show."
        )
        if record.label == "reused":
            result.notes.append(
                "Their age and trigger aren't known. An older recording can stand behind"
                " the new points, and a signal cut off before the scale or the offset was"
                " changed isn't counted as clipped."
            )
    return result


def _load_waveform(store: CaptureStore, record: CaptureRecord, name: str) -> Waveform:
    """Apply the saved Tek preamble, even if the scope is no longer on the bench."""
    import numpy as np

    from beamfind.instruments._tek_scope import calibration

    codes = store.load(record.id, name)
    info = record.channels[name]
    try:
        rails = tuple(info.settings.get("rails", signed_rails(codes.itemsize)))
        numbers = calibration(
            {key.upper(): value for key, value in info.preamble.items()}
        )
        return Waveform(
            channel=name,
            codes=codes.astype(np.int16, copy=False) if info.dtype == ">i2" else codes,
            t0=numbers["XZERO"],
            dt=numbers["XINCR"],
            y_mult=numbers["YMULT"],
            y_off=numbers["YOFF"],
            y_zero=numbers["YZERO"],
            valid=validity(
                codes,
                rails=rails,
                sentinel_codes=info.settings.get("sentinel_codes", ()),
            ),
            provenance={
                "settings": info.settings,
                "filter_hz": info.filter_hz,
                "rails": rails,
            },
        )
    except (KeyError, TypeError, ValueError) as error:
        raise CaptureRefused(
            f"capture {record.id} channel {name} has invalid calibration: {error}"
        ) from error


def _entry(record: CaptureRecord) -> CaptureEntry:
    return CaptureEntry(
        id=record.id,
        taken_wall=record.taken_wall,
        label=record.label,
        channels={name: channel.points for name, channel in record.channels.items()},
    )


def _channel_preview(wf: Waveform) -> ChannelPreview:
    extrema = preview(wf)
    return ChannelPreview(
        min=[_round_volts(value) for value in extrema.min],
        max=[_round_volts(value) for value in extrema.max],
    )


def _info(
    store: CaptureStore, capture_id: str, *, preview: bool = False
) -> CaptureInfoResult:
    with store.reader(capture_id) as record:
        channels = {}
        digital = None
        for name, channel in record.channels.items():
            if name == "digital":
                assert record.digital is not None
                words = store.load(capture_id, name)
                digital = DigitalInfo(
                    record.digital,
                    digital_summary(words, record.digital),
                    store.digital_paths(capture_id, record.digital),
                )
                continue
            wf = _load_waveform(store, record, name)
            channels[name] = CaptureChannelInfo(
                **asdict(channel),
                summary=channel_summary(wf),
                preview=_channel_preview(wf) if preview else None,
                unit=_unit(channel.settings),
                inverted=bool(channel.settings.get("inverted")),
            )
    return CaptureInfoResult(
        **(asdict(record) | {"channels": channels, "digital": digital})
    )


def _round_volts(value: float | None) -> float | None:
    return None if value is None else float(f"{value:.6g}")


def _digital_bounds(
    digital: DigitalRecord, sample_time: Callable[[int], float], endpoint: float
) -> tuple[int, int]:
    """First index at or after the endpoint and last at or before it."""
    t0 = Fraction(str(digital.t0_s))
    dt = Fraction(str(digital.dt_s))
    tolerance = max(dt * _SAMPLE_TOLERANCE, Fraction(math.ulp(endpoint)) / 2)
    elapsed = Fraction(endpoint) - t0
    first = math.ceil((elapsed - tolerance) / dt)
    last = math.floor((elapsed + tolerance) / dt)

    # A listed time can be farther away than the tolerance after a long delay.
    # Include exact matches only, even if several samples round to that time.
    indices = range(digital.points)
    match = bisect_left(indices, endpoint, key=sample_time)
    if match < digital.points and sample_time(match) == endpoint:
        first = min(first, match)
        last = max(last, bisect_right(indices, endpoint, lo=match, key=sample_time) - 1)
    return first, last


def _digital_window(
    store: CaptureStore, args: WindowArgs, digital: DigitalRecord
) -> CaptureWindowResult:
    import numpy as np

    words = store.load(args.capture_id, "digital")
    sample_time = digital_time(digital.t0_s, digital.dt_s)
    start_first, held = _digital_bounds(digital, sample_time, args.start_s)
    stop_first, stop_last = _digital_bounds(digital, sample_time, args.stop_s)
    # Either endpoint can name a listed sample that rounds past the other end.
    first = max(0, min(start_first, stop_first))
    last = min(len(words) - 1, max(held, stop_last))
    window = DigitalWindow(lines=digital.lines.asked)
    result = CaptureWindowResult(
        capture_id=args.capture_id,
        channel="digital",
        mode="digital",
        points=max(0, last - first + 1),
        times_s=MISSING,
        volts=MISSING,
        buckets=MISSING,
        digital=window,
    )
    if held < 0 or stop_first >= len(words):
        span = f"{sample_time(0):.12g} s to {sample_time(len(words) - 1):.12g} s"
        if first >= len(words) or last < 0:
            result.notes.append(
                f"The window is outside the record ({span}). It contains no word or changes."
            )
            return result
        result.notes.append(f"Part of the window is outside the record ({span}).")

    # Between samples the held word precedes the window. At an exact start,
    # recover the comparison the first row of a slice would otherwise lose.
    start = max(0, min(first, held))
    mask = digital.lines.mask
    for offset, word, changed in digital_changes(words[start : last + 1], mask):
        index = start + offset
        if offset == 0 and start == first and start > 0:
            changed = word ^ (int(words[start - 1]) & mask)
        if changed:
            window.change_count += 1
        window.index.append(index)
        window.time_s.append(sample_time(index))
        window.word.append(f"0x{word:04x}")
        window.changed.append(f"0x{changed:04x}")
        if window.change_count == args.max_points:
            # Count the remaining edges in bulk, comparing to the last word shown.
            tail = words[index : last + 1]
            window.change_count += int(np.count_nonzero((tail[1:] ^ tail[:-1]) & mask))
            break
    if window.change_count > args.max_points:
        paths = store.digital_paths(args.capture_id, digital)
        window.path_on_beamfind = paths.changes or paths.samples
        result.notes.append(CHANGES_CUT.format(args.max_points))
    return result


def _window(store: CaptureStore, args: WindowArgs) -> CaptureWindowResult:
    with store.reader(args.capture_id) as record:
        if record.digital is not None:
            if args.channel == "digital":
                return _digital_window(store, args, record.digital)
            if re.fullmatch(r"D(?:[0-9]|1[0-5])", args.channel):
                lines = record.digital.lines.asked
                message = f'Use channel="digital" to read the saved lines ({", ".join(lines)}).'
                if args.channel not in lines:
                    message = f"{args.channel} was not saved. {message}"
                raise CaptureRefused(message)
        wf = _load_waveform(store, record, args.channel)
    channel = record.channels[args.channel]
    preamble = {key.upper(): value for key, value in channel.preamble.items()}
    t0 = Fraction(preamble["XZERO"])
    dt = Fraction(preamble["XINCR"])
    # Include exact times that can round to either returned float endpoint.
    minimum_tolerance = dt * _SAMPLE_TOLERANCE
    start_tolerance = max(minimum_tolerance, Fraction(math.ulp(args.start_s)) / 2)
    stop_tolerance = max(minimum_tolerance, Fraction(math.ulp(args.stop_s)) / 2)
    first = (Fraction(args.start_s) - start_tolerance - t0) / dt
    last = (Fraction(args.stop_s) + stop_tolerance - t0) / dt
    start = min(wf.codes.size, max(0, math.ceil(first)))
    stop = min(wf.codes.size, max(0, math.floor(last) + 1))
    points = stop - start
    # Neither mode shows them: one has nulls there, the other leaves them out.
    edge = {}
    if clipped := int(clipped_codes(wf)[start:stop].sum()):
        were = "1 point was" if clipped == 1 else f"{clipped} points were"
        note = (
            f"{were} at the edge of the scope's range."
            " The signal may go further than these numbers."
        )
        edge = {"clipped": clipped, "notes": [note]}
    if empty := int(empty_codes(wf)[start:stop].sum()):
        notes = edge.setdefault("notes", [])
        notes.append(f"The scope has nothing recorded for {empty} of these points.")

    time_places = _SAMPLE_TOLERANCE_DIGITS - math.floor(math.log10(wf.dt))

    def sample_time(index: int) -> float:
        exact = t0 + index * dt
        rounded = float(round(exact, time_places))
        # Keep the closest float when decimal rounding would prevent a read-back.
        tolerance = max(minimum_tolerance, Fraction(math.ulp(rounded)) / 2)
        if abs(Fraction(rounded) - exact) > tolerance:
            return float(exact)
        return rounded

    if points <= args.max_points:
        volts = wf.volts()[start:stop]
        valid = wf.valid[start:stop]
        result = CaptureWindowResult(
            capture_id=record.id,
            channel=args.channel,
            points=points,
            mode="raw",
            times_s=[sample_time(i) for i in range(start, stop)],
            volts=[
                _round_volts(value) if good else None
                for value, good in zip(volts, valid)
            ],
            **edge,
        )
        return _described(result, channel.settings, record)
    window = replace(
        wf,
        codes=wf.codes[start:stop],
        valid=wf.valid[start:stop],
        t0=float(t0 + start * dt),
    )
    extrema = preview(window, buckets=max(1, args.max_points // 2))
    result = CaptureWindowResult(
        capture_id=record.id,
        channel=args.channel,
        points=points,
        mode="buckets",
        buckets=WindowBuckets(
            min=[_round_volts(value) for value in extrema.min],
            max=[_round_volts(value) for value in extrema.max],
            min_times_s=[
                sample_time(start + i) if i is not None else None
                for i in extrema.min_index
            ],
            max_times_s=[
                sample_time(start + i) if i is not None else None
                for i in extrema.max_index
            ],
        ),
        **edge,
    )
    result._gaps = extrema.gaps
    return _described(result, channel.settings, record)


def _store(call: CallContext) -> CaptureStore:
    if call.app.capture_store is None:
        raise Refused("the capture store is unavailable")
    return call.app.capture_store


async def _capture_list(call: CallContext, args: ListArgs) -> CaptureListResult:
    try:
        records = await anyio.to_thread.run_sync(
            _store(call).list, limiter=call.app.capture_read_limiter
        )
    except CaptureRefused as error:
        raise Refused(str(error)) from error
    return CaptureListResult(captures=[_entry(record) for record in records])


async def _capture_info(call: CallContext, args: InfoArgs) -> CaptureInfoResult:
    try:
        return await anyio.to_thread.run_sync(
            partial(_info, _store(call), args.capture_id, preview=args.preview),
            limiter=call.app.capture_read_limiter,
        )
    except CaptureRefused as error:
        raise Refused(str(error)) from error


async def _capture_window(call: CallContext, args: WindowArgs) -> CaptureWindowResult:
    if args.stop_s < args.start_s:
        raise Refused("stop_s must be at or after start_s")
    try:
        return await anyio.to_thread.run_sync(
            _window, _store(call), args, limiter=call.app.capture_read_limiter
        )
    except CaptureRefused as error:
        raise Refused(str(error)) from error


def capture_tool_specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            name=name,
            title=title,
            description=description,
            input_model=input_model,
            output_model=output_model,
            effect=Effect.PASSIVE,
            read_only=True,
            always_load=False,
            handler=handler,
            unit=None,
            targets=lambda args: [],
        )
        for name, title, description, input_model, output_model, handler in (
            (
                "capture_list",
                "List saved scope captures",
                (
                    "Show up to 50 saved scope captures, newest first."
                    " Each entry gives the time, label, channels and sample counts."
                    ' The "digital" count covers all requested lines together.'
                ),
                ListArgs,
                CaptureListResult,
                _capture_list,
            ),
            (
                "capture_info",
                "Inspect a saved scope capture",
                (
                    "Show a saved scope capture's metadata and each analog channel's voltage"
                    " statistics. For the shape of the signal, preview=true adds the lowest"
                    " and highest volts in each of up to 100 equal parts of the record, null"
                    " where a part has no valid reading."
                    " If a channel isn't in volts, its entry says what its numbers are in."
                    " For digital records, show the requested lines' statistics, the first 16"
                    " changes and file paths on the machine running Beamfind."
                ),
                InfoArgs,
                CaptureInfoResult,
                _capture_info,
            ),
            (
                "capture_window",
                "Read part of a saved scope capture",
                (
                    "Read part of one channel from a saved scope capture."
                    " Give the time range in seconds relative to the trigger, including both endpoints."
                    " For analog channels, return sample times and volts up to max_points (at most 2,000)."
                    " If the scope showed the channel in amps, watts or an unknown quantity,"
                    " values replaces volts, and the result says which."
                    " Longer windows return min/max pairs and their times, with one"
                    " bucket per two points (at least one bucket)."
                    " Invalid readings are null."
                    ' Use channel="digital" for the state of the digital lines at start_s, then up to'
                    " max_points changes. If start_s falls between samples, the first row is the"
                    " sample before it. The first row counts as a change toward the limit only"
                    " if its changed mask is not 0x0000. Bit n is Dn. An unlisted line"
                    " always reads 0, whatever its level. If changes are left out, the result"
                    " gives a file path. digital.bin is not masked, so use only the bits of the"
                    " lines listed."
                ),
                WindowArgs,
                CaptureWindowResult,
                _capture_window,
            ),
        )
    ]
