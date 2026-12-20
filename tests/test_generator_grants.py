"""Arming a generator: a grant is a signed range at the declared load.

A supply's grant entry is the most volts and amps; a generator's is high and low in
volts at the load the bench file declares. A range grant covers only ranges inside
it, bounds included, with the timer check a supply's grant has.
"""

import pytest
from conftest import FakeClock

from beamfind.arming import NO_TIMER, Arming, LevelRange
from beamfind.config import ChannelLimit

RANGE = {"high": 1.0, "low": -0.25}


def test_a_range_grant_covers_only_values_inside_it():
    clock = FakeClock()
    arming = Arming(clock.monotonic)

    def covers(grant, high, low, timer_s=None, unit="afg"):
        values = {"CH1": LevelRange(high=high, low=low)}
        return arming.covers(grant.id, "t", unit, 1, values, timer_s=timer_s)

    # An uneven range: equal bounds and anything inside them are covered.
    grant = arming.grant(
        "t", "l", {"afg": {"CH1": LevelRange(**RANGE)}}, 10, {"afg": 1}
    )
    for high, low in ((1.0, -0.25), (0.5, 0.0), (1.0, 1.0), (-0.25, -0.25)):
        assert covers(grant, high, low) is None, (high, low)
    assert covers(grant, 1.0, -0.5) == "CH1 -0.5 V is below the grant's low of -0.25 V"
    assert covers(grant, 1.001, 0.0) == "CH1 1.001 V is above the grant's high of 1.0 V"
    assert "isn't a signed range" in covers_values(
        arming, grant, ChannelLimit(volts=1, amps=0)
    )
    bad = LevelRange.model_construct(high=0.0, low=0.5)
    assert "below its low" in covers_values(arming, grant, bad)
    nan = LevelRange.model_construct(high=float("nan"), low=0.0)
    assert "finite" in covers_values(arming, grant, nan)
    # An all-positive range covers nothing below its low.
    positive = arming.grant(
        "u", "l", {"afg": {"CH1": LevelRange(high=2.0, low=0.5)}}, 10, {"afg": 1}
    )
    assert (
        arming.covers(
            positive.id, "u", "afg", 1, {"CH1": LevelRange(high=1.5, low=0.5)}
        )
        is None
    )
    assert "below the grant's low" in arming.covers(
        positive.id, "u", "afg", 1, {"CH1": LevelRange(high=1.0, low=0.0)}
    )
    # The timer check is as a supply's: within the time left, never "none".
    clock.now += 60
    assert covers(grant, 1.0, 0.0, timer_s=540) is None
    assert "would outlive the grant" in covers(grant, 1.0, 0.0, timer_s=541)
    assert "never allowed under an arming grant" in covers(grant, 1.0, 0.0, NO_TIMER)
    # A strict range: finite, ordered, no other keys, never a bool.
    for wrong in (
        {"high": 0.0, "low": 1.0},
        {"high": float("inf"), "low": 0.0},
        {"high": True, "low": 0.0},
        {"high": 1.0, "low": 0.0, "load": "high_z"},
        {"high": "1", "low": 0.0},
    ):
        with pytest.raises(ValueError):
            LevelRange.model_validate(wrong)


def covers_values(arming, grant, value) -> str | None:
    return arming.covers(grant.id, "t", "afg", 1, {"CH1": value})
