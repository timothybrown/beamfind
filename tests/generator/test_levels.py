"""Signed generator levels, independent of any instrument protocol."""

from dataclasses import replace

import pytest

from beamfind.generator.levels import (
    GeneratorModelRow,
    Levels,
    at_load,
    contains,
    format_range,
    moved_settings,
    peaks,
    resolve_limits,
)
from beamfind.limits import LimitsError

ROW = GeneratorModelRow(
    "Example",
    "Wave",
    None,
    False,
    frozenset(),
    channels=("CH1",),
    source_ohms=50,
    open_peak_v=10,
    load_range=(1, 10000),
    resolution_v=0.001,
)


@pytest.mark.parametrize(
    "shape,mode",
    [
        ("sine", "am"),
        ("square", "fm"),
        ("pulse", "pwm"),
        ("ramp", "sweep"),
        ("noise", None),
        ("edit", "burst"),
        ("sine", "noise_add"),
        ("dc", None),
    ],
)
def test_peak_model(shape, mode):
    signal = {
        "shape": shape,
        "amplitude": 1.5,
        "offset": -0.25,
        "load": "high_z",
        "unit": "Vpp",
    }
    if mode:
        signal[mode] = True
    expected = Levels(-0.25, -0.25) if shape == "dc" else Levels(-1, 0.5)
    assert peaks(ROW, signal, "high_z") == expected
    for key in ("unit", "shape", "amplitude", "offset", "load"):
        assert peaks(ROW, signal | {key: None}, "high_z") is None
    assert peaks(ROW, signal | {"unit": "Vrms"}, "high_z") is None
    assert peaks(ROW, signal | {"offset": float("nan")}, "high_z") is None
    assert peaks(ROW, signal | {"amplitude": float("inf")}, "high_z") is None


def test_load_conversion():
    assert at_load(ROW, 2, "high_z", 50) == 1
    assert at_load(ROW, -1, 50, "high_z") == -2
    assert at_load(ROW, 1, 50, 1000) == pytest.approx(2 * 1000 / 1050)
    assert at_load(replace(ROW, source_ohms=100), 3, "high_z", 50) == 1


def test_levels_compare_at_the_rows_resolution():
    row = replace(ROW, resolution_v=0.002)
    window = Levels(-0.3, 0.6)
    assert contains(row, window, window)
    assert contains(row, window, Levels(-0.1 - 0.2, 0.6008))
    assert not contains(row, window, Levels(-0.302, 0.6))
    assert not contains(row, window, Levels(-0.3, 0.602))
    assert not contains(row, window, None)
    before = {"offset": -0.3, "high": 0.6, "frequency": 50, "phase": None}
    after = {"offset": -0.302, "high": 0.6008, "frequency": 50.0001, "phase": 0}
    assert moved_settings(row, before, after) == {"offset", "frequency"}
    # The displayed window at a non-matching load is itself a valid limit.
    shown = {"low": -9.524, "high": 9.524, "load": 1000}
    assert resolve_limits(ROW, shown).limits == Levels(-9.524, 9.524)
    with pytest.raises(LimitsError):
        resolve_limits(ROW, shown | {"high": 9.525})


def test_none_resolves_to_the_window_at_the_declared_load():
    def resolve(load, low="none"):
        return resolve_limits(ROW, {"high": "none", "low": low, "load": load})

    assert resolve("high_z").limits == Levels(-10, 10)
    assert resolve(50).limits == Levels(-5, 5)
    uneven = resolve(1000, -1)
    assert uneven.window.high == pytest.approx(10 * 1000 / 1050)
    assert uneven.limits == Levels(-1, uneven.window.high)


def test_a_range_is_shown_signed_at_the_load():
    def shown(low, high, load):
        bounds = resolve_limits(ROW, {"high": high, "low": low, "load": load})
        return format_range(ROW, "CH1", bounds.limits, load, none=bounds.none)

    assert shown(-1, 1, "high_z") == "CH1 −1 V to +1 V at High Z"
    assert shown(-0.25, 1, 50) == "CH1 −0.25 V to +1 V at 50 Ω"
    full = shown("none", "none", 50)
    assert full.startswith("CH1 −5 V to +5 V at 50 Ω")
    assert "none" in full and "window" in full
    assert "high" in shown(-1, "none", "high_z")
