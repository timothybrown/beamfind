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


@pytest.mark.parametrize(
    ("dt", "rate", "span"),
    [
        (1e-9, 1_000_000_000, 3e-9),
        (7.12345678912345e-9, 140381282.515, 2.13703703674e-8),
    ],
)
def test_digital_rate_and_span_use_twelve_significant_digits(dt, rate, span):
    stats = summarize([0, 0, 0, 0], ["D0"], rows=1, dt=dt)
    assert stats.dt_s == dt
    assert stats.rate_hz == rate
    assert stats.span_s == span


def test_digital_levels_and_first_edges():
    # D8 moves on its own at index 1. D15 first rises at the trigger.
    stats = summarize([5, 261, 4, 0x8004, 5], ["D15", "D2", "D3", "D0"], rows=4)
    assert stats.points == 5
    assert (stats.span_s, stats.dt_s, stats.rate_hz) == (0.4, 0.1, 10)
    assert [line.line for line in stats.lines] == ["D15", "D2", "D3", "D0"]
    clock, high, low, data = stats.lines
    assert (high.transitions, high.fraction_high, high.first_edge) == (0, 1, None)
    assert (low.transitions, low.fraction_high, low.first_edge) == (0, 0, None)
    assert (clock.label, clock.transitions, clock.fraction_high) == ("clock", 2, 0.2)
    assert (clock.first_edge.time_s, clock.first_edge.direction) == (0, "rising")
    assert (data.label, data.transitions, data.fraction_high) == ("data", 2, 0.6)
    assert (data.first_edge.time_s, data.first_edge.direction) == (-0.1, "falling")
    assert [(c.index, c.time_s, c.word, c.changed) for c in stats.first_changes] == [
        (2, -0.1, "0x0004", "0x0001"),
        (3, 0.0, "0x8004", "0x8000"),
        (4, 0.1, "0x0005", "0x8001"),
    ]


def test_digital_summary_limits_changes_but_counts_all_edges():
    asked = [f"D{i}" for i in reversed(range(16))]
    stats = summarize([0, 0xFFFF] * 10, asked, rows=20)
    assert [line.line for line in stats.lines] == asked
    for line in stats.lines:
        assert line.transitions == 19
        assert line.fraction_high == 0.5
        assert line.first_edge.time_s == -0.2
        assert line.first_edge.direction == "rising"
    assert [c.index for c in stats.first_changes] == list(range(1, 17))
    assert all(c.changed == "0xffff" for c in stats.first_changes)
