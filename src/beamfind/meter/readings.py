"""One worker sequence for a single reading, settling wait or timed burst."""

from collections.abc import Callable
from decimal import Decimal
from statistics import fmean
from typing import TYPE_CHECKING

from beamfind.meter.types import (
    Display,
    MeterConfiguration,
    ReadArgs,
    Reading,
    ReadResult,
    Statistics,
)
from beamfind.transports.base import AmbiguousIO, DeviceGone, NotSent
from beamfind.workers import SequenceContext

if TYPE_CHECKING:
    from beamfind.meter.driver import MeterDriver


class ConfigurationChanged(Exception):
    """The sample could no longer be attributed to the starting configuration."""


def _statistics(readings: list[Reading]) -> dict[Display, Statistics]:
    values: dict[Display, list[float]] = {}
    for reading in readings:
        numbers = values.setdefault(reading.display, [])
        if reading.value is not None:
            numbers.append(reading.value)
    return {
        display: Statistics(
            count=len(numbers),
            minimum=min(numbers, default=None),
            maximum=max(numbers, default=None),
            mean=fmean(numbers) if numbers else None,
        )
        for display, numbers in values.items()
    }


def _steady(
    window: list[Reading], reading: Reading
) -> tuple[bool, float | None, str | None]:
    """Three consecutive primary readings spanning at most three counts.

    Compare in decimal so a difference of exactly three display counts passes.
    A missing sample breaks the run, as does any change of range.
    """
    if (
        reading.value is None
        or reading.range_code is None
        or reading.resolution is None
    ):
        window.clear()
        if reading.validity == "no_data":
            why = "there was no reading"
        elif reading.value is None:
            why = f"the meter reported {reading.validity}"
        elif reading.modifiers != 0:
            why = "measurement modifiers were active or unknown"
        else:
            why = "the resolution for this function, rate and range is unknown"
        return False, None, why
    if window and (
        reading.range_code != window[-1].range_code
        or reading.function != window[-1].function
        or reading.modifiers != window[-1].modifiers
        or reading.resolution != window[-1].resolution
    ):
        window.clear()
    window.append(reading)
    del window[:-3]
    tolerance = 3 * Decimal(str(reading.resolution))
    values = [Decimal(str(r.value)) for r in window]
    steady = len(values) == 3 and max(values) - min(values) <= tolerance
    return steady, float(tolerance), None


def take_readings(
    meter: MeterDriver,
    ctx: SequenceContext,
    args: ReadArgs,
    wall: Callable[[], float],
    read_sample: Callable[..., tuple[list[Reading], MeterConfiguration]] | None = None,
) -> ReadResult:
    """Keep complete samples, including overloads. Never retry ambiguous I/O.
    ``read_sample`` takes each one in place of the meter's own.

    The worker still recovers a poisoned descriptor when returning a partial
    result. Cancellation propagates to the worker exactly as for a single read.
    """
    read_sample = read_sample or meter.read_sample
    series = args.mode in ("burst", "settled")
    target = args.count if args.mode == "burst" else 1
    settled = False if args.mode == "settled" else None
    readings: list[Reading] = []
    window: list[Reading] = []
    samples = 0
    reason = tolerance = unjudgeable = None
    start = ctx.clock()
    reference = meter.remembered
    reserve = 0.0
    if series and ctx.remote_at_start == "held" and ctx.remote_hold() == "taken_back":
        reason = "The meter was taken back before the first sample."
    while reason is None:
        ctx.check_cancelled()
        if samples and (
            ctx.clock() - start >= args.timeout_s or ctx.remaining_s() < reserve
        ):
            reason = "Sampling time limit reached."
            if unjudgeable:
                reason += f" Settling could not be judged because {unjudgeable}."
            break
        try:
            began = ctx.clock()
            sample, reference = read_sample(
                ctx, reference, args.mode == "latest", samples + 1, wall
            )
        except ConfigurationChanged as change:
            reason = str(change)
            break
        except (AmbiguousIO, NotSent, DeviceGone) as error:
            if not readings:
                raise
            reason = f"The next sample could not be read ({error})."
            break
        samples += 1
        readings.extend(sample)
        meter.last_sample = sample
        if settled is not None:
            settled, tolerance, unjudgeable = _steady(window, sample[0])
            if settled:
                break
        elif samples == target:
            break
        # Leave room for another complete transaction and its checks inside
        # the hard deadline. Pace empty replies too, even on a silent display.
        if sample[0].validity == "no_data":
            meter.sleep(min(0.1, max(0, ctx.remaining_s())))
        reserve = ctx.clock() - began + 0.1

    elapsed = ctx.clock() - start
    if reason is None and any(r.validity == "no_data" for r in readings):
        reason = "No reading was available for at least one display."
    return ReadResult(
        mode=args.mode,
        partial=reason is not None,
        reason=reason,
        samples=samples,
        elapsed_s=elapsed,
        samples_per_s=samples / elapsed if elapsed else None,
        readings=readings,
        settled=settled if len(window) == 3 else None,
        tolerance=tolerance,
        statistics=_statistics(readings) if args.mode == "burst" else {},
    )
