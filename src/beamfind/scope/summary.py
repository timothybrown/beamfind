"""Statistics for saved logic levels and calibrated scope waveforms."""

from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING, Literal

from beamfind.scope.captures import DigitalRecord, digital_changes, digital_time
from beamfind.scope.waveform import Waveform, signed_rails

if TYPE_CHECKING:
    import numpy as np


@dataclass(frozen=True)
class DigitalEdge:
    time_s: float
    direction: Literal["rising", "falling"]


@dataclass(frozen=True)
class LineSummary:
    line: str
    label: str | None
    transitions: int
    fraction_high: float
    first_edge: DigitalEdge | None


@dataclass(frozen=True)
class DigitalChange:
    index: int
    time_s: float
    word: str
    changed: str


@dataclass(frozen=True)
class DigitalSummary:
    span_s: float
    t0_s: float
    dt_s: float
    rate_hz: float
    points: int
    lines: list[LineSummary]
    first_changes: list[DigitalChange]


def digital_summary(words: np.ndarray, digital: DigitalRecord) -> DigitalSummary:
    """Count each requested line's edges and high samples over the whole record."""
    import numpy as np

    sample_time = digital_time(digital.t0_s, digital.dt_s)
    lines = []
    for line in digital.lines.asked:
        high = (words & (1 << int(line[1:]))) != 0
        edges = high[1:] != high[:-1]
        transitions = int(np.count_nonzero(edges))
        first_edge = None
        if transitions:
            index = int(edges.argmax()) + 1
            first_edge = DigitalEdge(
                sample_time(index), "rising" if high[index] else "falling"
            )
        lines.append(
            LineSummary(
                line=line,
                label=digital.labels.get(line),
                transitions=transitions,
                fraction_high=np.count_nonzero(high) / len(words),
                first_edge=first_edge,
            )
        )
    changes = digital_changes(words, digital.lines.mask)
    return DigitalSummary(
        span_s=digital_time(0.0, digital.dt_s)(len(words) - 1),
        t0_s=digital.t0_s,
        dt_s=digital.dt_s,
        rate_hz=float(f"{1 / digital.dt_s:.12g}"),
        points=len(words),
        lines=lines,
        first_changes=[
            DigitalChange(
                index, sample_time(index), f"0x{word:04x}", f"0x{changed:04x}"
            )
            for index, word, changed in islice(changes, 1, 17)
        ],
    )


@dataclass(frozen=True)
class ChannelSummary:
    min: float | None
    max: float | None
    mean: float | None
    rms: float | None
    ac_rms: float | None
    pk_pk: float | None
    clipped: int
    sentinels: int
    points: int
    dt: float
    t0: float
    span_s: float
    volts_per_div: float | None
    offset_v: float | None
    position_div: float | None
    coupling: str | None
    probe_ratio: float | None
    bandwidth_limit: str | float | None
    filter_hz: float | None


@dataclass(frozen=True)
class Preview:
    """Extrema and their zero-based indices. An all-invalid bucket has nulls. ``gaps`` says
    whether a bucket has any sample that's invalid."""

    min: list[float | None]
    max: list[float | None]
    min_index: list[int | None]
    max_index: list[int | None]
    gaps: list[bool]


def empty_codes(wf: Waveform):
    """The points where the scope says that it has nothing."""
    import numpy as np

    settings = wf.provenance.get("settings", wf.provenance)
    return np.isin(wf.codes, list(settings.get("sentinel_codes", ())))


def clipped_codes(wf: Waveform):
    """Use the record's inclusive clipping thresholds, including saved rails."""
    low, high = wf.provenance.get("rails", signed_rails(wf.codes.itemsize))
    return ((wf.codes <= low) | (wf.codes >= high)) & ~empty_codes(wf)


def channel_summary(wf: Waveform) -> ChannelSummary:
    """Summarize valid readings across the record in volts and seconds."""
    import numpy as np

    at_rail = clipped_codes(wf)
    clipped = int(np.count_nonzero(at_rail))
    volts = wf.volts()[wf.valid & ~at_rail]
    points = wf.codes.size
    settings = wf.provenance.get("settings", wf.provenance)
    minimum = maximum = mean = rms = ac_rms = pk_pk = None
    if volts.size:
        minimum, maximum = float(volts.min()), float(volts.max())
        mean = float(volts.mean())
        rms = float(np.sqrt(np.mean(np.square(volts))))
        ac_rms = float(np.std(volts))
        pk_pk = maximum - minimum
    return ChannelSummary(
        min=minimum,
        max=maximum,
        mean=mean,
        rms=rms,
        ac_rms=ac_rms,
        pk_pk=pk_pk,
        clipped=clipped,
        sentinels=points - volts.size - clipped,
        points=points,
        dt=wf.dt,
        t0=wf.t0,
        span_s=max(0, points - 1) * wf.dt,
        volts_per_div=settings.get("volts_per_div"),
        offset_v=settings.get("offset_v"),
        position_div=settings.get("position_div"),
        coupling=settings.get("coupling"),
        probe_ratio=settings.get("probe_ratio"),
        bandwidth_limit=settings.get("bandwidth_limit"),
        filter_hz=wf.provenance.get("filter_hz", settings.get("filter_hz")),
    )


def preview(wf: Waveform, buckets: int = 100) -> Preview:
    """Bucket contiguous samples, keeping the first index at each tied extremum."""
    import numpy as np

    if type(buckets) is not int or buckets < 1:
        raise ValueError("preview buckets must be a positive integer")
    volts = wf.volts()
    valid = wf.valid & ~clipped_codes(wf)
    result = Preview(min=[], max=[], min_index=[], max_index=[], gaps=[])
    count = min(buckets, volts.size)
    for bucket in range(count):
        start = bucket * volts.size // count
        stop = (bucket + 1) * volts.size // count
        indices = start + np.flatnonzero(valid[start:stop])
        result.gaps.append(indices.size < stop - start)
        if indices.size:
            values = volts[indices]
            low = int(indices[values.argmin()])
            high = int(indices[values.argmax()])
            result.min.append(float(volts[low]))
            result.max.append(float(volts[high]))
            result.min_index.append(low)
            result.max_index.append(high)
        else:
            result.min.append(None)
            result.max.append(None)
            result.min_index.append(None)
            result.max_index.append(None)
    return result
