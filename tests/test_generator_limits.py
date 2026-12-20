"""A generator's use of the shared limits and approval gates."""

import pytest

from beamfind.generator.levels import GENERATOR_LIMITS
from beamfind.limits import FieldKind, LimitField, LimitsError, LimitsModel, classify


def test_an_opted_in_fixed_field_changes_as_a_raise_and_others_still_refuse():
    model = LimitsModel(
        fields=(
            LimitField("basis", FieldKind.FIXED, change_is_raise=True),
            LimitField("load", FieldKind.FIXED),
            LimitField("high", FieldKind.CEILING),
        ),
        caps=frozenset(),
    )
    policy = {"basis": 1, "load": 2, "high": 3}

    def tables(**changes):
        return {"CH1": model.parse_complete("CH1", policy | changes)}

    assert classify(model, tables(), tables(basis=2)) == "raise"
    assert classify(model, tables(basis=2), tables()) == "raise"
    assert classify(model, tables(), tables()) == "unchanged"
    with pytest.raises(LimitsError, match="load.*fixed field"):
        classify(model, tables(), tables(basis=2, load=1))
    with pytest.raises(LimitsError, match="split"):
        classify(model, tables(), tables(basis=2, high=2))
    with pytest.raises(LimitsError, match="fixed"):
        LimitField("high", FieldKind.CEILING, change_is_raise=True)
    with pytest.raises(LimitsError, match="bool"):
        LimitField("basis", FieldKind.FIXED, change_is_raise="false")

    # The separate hand-edit comparison still says "changed by hand".
    assert GENERATOR_LIMITS.direction("load", "high_z", 1000.0) == "changed"
    before = {"high": 1.0, "low": -1.0, "load": "high_z"}
    after = before | {"load": 1000.0}
    assert classify(GENERATOR_LIMITS, {"CH1": before}, {"CH1": after}) == "raise"
