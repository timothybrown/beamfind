"""Statistics for digital records and calibrated waveforms."""

import math

import numpy as np
import pytest

from beamfind.scope.captures import (
    DigitalChanges,
    DigitalFiles,
    DigitalLines,
    DigitalRecord,
)
from beamfind.scope.summary import channel_summary, digital_summary, preview
from beamfind.scope.waveform import Waveform, signed_rails, validity


def waveform(codes, *, y_mult=0.5, y_off=0.0, y_zero=0.0, sentinels=(), **settings):
    codes = np.asarray(codes, dtype=np.int8)
    return Waveform(
        channel="CH1",
        codes=codes,
        t0=-0.5,
        dt=0.25,
        y_mult=y_mult,
        y_off=y_off,
        y_zero=y_zero,
        valid=validity(codes, rails=signed_rails(1), sentinel_codes=sentinels),
        provenance={"settings": settings, "filter_hz": 20e6},
    )


def test_summary_values_for_a_known_sine():
    # Four phases of a 2 V sine with a 1 V DC component, sampled twice.
    wf = waveform(
        [4, 8, 4, 0] * 2,
        y_off=4.0,
        y_zero=1.0,
        volts_per_div=1.0,
        offset_v=0.3,
        coupling="DC",
        probe_ratio=10.0,
        bandwidth_limit="20MHz",
    )
    stats = channel_summary(wf)
    assert (stats.min, stats.max, stats.mean, stats.pk_pk) == (-1.0, 3.0, 1.0, 4.0)
    assert stats.rms == pytest.approx(math.sqrt(3))
    assert stats.ac_rms == pytest.approx(math.sqrt(2))
    assert (stats.clipped, stats.sentinels, stats.points) == (0, 0, 8)
    assert (stats.dt, stats.t0, stats.span_s) == (0.25, -0.5, 1.75)
    assert (stats.volts_per_div, stats.offset_v, stats.coupling) == (1.0, 0.3, "DC")
    assert (stats.probe_ratio, stats.bandwidth_limit, stats.filter_hz) == (
        10.0,
        "20MHz",
        20e6,
    )


def test_clipped_and_sentinels_counted():
    stats = channel_summary(waveform([-128, 127, -127, 2, 4], sentinels=(-127,)))
    assert (stats.clipped, stats.sentinels, stats.points) == (2, 1, 5)
    assert (stats.min, stats.max, stats.mean) == (1.0, 2.0, 1.5)
    invalid = channel_summary(waveform([-128, -127], sentinels=(-127,)))
    assert (invalid.min, invalid.max, invalid.mean, invalid.rms) == (None,) * 4
    assert (invalid.ac_rms, invalid.pk_pk) == (None, None)


def test_preview_bucket_indices():
    wf = waveform([4, 6, 127, -4, 8, 0, 2])
    result = preview(wf, buckets=3)
    assert result.min == [2.0, -2.0, 0.0]
    assert result.max == [3.0, -2.0, 4.0]
    assert result.min_index == [0, 3, 5]
    assert result.max_index == [1, 3, 4]
    assert preview(wf).min_index == [0, 1, None, 3, 4, 5, 6]


def test_code_above_the_tek_rail_is_clipped():
    wf = Waveform(
        channel="CH1",
        codes=np.array([0x7F01], dtype=np.int16),
        t0=0,
        dt=1,
        y_mult=1,
        y_off=0,
        y_zero=0,
        valid=np.array([False]),
        provenance={"rails": [-32768, 0x7F00]},
    )
    stats = channel_summary(wf)
    assert (stats.clipped, stats.sentinels) == (1, 0)


def summarize(words, asked, rows, *, dt=0.1):
    digital = DigitalRecord(
        lines=DigitalLines(tuple(asked), tuple(f"D{i}" for i in range(16))),
        labels={"D0": "data", "D15": "clock"},
        thresholds_v={},
        t0_s=-0.3,
        dt_s=dt,
        points=len(words),
        record_length=len(words),
        trigger={},
        raw={},
        files=DigitalFiles("digital.bin", "digital-changes.csv"),
        changes=DigitalChanges("written", rows),
    )
    return digital_summary(np.asarray(words, dtype="<u2"), digital)


ALL_LINES = [f"D{i}" for i in reversed(range(16))]
# Per line, expect transitions, fraction high, and the first edge if any.
LOW = (0, 0, None)
HIGH = (0, 1, None)


@pytest.mark.parametrize(
    ("words", "asked", "rows", "timing", "levels", "changes"),
    [
        pytest.param(
            # D8 moves on its own at index 1. D15 first rises at the trigger.
            [5, 261, 4, 0x8004, 5],
            ["D15", "D2", "D3", "D0"],
            4,
            (0.1, 10, 0.4),
            [(2, 0.2, (0, "rising")), HIGH, LOW, (2, 0.6, (-0.1, "falling"))],
            [
                (2, -0.1, "0x0004", "0x0001"),
                (3, 0.0, "0x8004", "0x8000"),
                (4, 0.1, "0x0005", "0x8001"),
            ],
            id="steady-levels-and-first-edges",
        ),
        pytest.param(
            [0, 0xFFFF] * 10,
            ALL_LINES,
            20,
            (0.1, 10, 1.9),
            [(19, 0.5, (-0.2, "rising"))] * 16,
            [
                (i, (i - 3) / 10, "0xffff" if i % 2 else "0x0000", "0xffff")
                for i in range(1, 17)
            ],
            id="sixteen-lines-count-all-edges-show-first-sixteen",
        ),
        pytest.param(
            [0] * 4,
            ["D0"],
            1,
            (1e-9, 1_000_000_000, 3e-9),
            [LOW],
            [],
            id="one-gigasample-per-second",
        ),
        pytest.param(
            [0] * 4,
            ["D0"],
            1,
            (7.12345678912345e-9, 140381282.515, 2.13703703674e-8),
            [LOW],
            [],
            id="twelve-significant-digits",
        ),
    ],
)
def test_digital_summary(words, asked, rows, timing, levels, changes):
    dt, rate, span = timing
    stats = summarize(words, asked, rows, dt=dt)
    assert stats.points == len(words)
    assert (stats.dt_s, stats.rate_hz, stats.span_s) == (dt, rate, span)
    assert [line.line for line in stats.lines] == asked
    for line, expected in zip(stats.lines, levels, strict=True):
        assert line.label == {"D0": "data", "D15": "clock"}.get(line.line)
        edge = line.first_edge
        first = None if edge is None else (edge.time_s, edge.direction)
        assert (line.transitions, line.fraction_high, first) == expected, line.line
    assert [
        (c.index, c.time_s, c.word, c.changed) for c in stats.first_changes
    ] == changes
