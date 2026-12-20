"""The equipment class owns the tool surface and the write sequences."""

import pytest
from pydantic import ValidationError

from beamfind.arming import LevelRange
from beamfind.config import ConfigError
from beamfind.effects import Effect
from beamfind.generator.driver import GeneratorDriver
from beamfind.generator.levels import GENERATOR_LIMITS, Levels, resolve_limits
from beamfind.instruments.base import Driver, ToolError, check_driver, tool_effects
from beamfind.limits import FieldKind, LimitsError
from tests.generator.test_levels import ROW


class ExampleFamily(GeneratorDriver):
    """A concrete family for checks that must work without a connection."""

    model = "wave"
    models = (ROW,)
    vid = None
    catalog_file = "wave.json"
    family_label = "Example"
    checked_text = None
    untested_sentence = "Check the output."

    def _no_io(self, *args, **kwargs):
        raise AssertionError("unexpected instrument access")

    check_parsed = check_wire = live_predicates = check_limits = _no_io
    read_output = read_settings = read_limits = read_errors = _no_io
    check_setting = write_setting = set_load = set_vpp = _no_io
    setting_order = setting_matches = _no_io
    panel_locked = release_panel = power_on = _no_io
    enter_write = leave_write = external_inputs = _no_io
    send_on = send_off = output_entry = output_state = cannot_clear = _no_io

    def fixed_outputs(self):
        return {}

    def panel_stop(self):
        return "Switch off the generator."


def test_check_class_refuses_a_concrete_model(monkeypatch):
    assert not hasattr(GeneratorDriver, "model")
    check_driver(ExampleFamily)

    class ChangesPolicy(ExampleFamily):
        def begin_write(self, ctx, *, turning_off=False):
            return []

    with pytest.raises(TypeError, match="begin_write"):
        check_driver(ChangesPolicy)

    class Unchecked(ExampleFamily):
        check_wire = Driver.check_wire

    with pytest.raises(TypeError, match="check_wire"):
        check_driver(Unchecked)
    monkeypatch.setattr(GeneratorDriver, "model", "concrete", raising=False)
    with pytest.raises(TypeError, match="model"):
        check_driver(ExampleFamily)


@pytest.mark.anyio
async def test_tools_and_effects_are_declared_once(unit_config):
    expected = {
        "status": Effect.PASSIVE,
        "configure": Effect.CONFIGURE,
        "trigger": Effect.CONFIGURE,
        "arb_load": Effect.CONFIGURE,
        "arb_save": Effect.DESTRUCTIVE,
        "preview_output_on": Effect.PASSIVE,
        "output_on": Effect.ENERGIZE,
        "preview_set_live": Effect.PASSIVE,
        "set_live": Effect.ENERGIZE,
        "output_off": Effect.CONFIGURE,
        "limits_lower": Effect.CONFIGURE,
        "limits_raise": Effect.ENERGIZE,
    }
    assert tool_effects(GeneratorDriver) == tool_effects(ExampleFamily) == expected
    unit = unit_config(
        driver=ExampleFamily.model,
        name="wave",
        wiring={},
        limits={"CH1": {"high": 1, "low": -1, "load": "high_z"}},
    )
    tools = {
        s.name.removeprefix("wave_"): s for s in ExampleFamily(unit).tool_specs("wave")
    }
    assert set(tools) == expected.keys()
    assert {k for k, s in tools.items() if s.marked} == {
        "arb_save",
        "output_on",
        "set_live",
        "limits_raise",
    }
    assert {k for k, s in tools.items() if s.armable} == {"output_on", "set_live"}
    for name in ("trigger", "arb_load", "preview_set_live"):
        assert not tools[name].marked
    for name in expected.keys() - {"status", "configure", "output_off"}:
        spec = tools[name]
        if name in {"limits_lower", "limits_raise"}:
            required = (
                {"limits"} if name == "limits_lower" else {"before", "after", "change"}
            )
            with pytest.raises(ValidationError) as empty:
                spec.input_model()
            assert {e["loc"][0] for e in empty.value.errors()} == required
            continue
        with pytest.raises(ToolError, match="unavailable"):
            await spec.handler(None, spec.input_model())
    # Only a turn-off naming no channel of the model is refused, before any I/O.
    stop = tools["output_off"]
    with pytest.raises(ToolError, match="other") as refused:
        await stop.handler(None, stop.input_model(channels=["other"]))
    assert "bench_safe" in refused.value.next_step


def test_limits_model_parses_high_low_and_load(unit_config):
    model = GENERATOR_LIMITS
    assert {f.name: f.kind for f in model.fields} == {
        "high": FieldKind.CEILING,
        "low": FieldKind.FLOOR,
        "load": FieldKind.FIXED,
    }
    valid = {"high": 1, "low": -0.5, "load": "high_z"}

    def build(table, channel="CH1"):
        return ExampleFamily(
            unit_config(driver=ExampleFamily.model, limits={channel: table}, wiring={})
        )

    driver = build(valid)
    assert driver.policy("CH1") == valid
    assert not driver.limit_notices()
    [notice] = build(valid | {"low": "none"}).limit_notices()
    assert "CH1 −10 V to +1 V at High Z" in notice and "none" in notice
    assert driver.check_policy("CH2", driver.policy("CH1"))
    # The shared gates take the signed limits as a range at the declared load, a
    # "none" as the rated window.
    assert driver.ceilings("CH1") == LevelRange(high=1, low=-0.5)
    assert build(valid | {"low": "none"}).ceilings("CH1") == LevelRange(high=1, low=-10)
    with pytest.raises(LimitsError, match="CH2"):
        driver.resolve("CH2", driver.policy("CH1"))
    for key in valid:
        with pytest.raises(ConfigError, match=key):
            build({k: v for k, v in valid.items() if k != key})
    with pytest.raises(ConfigError, match="CH2"):
        build(valid, "CH2")
    with pytest.raises(LimitsError, match="high"):
        model.parse("CH1", valid | {"low": 2})
    for load in (0, 10001, "none", True):
        with pytest.raises(ConfigError, match="load"):
            build(valid | {"load": load})
    for high, low in (("none", 6), (-6, "none"), (6, -1), (1, -6)):
        policy = model.parse("CH1", {"high": high, "low": low, "load": 50})
        assert driver.check_policy("CH1", policy)
        with pytest.raises(ConfigError, match="high|low"):
            build(dict(policy))
    replacement = build({"high": -1, "low": -1, "load": 50})
    driver.replace_unit(replacement.unit)
    assert driver.signed_limits("CH1").limits == Levels(-1, -1)


def test_the_signed_resolver_gives_the_window_and_the_limits(unit_config):
    policy = {"low": "none", "high": 0.12345, "load": 1000}
    driver = ExampleFamily(
        unit_config(name="wave", driver="wave", limits={"CH1": policy}, wiring={})
    )
    bounds = driver.signed_limits("CH1")
    assert bounds.window == Levels(-9.523, 9.523)
    assert bounds.limits == Levels(-9.523, 0.12345)
    assert bounds.none == ("low",)
    after = {"CH1": policy | {"load": "high_z", "high": "none"}}
    assert resolve_limits(ROW, after["CH1"]).limits == Levels(-10, 10)
    assert driver._proposed_change(after) == (
        'wave CH1 −9.523 V to +0.12345 V at 1000 Ω ("none" uses the rated window for low)'
        ' → −10 V to +10 V at High Z ("none" uses the rated window for low and high)'
    )
    with pytest.raises(NotImplementedError, match="signed"):
        driver.resolve("CH1", driver.policy("CH1"))


def test_a_lower_that_loosens_or_changes_the_load_is_refused_naming_the_raise(
    unit_config,
):
    policy = {"low": -1, "high": 1, "load": "high_z"}
    driver = ExampleFamily(
        unit_config(name="wave", driver="wave", limits={"CH1": policy}, wiring={})
    )
    for fields in (
        {"high": 2},
        {"low": -2},
        {"low": "none"},
        {"high": "none"},
        {"load": 1000},
        {"load": 1000, "high": 0.5},
        {"high": 0.5, "low": -2},
    ):
        with pytest.raises(ToolError, match="wave_limits_raise"):
            driver._lower_policies({"CH1": fields})
    for fields in ({}, {"low": -1}, {"low": -1, "high": 0.5}, {"low": 2}):
        with pytest.raises(ToolError, match="tighten|high must"):
            driver._lower_policies({"CH1": fields})
    with pytest.raises(ToolError, match="CH2"):
        driver._lower_policies({"CH2": {"high": 0}})
    assert driver.policy("CH1") == policy
