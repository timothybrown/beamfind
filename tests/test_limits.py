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


@pytest.mark.parametrize("kind", list(FieldKind))
def test_limit_field_coerces_kind(kind):
    assert LimitField("field", kind.value).kind is kind


def test_limit_field_refuses_unknown_kind():
    with pytest.raises(LimitsError, match=r"^load: unknown field kind"):
        LimitField("load", "fixd")


def test_limit_model_refuses_duplicate_field_names():
    fields = (
        LimitField("volts", FieldKind.CEILING),
        LimitField("volts", FieldKind.FLOOR),
    )
    with pytest.raises(LimitsError, match=r"^volts: duplicate limit field"):
        LimitsModel(fields, frozenset())


@pytest.mark.parametrize("cap", ["missing_cap", "volts"])
def test_limit_model_requires_declared_cap_fields(cap):
    with pytest.raises(
        LimitsError, match=rf"^{cap}: caps must name a declared cap field"
    ):
        LimitsModel((LimitField("volts", FieldKind.CEILING),), frozenset({cap}))


def test_limit_model_requires_declared_numeric_dependencies():
    field = LimitField("level_cap", FieldKind.CAP, needs_numeric=("level",))
    with pytest.raises(
        LimitsError, match=r"^level_cap: needs_numeric names undeclared field 'level'"
    ):
        LimitsModel((field,), frozenset({"level_cap"}))


def test_limit_field_refuses_numeric_dependencies_on_non_cap():
    with pytest.raises(
        LimitsError, match=r"^volts: needs_numeric is only for cap fields"
    ):
        LimitField("volts", FieldKind.CEILING, needs_numeric=("amps",))


def test_limit_field_refuses_words_on_non_fixed():
    with pytest.raises(LimitsError, match=r"^volts: words are only for fixed fields"):
        LimitField("volts", FieldKind.CEILING, words=("high_z",))


def test_limit_field_refuses_none_in_words():
    with pytest.raises(LimitsError, match=r'^load: "none" is reserved'):
        LimitField("load", FieldKind.FIXED, words=("high_z", "none"))


@pytest.mark.parametrize(
    "words",
    [
        pytest.param("high_z", id="string"),
        pytest.param(["high_z"], id="list"),
        pytest.param(("high_z", ""), id="empty-item"),
        pytest.param(("high_z", 50), id="non-string-item"),
    ],
)
def test_limit_field_requires_words_tuple_of_nonempty_strings(words):
    with pytest.raises(
        LimitsError, match=r"^load: words must be a tuple of non-empty strings$"
    ):
        LimitField("load", FieldKind.FIXED, words=words)


@pytest.mark.parametrize(
    "needs_numeric",
    [
        pytest.param("volts", id="string"),
        pytest.param(["volts"], id="list"),
        pytest.param(("volts", ""), id="empty-item"),
        pytest.param(("volts", 1), id="non-string-item"),
    ],
)
def test_limit_field_requires_needs_numeric_tuple_of_nonempty_strings(needs_numeric):
    with pytest.raises(
        LimitsError,
        match=r"^supply_volts_cap: needs_numeric must be a tuple of non-empty strings$",
    ):
        LimitField("supply_volts_cap", FieldKind.CAP, needs_numeric=needs_numeric)


def test_policy_spellings():
    for value in (0, 5, 5.5, 2**53 + 2):
        policy = SUPPLY_LIKE.parse("CH1", {"volts": value, "amps": 1})
        assert type(policy["volts"]) is float
        assert policy["volts"] == value
    assert SUPPLY_LIKE.parse("CH1", {"volts": "none", "amps": 1})["volts"] is NONE

    for value in ("None", "NONE", "", " none", "none "):
        with pytest.raises(LimitsError, match=r'^CH1\.volts: .*"none"'):
            SUPPLY_LIKE.parse("CH1", {"volts": value, "amps": 1})
    for value in (None, True, float("nan"), float("inf")):
        with pytest.raises(LimitsError, match=r"^CH1\.volts: "):
            SUPPLY_LIKE.parse("CH1", {"volts": value, "amps": 1})


def test_policy_refuses_an_integer_that_overflows_float():
    with pytest.raises(LimitsError, match=r"^CH1\.volts: expected a finite number$"):
        SUPPLY_LIKE.parse("CH1", {"volts": 10**400, "amps": 1})


def test_partial_ceiling_raise_is_not_hidden_by_amp_tightening():
    before = SUPPLY_LIKE.parse("CH1", {"volts": 2**53, "amps": 5})
    assert before["volts"] == 2**53
    with pytest.raises(LimitsError, match=r"^CH1\.volts: .*exact"):
        SUPPLY_LIKE.parse_partial("CH1", {"volts": 2**53 + 1, "amps": 4})


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("high", 2**53, 2**53 + 1),
        ("low", -(2**53), -(2**53) - 1),
        ("load", 2**53, 2**53 + 1),
    ],
)
def test_complete_policies_do_not_hide_inexact_integer_changes(field, old, new):
    table = {"high": 1, "low": -1, "load": 50, "level_cap": False}
    before = TOY_GENERATOR.parse_complete("CH1", table | {field: old})
    assert before[field] == old
    with pytest.raises(LimitsError, match=rf"^CH1\.{field}: .*exact"):
        TOY_GENERATOR.parse_complete("CH1", table | {field: new})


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
    assert policy["supply_volts_cap"] is False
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
    table = {"high": 1, "low": -1, "load": "high_z", "level_cap": True}
    for field in ("low", "high"):
        with pytest.raises(LimitsError, match=rf"^CH1\.level_cap: .*{field}"):
            TOY_GENERATOR.parse("CH1", table | {field: "none"})


def test_minimum():
    with pytest.raises(LimitsError, match=r"^CH1\.volts: "):
        SUPPLY_LIKE.parse("CH1", {"volts": -1, "amps": 1})
    policy = TOY_GENERATOR.parse("CH1", {"high": -1, "low": -5, "load": 50})
    assert policy["high"] == -1
    assert policy["low"] == -5


def test_cross_check():
    with pytest.raises(LimitsError, match=r"^CH1: high must be at least low$"):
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
    assert TOY_GENERATOR.direction("load", fifty["load"], "high_z") == "changed"
    with pytest.raises(
        LimitsError,
        match=r"^CH1\.load: a fixed field changes only by adding the instrument again or by a hand edit",
    ):
        classify(TOY_GENERATOR, {"CH1": fifty}, {"CH1": high_z})


def test_fixed_field_error_quotes_the_allowed_word():
    with pytest.raises(
        LimitsError, match=r'^CH1\.load: expected a number or "high_z"$'
    ):
        TOY_GENERATOR.parse("CH1", {"high": 1, "low": -1, "load": "High_Z"})


def test_merge_checks_the_whole_channel():
    generator_policy = TOY_GENERATOR.parse("CH1", {"high": 1, "low": -1, "load": 50})
    with pytest.raises(LimitsError, match=r"^CH1: high must be at least low$"):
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
    before = SUPPLY_LIKE.parse_partial("CH1", {"volts": old})
    after = SUPPLY_LIKE.parse_partial("CH1", {"volts": new})
    assert SUPPLY_LIKE.direction("volts", before["volts"], after["volts"]) == expected


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (-5.0, -2.0, "tighter"),
        (-2.0, -5.0, "looser"),
        ("none", -5.0, "tighter"),
        (-5.0, "none", "looser"),
    ],
)
def test_direction_floor(old, new, expected):
    assert TOY_GENERATOR.direction("low", old, new) == expected


def test_direction_cap():
    assert SUPPLY_LIKE.direction("supply_volts_cap", False, True) == "tighter"
    assert SUPPLY_LIKE.direction("supply_volts_cap", True, False) == "looser"


def test_direction_refuses_unknown_field():
    with pytest.raises(LimitsError, match=r"^volt: unknown limit field$"):
        SUPPLY_LIKE.direction("volt", 5, 3)


def test_direction_refuses_unexpected_bound_spelling():
    with pytest.raises(LimitsError, match=r'^volts: expected a number or "none"$'):
        SUPPLY_LIKE.direction("volts", 5.0, "None")


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("high", True, 1.0),
        ("low", -5.0, -5),
        ("high", NONE, "None"),
        ("low", float("nan"), NONE),
        ("high", float("inf"), float("inf")),
        ("load", "open", "open"),
        ("load", "high_z", True),
        ("level_cap", 1.0, True),
        ("level_cap", True, 1.0),
    ],
)
def test_direction_validates_operands_before_comparing(field, old, new):
    with pytest.raises(LimitsError, match=rf"^{field}: "):
        TOY_GENERATOR.direction(field, old, new)


def test_direction_refuses_unknown_kind():
    field = LimitField("volts", FieldKind.CEILING)
    model = LimitsModel((field,), frozenset())
    object.__setattr__(field, "kind", "unexpected")
    with pytest.raises(LimitsError, match=r"^volts: unknown field kind"):
        model.direction("volts", 5, 3)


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


def test_classify_refuses_float_in_place_of_enabled_cap():
    before = SUPPLY_LIKE.parse("CH1", {"volts": 5, "amps": 1, "supply_volts_cap": True})
    after = MappingProxyType({**before, "volts": 4.0, "supply_volts_cap": 1.0})
    with pytest.raises(LimitsError, match=r"^CH1\.supply_volts_cap: "):
        classify(SUPPLY_LIKE, {"CH1": before}, {"CH1": after})


def test_classify_refuses_a_required_field_missing_on_both_sides():
    before = MappingProxyType({"volts": 5.0, "supply_volts_cap": False})
    after = MappingProxyType({"volts": 4.0, "supply_volts_cap": False})
    with pytest.raises(LimitsError, match=r"^CH1\.amps: "):
        classify(SUPPLY_LIKE, {"CH1": before}, {"CH1": after})


@pytest.mark.parametrize("field", ["voltage", "supply_amps_cap"])
def test_classify_refuses_extra_fields_present_on_both_sides(field):
    policy = SUPPLY_LIKE.parse("CH1", {"volts": 5, "amps": 1})
    extra = MappingProxyType({**policy, field: False})
    with pytest.raises(LimitsError, match=rf"^CH1\.{field}: "):
        classify(SUPPLY_LIKE, {"CH1": extra}, {"CH1": extra})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("high", "None"),
        ("high", True),
        ("low", float("nan")),
        ("load", 50),
        ("load", "none"),
    ],
)
def test_classify_refuses_malformed_policy_values_on_either_side(field, value):
    valid = TOY_GENERATOR.parse("CH1", {"high": "none", "low": -1, "load": 50})
    invalid = MappingProxyType({**valid, field: value})
    for before, after in ((valid, invalid), (invalid, valid)):
        with pytest.raises(LimitsError, match=rf"^CH1\.{field}: "):
            classify(TOY_GENERATOR, {"CH1": before}, {"CH1": after})


def test_classify_refuses_mixed_directions_across_channels():
    before = {
        channel: SUPPLY_LIKE.parse(channel, {"volts": 5, "amps": 1})
        for channel in ("CH1", "CH2")
    }
    after = {
        "CH1": SUPPLY_LIKE.parse("CH1", {"volts": 3, "amps": 1}),
        "CH2": SUPPLY_LIKE.parse("CH2", {"volts": 5, "amps": 2}),
    }
    with pytest.raises(LimitsError, match="split it into a lower and a raise") as error:
        classify(SUPPLY_LIKE, before, after)
    assert "CH1.volts" in str(error.value)
    assert "CH2.amps" in str(error.value)


def test_classify_refuses_mismatched_channel_sets():
    policy = SUPPLY_LIKE.parse("CH1", {"volts": 5, "amps": 1})
    with pytest.raises(
        LimitsError, match=r"^CH1, CH2: before and after must name the same channels$"
    ):
        classify(SUPPLY_LIKE, {"CH1": policy}, {"CH2": policy})


@pytest.mark.parametrize("missing_from", ["before", "after"])
def test_classify_refuses_mismatched_field_sets(missing_from):
    policy = SUPPLY_LIKE.parse("CH1", {"volts": 5, "amps": 1})
    tables = {"before": {"CH1": policy}, "after": {"CH1": policy}}
    tables[missing_from]["CH1"] = {"volts": 5.0}
    with pytest.raises(
        LimitsError,
        match=r"^CH1\.amps, CH1\.supply_volts_cap: before and after must name the same fields$",
    ):
        classify(SUPPLY_LIKE, tables["before"], tables["after"])
