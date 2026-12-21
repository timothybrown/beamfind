"""The limits frame: reading a lower and a raise into checked policies, and the
generator's refusals, which read as they did before the frame became shared
code."""

from types import SimpleNamespace

import pytest

from beamfind.generator.levels import GENERATOR_LIMITS
from beamfind.generator.limit_changes import yield_to_turn_off
from beamfind.instruments.base import ToolError
from tests.generator.test_generator_driver import ExampleFamily

POLICY = {"low": -1, "high": 1, "load": "high_z"}
LOOSENS = "To loosen a bound or change the load, use wave_limits_raise."
UNCHANGED = "Reduce high or increase low. Leave unchanged values out."
INCOMPLETE = "Give high, low and load for exactly CH1."

# Each lower and raise the generator refuses as it reads its tables: the policy
# in force, the reader, the tables given, and the refusal, as it reads today.
GENERATOR_REFUSALS = {
    "an unknown channel": (
        POLICY,
        "lower",
        {"CH2": {"high": 0}},
        "Unknown generator channels: CH2",
    ),
    "two unknown channels": (
        POLICY,
        "lower",
        {"CH1": {"high": 0.5}, "CH3": {"high": 0}, "CH2": {"high": 0}},
        "Unknown generator channels: CH2, CH3",
    ),
    "a field it lacks": (
        POLICY,
        "lower",
        {"CH1": {"volts": 1}},
        "CH1.volts: unknown limit field. Use wave_limits_raise for a raise.",
    ),
    "a mixed change": (
        POLICY,
        "lower",
        {"CH1": {"high": 0.5, "low": -2}},
        (
            "this change tightens CH1.high and loosens CH1.low, so split it into a"
            " lower and a raise. Use wave_limits_raise for a raise."
        ),
    ),
    "a loosened high": (POLICY, "lower", {"CH1": {"high": 2}}, LOOSENS),
    "a number to none": (POLICY, "lower", {"CH1": {"low": "none"}}, LOOSENS),
    "a load change": (POLICY, "lower", {"CH1": {"load": 1000}}, LOOSENS),
    "nothing given": (POLICY, "lower", {"CH1": {}}, UNCHANGED),
    "a value as it is": (POLICY, "lower", {"CH1": {"low": -1}}, UNCHANGED),
    "a value as it is beside a change": (
        POLICY,
        "lower",
        {"CH1": {"low": -1, "high": 0.5}},
        "For CH1, reduce high or increase low. Leave unchanged values out.",
    ),
    "crossed bounds": (
        POLICY,
        "lower",
        {"CH1": {"low": 2}},
        "CH1: high must be at least low",
    ),
    "a bound past the rating": (
        POLICY | {"low": "none"},
        "lower",
        {"CH1": {"low": -20}},
        "CH1 high and low must be within the rated window at this load",
    ),
    "a raise for another channel": (
        POLICY,
        "complete",
        {"CH2": POLICY},
        INCOMPLETE,
    ),
    "a raise for an extra channel": (
        POLICY,
        "complete",
        {"CH1": POLICY, "CH2": POLICY},
        INCOMPLETE,
    ),
    "a raise without the load": (
        POLICY,
        "complete",
        {"CH1": {"high": 1, "low": -1}},
        "CH1.load: field required",
    ),
}


def test_the_generators_refusal_texts_are_unchanged(unit_config):
    for case, (policy, reader, tables, refusal) in GENERATOR_REFUSALS.items():
        limits = {"CH1": policy}
        driver = ExampleFamily(
            unit_config(name="wave", driver="wave", limits=limits, wiring={})
        )
        read = {"lower": driver._lower_policies, "complete": driver._complete_policies}
        with pytest.raises(ToolError) as refused:
            read[reader](tables)
        error = refused.value
        assert (error.what, error.unit, error.next_step) == (refusal, None, None), case
        assert str(error) == refusal, case
        # Refused, nothing changed.
        assert dict(driver.policy("CH1")) == GENERATOR_LIMITS.parse("CH1", policy)

    # A turn-off waiting stops a limits change before its disk work.
    ctx = SimpleNamespace(turn_off_waiting=False, unit=SimpleNamespace(name="wave"))
    assert yield_to_turn_off(ctx) is None
    ctx.turn_off_waiting = True
    with pytest.raises(ToolError) as waited:
        yield_to_turn_off(ctx)
    assert (waited.value.what, waited.value.unit, waited.value.next_step) == (
        (
            "a turn-off was waiting, so the limits weren't changed and the bench"
            " file wasn't written"
        ),
        "wave",
        None,
    )
