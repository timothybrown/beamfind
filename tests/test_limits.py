from types import MappingProxyType

import pytest

from beamfind.limits import (
    NONE,
    ChannelPolicy,
    FieldKind,
    LimitField,
    LimitsError,
    LimitsModel,
    classify,
)

SUPPLY_LIKE = LimitsModel(
    fields=(
        LimitField("volts", FieldKind.CEILING, minimum=0),
        LimitField("amps", FieldKind.CEILING, minimum=0),
        LimitField("supply_volts_cap", FieldKind.CAP, needs_numeric=("volts",)),
        LimitField("supply_amps_cap", FieldKind.CAP, needs_numeric=("amps",)),
    ),
    caps=frozenset({"supply_volts_cap"}),
)


def check_levels(policy: ChannelPolicy) -> str | None:
    high, low = policy["high"], policy["low"]
    if isinstance(high, float) and isinstance(low, float) and high < low:
        return "high must be at least low"
    return None


TOY_GENERATOR = LimitsModel(
    fields=(
        LimitField("high", FieldKind.CEILING),
        LimitField("low", FieldKind.FLOOR),
        LimitField("load", FieldKind.FIXED, minimum=0, words=("high_z",)),
        LimitField("level_cap", FieldKind.CAP, needs_numeric=("high", "low")),
    ),
    caps=frozenset({"level_cap"}),
    cross_check=check_levels,
)


def test_policy_spellings():
    for value in (0, 5, 5.5):
        policy = SUPPLY_LIKE.parse("CH1", {"volts": value, "amps": 1})
        assert type(policy["volts"]) is float
        assert policy["volts"] == value
    assert SUPPLY_LIKE.parse("CH1", {"volts": "none", "amps": 1})["volts"] is NONE

    for value in ("None", "NONE", ""):
        with pytest.raises(LimitsError, match=r'^CH1\.volts: .*"none"'):
            SUPPLY_LIKE.parse("CH1", {"volts": value, "amps": 1})
    for value in (None, True, float("nan"), float("inf")):
        with pytest.raises(LimitsError, match=r"^CH1\.volts: "):
            SUPPLY_LIKE.parse("CH1", {"volts": value, "amps": 1})


def test_caps_are_strict_booleans():
    for value in (True, False):
        policy = SUPPLY_LIKE.parse(
            "CH1", {"volts": 5, "amps": 1, "supply_volts_cap": value}
        )
        assert policy["supply_volts_cap"] is value
    for value in (1, "yes", "true"):
        with pytest.raises(LimitsError, match=r"^CH1\.supply_volts_cap: "):
            SUPPLY_LIKE.parse("CH1", {"volts": 5, "amps": 1, "supply_volts_cap": value})


def test_missing_fields():
    for missing, table in (("volts", {"amps": 1}), ("amps", {"volts": 5})):
        with pytest.raises(LimitsError, match=rf"^CH1\.{missing}: "):
            SUPPLY_LIKE.parse("CH1", table)

    policy = SUPPLY_LIKE.parse("CH1", {"volts": 5, "amps": 1})
    assert isinstance(policy, MappingProxyType)
    assert policy == {"volts": 5.0, "amps": 1.0, "supply_volts_cap": False}
    assert "supply_amps_cap" not in policy
    with pytest.raises(LimitsError, match=r"^CH1\.supply_volts_cap: "):
        SUPPLY_LIKE.parse_complete("CH1", {"volts": 5, "amps": 1})
    assert SUPPLY_LIKE.parse_complete("CH1", dict(policy)) == policy
    for subset in ({}, {"volts": 5}, {"amps": 1}, {"supply_volts_cap": True}):
        partial = SUPPLY_LIKE.parse_partial("CH1", subset)
        assert isinstance(partial, dict)
        assert partial == subset


@pytest.mark.parametrize("key", ["volt", "supply_cap", "Volts"])
@pytest.mark.parametrize("parser", ["parse", "parse_partial", "parse_complete"])
def test_unknown_keys_refused(key, parser):
    parse = getattr(SUPPLY_LIKE, parser)
    with pytest.raises(LimitsError, match=rf"^CH1\.{key}: "):
        parse("CH1", {"volts": 5, "amps": 1, "supply_volts_cap": False, key: 1})


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("parser", ["parse", "parse_partial", "parse_complete"])
def test_cap_the_instrument_lacks_is_refused(value, parser):
    parse = getattr(SUPPLY_LIKE, parser)
    with pytest.raises(
        LimitsError, match=r"^CH1\.supply_amps_cap: .*this instrument has no such cap"
    ):
        parse(
            "CH1",
            {
                "volts": 5,
                "amps": 1,
                "supply_volts_cap": False,
                "supply_amps_cap": value,
            },
        )


def test_cap_needs_a_number():
    with pytest.raises(LimitsError, match=r"^CH1\.supply_volts_cap: .*volts"):
        SUPPLY_LIKE.parse("CH1", {"volts": "none", "amps": 1, "supply_volts_cap": True})
    with pytest.raises(LimitsError, match=r"^CH1\.level_cap: .*low"):
        TOY_GENERATOR.parse(
            "CH1", {"high": 1, "low": "none", "load": "high_z", "level_cap": True}
        )


def test_minimum():
    with pytest.raises(LimitsError, match=r"^CH1\.volts: "):
        SUPPLY_LIKE.parse("CH1", {"volts": -1, "amps": 1})
    policy = TOY_GENERATOR.parse("CH1", {"high": -1, "low": -5, "load": 50})
    assert policy["high"] == -1
    assert policy["low"] == -5


def test_cross_check():
    with pytest.raises(LimitsError, match="high must be at least low"):
        TOY_GENERATOR.parse("CH1", {"high": 1, "low": 2, "load": "high_z"})
    policy = TOY_GENERATOR.parse("CH1", {"high": "none", "low": 2, "load": "high_z"})
    assert policy["high"] is NONE
    assert policy["low"] == 2.0


def test_fixed_field_words():
    table = {"high": 1, "low": -1}
    high_z = TOY_GENERATOR.parse("CH1", table | {"load": "high_z"})
    fifty = TOY_GENERATOR.parse("CH1", table | {"load": 50})
    assert high_z["load"] == "high_z"
    assert type(fifty["load"]) is float
    assert fifty["load"] == 50.0
    for value in ("none", "High_Z", "highz", -50):
        with pytest.raises(LimitsError, match=r"^CH1\.load: "):
            TOY_GENERATOR.parse("CH1", table | {"load": value})
    assert TOY_GENERATOR.direction("load", "high_z", "high_z") == "same"
    assert TOY_GENERATOR.direction("load", 50, "high_z") == "changed"
    with pytest.raises(
        LimitsError,
        match=r"^CH1\.load: a fixed field changes only by adding the unit again or by a hand edit",
    ):
        classify(TOY_GENERATOR, {"CH1": fifty}, {"CH1": high_z})


def test_merge_checks_the_whole_channel():
    generator_policy = TOY_GENERATOR.parse("CH1", {"high": 1, "low": -1, "load": 50})
    with pytest.raises(LimitsError, match="high must be at least low"):
        TOY_GENERATOR.merge("CH1", generator_policy, {"high": -2})
    merged = TOY_GENERATOR.merge("CH1", generator_policy, {"high": 0})
    assert isinstance(merged, MappingProxyType)
    assert merged == dict(generator_policy) | {"high": 0.0}
    assert generator_policy["high"] == 1.0

    supply_policy = SUPPLY_LIKE.parse("CH1", {"volts": "none", "amps": 1})
    with pytest.raises(
        LimitsError, match=r"^CH1\.supply_volts_cap: a cap needs a number"
    ):
        SUPPLY_LIKE.merge("CH1", supply_policy, {"supply_volts_cap": True})


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (5, 3, "tighter"),
        (5, 7, "looser"),
        ("none", 5, "tighter"),
        (5, "none", "looser"),
        (30, "none", "looser"),
        ("none", "none", "same"),
        (5, 5.0, "same"),
    ],
)
def test_direction_ceiling(old, new, expected):
    assert SUPPLY_LIKE.direction("volts", old, new) == expected


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (-5, -2, "tighter"),
        (-2, -5, "looser"),
        ("none", -5, "tighter"),
        (-5, "none", "looser"),
    ],
)
def test_direction_floor(old, new, expected):
    assert TOY_GENERATOR.direction("low", old, new) == expected


def test_direction_cap():
    assert SUPPLY_LIKE.direction("supply_volts_cap", False, True) == "tighter"
    assert SUPPLY_LIKE.direction("supply_volts_cap", True, False) == "looser"


def test_classify():
    before = SUPPLY_LIKE.parse("CH1", {"volts": 5, "amps": 1})
    tighter = SUPPLY_LIKE.parse(
        "CH1", {"volts": 3, "amps": 0.5, "supply_volts_cap": True}
    )
    mixed = SUPPLY_LIKE.parse("CH1", {"volts": 3, "amps": 2})
    assert classify(SUPPLY_LIKE, {"CH1": before}, {"CH1": tighter}) == "lower"
    assert classify(SUPPLY_LIKE, {"CH1": tighter}, {"CH1": before}) == "raise"
    assert classify(SUPPLY_LIKE, {"CH1": before}, {"CH1": before}) == "unchanged"
    with pytest.raises(LimitsError, match="split it into a lower and a raise") as error:
        classify(SUPPLY_LIKE, {"CH1": before}, {"CH1": mixed})
    assert "CH1.volts" in str(error.value)
    assert "CH1.amps" in str(error.value)
