"""A generator's use of the shared limits and approval gates."""

import pytest

from beamfind.app import App
from beamfind.config import BenchConfig
from beamfind.effects import Effect
from beamfind.generator.levels import GENERATOR_LIMITS
from beamfind.limits import FieldKind, LimitField, LimitsError, LimitsModel, classify
from beamfind.sim.tek_afg import SimTekAFG
from tests.conftest import FakeClock
from tests.test_server import REQUIRES, connected, new_session, running, text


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


@pytest.mark.anyio
async def test_a_generator_raise_is_never_armable(tmp_path, unit_config):
    limits = {"CH1": {"high": 1, "low": -1, "load": "high_z"}}
    unit = unit_config(driver="tek_afg", name="afg", limits=limits, wiring={})
    clock = FakeClock()
    app = App(
        BenchConfig(units={"afg": unit}, state_dir=tmp_path / "state"),
        simulate=True,
        sims={"afg": SimTekAFG(clock=clock.monotonic)},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        name = "afg_limits_raise"
        spec = app.registry.get(name)
        assert spec.effect is Effect.ENERGIZE and spec.marked and not spec.armable
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools[name].meta[REQUIRES] is True
        assert not (tools["afg_limits_lower"].meta or {}).get(REQUIRES)
        after = {"CH1": limits["CH1"] | {"high": 2}}
        status = await client.call_tool("afg_status", {"after": after})
        assert not status.is_error, text(status)
        args = {
            "before": limits,
            "after": after,
            "change": status.structured_content["change"],
        }
        result = await client.call_tool(
            "bench_armed_call", {"tool": name, "arguments": args}
        )
        assert result.is_error and f"{name} is never run under an arming grant" in text(
            result
        )
        arm = await client.call_tool(
            "bench_arm",
            {
                "envelope": {"afg": {"CH1": {"volts": 1, "amps": 0}}},
                "minutes": 1,
                "label": "test",
            },
        )
        assert arm.is_error and "armed with a signed range" in text(arm)
        assert app.arming.active(session.token) is None
        assert not app.journal.operations() and not app.limits_revision["afg"]
