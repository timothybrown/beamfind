"""Signed generator levels, independent of any instrument protocol."""

import unicodedata
from dataclasses import replace
from functools import partial

import pytest

from beamfind.generator.levels import (
    GeneratorModelRow,
    Levels,
    at_load,
    checked_text_problem,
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
    # Each individual value fits the rating. Their combination cannot.
    assert peaks(ROW, signal | {"load": 50, "offset": 5}, "high_z") is None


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
    signal = {"shape": "sine", "amplitude": 1.001, "unit": "Vpp", "load": "high_z"}
    positive = peaks(ROW, signal | {"offset": -0.25}, "high_z")
    negative = peaks(ROW, signal | {"offset": 0.25}, "high_z")
    assert positive == Levels(-0.7505, 0.2505)
    assert not contains(ROW, Levels(-1, 0.25), positive)
    assert not contains(ROW, Levels(-0.25, 1), negative)
    # A bound between ticks keeps exactly the precision the bench file gives.
    for bound in (0.1234, 0.1236):
        explicit = Levels(-bound, bound)
        assert contains(ROW, explicit, explicit)
        assert not contains(ROW, explicit, Levels(-bound - 0.00001, 0))
        assert not contains(ROW, explicit, Levels(0, bound + 0.00001))
        assert not contains(ROW, Levels(bound, 1), Levels(bound - 0.00001, 1))
        assert not contains(ROW, Levels(-1, -bound), Levels(-1, -bound + 0.00001))


def test_none_resolves_to_the_window_at_the_declared_load():
    def resolve(load, low="none"):
        return resolve_limits(ROW, {"high": "none", "low": low, "load": load})

    assert resolve("high_z").limits == Levels(-10, 10)
    assert resolve(50).limits == Levels(-5, 5)
    uneven = resolve(1000, -1)
    assert uneven.window == Levels(-9.523, 9.523)
    assert uneven.limits == Levels(-1, 9.523)
    assert resolve(1000).limits == uneven.window
    shown = {"low": -9.523, "high": 9.523, "load": 1000}
    assert resolve_limits(ROW, shown).limits == uneven.window
    with pytest.raises(LimitsError):
        resolve_limits(ROW, shown | {"high": 9.524})
    coarser = replace(ROW, resolution_v=0.002)
    policy = {"low": "none", "high": "none", "load": 1000}
    assert resolve_limits(coarser, policy).limits == Levels(-9.522, 9.522)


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
    assert shown(-0.1236, 1.0009, 50) == "CH1 −0.1236 V to +1.0009 V at 50 Ω"
    assert shown("none", "none", 1000).startswith("CH1 −9.523 V to +9.523 V at 1000 Ω")


def test_only_the_callers_text_is_checked_for_characters_normalization_changes():
    shown = ["Trigger Out (to scope CH3 through 10 µs of cable) is always live."]
    problem = partial(checked_text_problem, mismatch="Copy the lines.")
    # The server's own µ, copied exactly, passes; so do a hyphen for the minus
    # and a nonbreaking space, which fold.
    assert problem(shown, shown) is None
    assert problem(["CH1 -0.5\u00a0V"], ["CH1 −0.5 V"]) is None
    # A character of the caller's own that normalization would change is
    # refused, naming it, even beside a µ the server wrote.
    retyped = [shown[0].replace("µ", "μ").replace("10", "1０")]
    assert "０" in problem(retyped, shown)
    assert "³" in problem(["10³ Ω"], ["103 Ω"])
    assert problem(["CH1 −0.5 V"], ["CH1 −0.6 V"]) == "Copy the lines."


def test_a_server_line_that_normalization_changes_must_be_copied_exactly():
    problem = partial(checked_text_problem, mismatch="Copy the lines.")
    for expected in (["load 10³ Ω"], ["CH1 to scope CH3 through 10 µs of cable"]):
        # Copied exactly, it passes.
        assert problem(expected, expected) is None
        # Folded to the same normalized text, it would show another meaning:
        # 103 Ω for 10³ Ω. It is refused, as is any fold of such a line.
        folded = [unicodedata.normalize("NFKC", expected[0])]
        assert folded != expected and problem(folded, expected) == "Copy the lines."
        spaced = [expected[0].replace(" ", "\u00a0")]
        assert problem(spaced, expected) is not None
    # A line without such a character still folds a minus and a space.
    folds = problem(["CH1 -0.5\u00a0V", "load 10³ Ω"], ["CH1 −0.5 V", "load 10³ Ω"])
    assert folds is None
