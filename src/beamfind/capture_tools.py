"""Built-in tools for reading stored captures without accessing the instrument."""

import math
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from fractions import Fraction
from typing import Literal

import anyio.to_thread
from pydantic import BaseModel, Field, FiniteFloat

from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, ToolInput, ToolResult, ToolSpec
from beamfind.scope.captures import (
    CaptureChannel,
    CaptureRecord,
    CaptureRefused,
    CaptureStore,
)
from beamfind.scope.summary import ChannelSummary, Preview, channel_summary, preview
from beamfind.scope.waveform import Waveform, signed_rails, validity
from beamfind.workers import Refused

MAX_POINTS = 2_000
# Reserve space for MCP framing and labels. A point has two numbers, either a
# voltage and time or one half of a bucket's four values. Allow 25 characters
# per JSON float (sign, 17 digits, decimal point and signed exponent), plus a comma.
_DEFAULT_WINDOW_POINTS = (30_000 - 1_024) // (2 * 26)
# Keep a minimum tolerance even near zero, where the endpoint ULP is tiny.
_SAMPLE_TOLERANCE_DIGITS = 6
_SAMPLE_TOLERANCE = Fraction(1, 10**_SAMPLE_TOLERANCE_DIGITS)


class ListArgs(ToolInput):
    pass


class InfoArgs(ToolInput):
    capture_id: str


class WindowArgs(InfoArgs):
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


@dataclass(frozen=True)
class CaptureChannelInfo(CaptureChannel):
    summary: ChannelSummary
    preview: Preview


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
    warnings: list[str]
    job_id: str | None

    def summary(self) -> str:
        return f"{self.id}  {self.unit} ({self.model})  {self.label}  {', '.join(self.channels)}"


class WindowBuckets(BaseModel):
    min: list[float | None]
    max: list[float | None]
    min_times_s: list[float | None]
    max_times_s: list[float | None]


class CaptureWindowResult(ToolResult):
    capture_id: str
    channel: str
    points: int
    mode: Literal["raw", "buckets"]
    times_s: list[float] | None = None
    volts: list[float | None] | None = None
    buckets: WindowBuckets | None = None

    def summary(self) -> str:
        return f"{self.capture_id}  {self.channel}  {self.points} points ({self.mode})"


def _load_waveform(store: CaptureStore, record: CaptureRecord, name: str) -> Waveform:
    """Apply the saved Tek preamble, even if the scope is no longer on the bench."""
    import numpy as np

    from beamfind.instruments.tek_mso2000 import calibration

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


def _info(store: CaptureStore, capture_id: str) -> CaptureInfoResult:
    with store.reader(capture_id) as record:
        channels = {}
        for name, channel in record.channels.items():
            wf = _load_waveform(store, record, name)
            channels[name] = CaptureChannelInfo(
                **asdict(channel), summary=channel_summary(wf), preview=preview(wf)
            )
    return CaptureInfoResult(**(asdict(record) | {"channels": channels}))


def _round_volts(value: float | None) -> float | None:
    return None if value is None else float(f"{value:.6g}")


def _window(store: CaptureStore, args: WindowArgs) -> CaptureWindowResult:
    with store.reader(args.capture_id) as record:
        wf = _load_waveform(store, record, args.channel)
    preamble = {
        key.upper(): value
        for key, value in record.channels[args.channel].preamble.items()
    }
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
        return CaptureWindowResult(
            capture_id=record.id,
            channel=args.channel,
            points=points,
            mode="raw",
            times_s=[sample_time(i) for i in range(start, stop)],
            volts=[
                _round_volts(value) if good else None
                for value, good in zip(volts, valid)
            ],
        )
    window = replace(
        wf,
        codes=wf.codes[start:stop],
        valid=wf.valid[start:stop],
        t0=float(t0 + start * dt),
    )
    extrema = preview(window, buckets=max(1, args.max_points // 2))
    return CaptureWindowResult(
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
    )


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
            _info, _store(call), args.capture_id, limiter=call.app.capture_read_limiter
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
                ),
                ListArgs,
                CaptureListResult,
                _capture_list,
            ),
            (
                "capture_info",
                "Inspect a saved scope capture",
                (
                    "Show details and a preview of each channel in a saved scope capture."
                    " Includes the capture's metadata, voltage statistics and a 100-bucket"
                    " preview per channel. Preview indices count from zero in the full record."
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
                    " Return sample times and volts up to max_points (at most 2,000)."
                    " Longer windows return min/max pairs and their times, with one"
                    " bucket per two points (at least one bucket)."
                    " Invalid readings are null."
                ),
                WindowArgs,
                CaptureWindowResult,
                _capture_window,
            ),
        )
    ]
