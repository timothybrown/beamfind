"""The equipment class owns the tool surface and the write sequences."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from beamfind.arming import LevelRange
from beamfind.config import ConfigError
from beamfind.effects import Effect
from beamfind.generator.driver import GeneratorDriver
from beamfind.generator.levels import GENERATOR_LIMITS, Levels, resolve_limits
from beamfind.generator.live import TimerBook, approval_notes, describe
from beamfind.generator.types import ChannelStatus, OutputOnArgs
from beamfind.instruments.base import Driver, ToolError, check_driver, tool_effects
from beamfind.limits import FieldKind, LimitsError
from beamfind.transports.open import Usbtmc
from beamfind.workers import Authority, Refused
from tests.conftest import FakeClock
from tests.generator.test_levels import ROW


class ExampleFamily(GeneratorDriver):
    """A concrete family for checks that must work without a connection."""

    model = "wave"
    reached_by = (Usbtmc(),)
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
    send_on = send_off = output_entry = output_state = _no_io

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
    for hook, wanted in (
        (GeneratorDriver.send_off, "must implement send_off"),
        (lambda self, ctx: None, "send_off must take"),
    ):
        with pytest.raises(TypeError, match=wanted):
            check_driver(type("Changed", (ExampleFamily,), {"send_off": hook}))
    # The limits are judged before it's known which of them it is.
    weaker = replace(ROW, idn_model="Weaker", open_peak_v=ROW.open_peak_v / 2)
    with pytest.raises(TypeError, match="share their ratings"):
        check_driver(type("Two", (ExampleFamily,), {"models": (ROW, weaker)}))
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
        required = {
            "limits_lower": {"limits"},
            "limits_raise": {"before", "after", "change"},
            "output_on": {"channels", "envelope", "timer_s", "expect", "notes"},
            "set_live": {"channel", "change", "before", "envelope", "notes"},
            "preview_set_live": {"change"},
        }.get(name)
        if name in {"trigger", "preview_output_on"}:
            continue
        if required is not None:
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
    assert "bench_safe" in refused.value.__notes__[-1]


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
    assert driver.resolve("CH1", driver.policy("CH1")) == LevelRange(
        high=0.12345, low=-9.523
    )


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
        with pytest.raises(ToolError, match="[Rr]educe high or increase low|high must"):
            driver._lower_policies({"CH1": fields})
    with pytest.raises(ToolError, match="CH2"):
        driver._lower_policies({"CH2": {"high": 0}})
    assert driver.policy("CH1") == policy


# Turning on: the class writes the approval text and commits the envelope.

SIGNAL = {
    "shape": "sine",
    "frequency": 1000.0,
    "amplitude": 1.0,
    "offset": 0.0,
    "load": "high_z",
    "unit": "Vpp",
}
TIMER_LINE = (
    "Beamfind starts the {} timer before {}. At the deadline it tries to turn CH1"
    " off, even after panel changes. This needs Beamfind running, the computer"
    " awake and USB connected. CH1 can stay on past the deadline."
)
ENVELOPE_LINE = (
    "Within CH1 {}, levels, frequency, shape and modulation may change without asking."
)


def _off_status(output="off"):
    return ChannelStatus(
        output=output,
        output_reason=None,
        external_inputs={"am": False},
        declared_load="high_z",
        nominal_peaks=Levels(-0.5, 0.5),
        peaks=Levels(-0.5, 0.5),
        peaks_reason=None,
        limits="CH1 −1 V to +1 V at High Z",
        instrument_limits={},
        settings=dict(SIGNAL),
    )


class OnFamily(ExampleFamily):
    """A family whose one channel reads off until ON is sent, recording each step
    of a turn-on in order."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = []
        self.output = "off"
        # The class's own reads, replaced on this instance only.
        self._channel = lambda ctx, channel: _off_status(self.output)
        self.display_basis = lambda ctx, channel, current: current
        self._record = lambda ctx, outputs, whole=False: self.events.append(
            ("record", outputs)
        )

    def enter_write(self, ctx, turning_off):
        pass

    def leave_write(self, ctx):
        pass

    def read_errors(self, ctx, expected):
        return []

    def send_on(self, ctx, channel):
        self.events.append(("on", channel, ctx.op_id))
        self.output = "on"

    def read_output(self, ctx, channel):
        self.events.append(("read", channel))
        return self.output

    def fixed_outputs(self):
        return {"TRIGGER_OUT": "Trigger Out (to scope CH3) is always live"}


class TurnOnContext:
    """Just what a turn-on's sequence uses of the worker's context."""

    def __init__(self, events):
        self.events = events
        self.op_id = None
        self.safe_epoch = 0
        self.commits = []
        self.outcome = None
        self.notes = []
        self.authority = Authority("token", "label", "prompt")
        self.unit = SimpleNamespace(
            identity=SimpleNamespace(serial="1234567"),
            generation=1,
            safe_epoch=0,
            rewired=0,
            turned_on_by={},
        )

    transport = SimpleNamespace(poisoned=False)

    def report_writes_on_error(self):
        return nullcontext()

    def framing(self):
        return nullcontext()

    def cleanup(self):
        return nullcontext()

    def skip_error_collection(self):
        pass

    def check_cancelled(self):
        pass

    def commit(self, effect, detail, values, *, timer_s=None):
        self.events.append(("commit", effect))
        self.commits.append((effect, detail, values, timer_s))
        self.op_id = "op-1"
        return self.op_id

    def set_outcome(self, status, detail=None):
        self.outcome = status

    def note(self, text):
        self.notes.append(text)


def _on_family(unit_config, tmp_path, family=OnFamily, channels=("CH1",)):
    unit = unit_config(
        driver=ExampleFamily.model,
        name="wave",
        wiring={"TRIGGER_OUT": "scope CH3"},
        limits={ch: {"high": 1, "low": -1, "load": "high_z"} for ch in channels},
    )
    driver = family(unit)
    clock = FakeClock()
    driver.timer = TimerBook(
        "wave", "1234567", channels, tmp_path, clock=clock.monotonic, wall=clock.wall
    )
    return driver, clock


def _on_args(envelope=(-0.5, 0.55), timer_s=600, channels=("CH1",)):
    low, high = envelope
    shown = describe(ROW, SIGNAL, Levels(-0.5, 0.5), "high_z")
    return OutputOnArgs(
        channels=list(channels),
        envelope={ch: LevelRange(high=high, low=low) for ch in channels},
        timer_s=timer_s,
        expect=dict.fromkeys(channels, shown),
        notes=approval_notes(
            ROW,
            dict.fromkeys(channels, Levels(low, high)),
            dict.fromkeys(channels, "high_z"),
            timer_s,
            ["Trigger Out (to scope CH3) is always live"],
        ),
    )


def test_turn_on_and_set_live_are_marked_and_armable(unit_config):
    unit = unit_config(
        driver=ExampleFamily.model,
        name="wave",
        wiring={},
        limits={"CH1": {"high": 1, "low": -1, "load": "high_z"}},
    )
    tools = {s.name: s for s in ExampleFamily(unit).tool_specs("wave")}
    for name in ("wave_output_on", "wave_set_live"):
        spec = tools[name]
        assert spec.effect is Effect.ENERGIZE and spec.marked and spec.armable
    for name in ("wave_preview_output_on", "wave_preview_set_live", "wave_trigger"):
        spec = tools[name]
        assert not spec.marked and not spec.armable
    assert tools["wave_output_on"].description.startswith(
        "Beamfind can turn on one or more generator outputs and set or remove the automatic shutoff timer."
    )
    assert tools["wave_set_live"].description.startswith(
        "Change the generator's signal while its output is on and set or remove its shutoff timer if the user asks for that."
    )
    for name in ("output_on", "set_live", "preview_output_on", "preview_set_live"):
        assert "unit" not in tools[f"wave_{name}"].description
    assert "unit" not in tools["wave_trigger"].description


def test_turn_on_notes_are_written_by_the_server():
    live = ["Trigger Out (to scope CH3) is always live"]
    for envelope, timer_s, timer, shown in (
        (Levels(-0.5, 0.5), 600, "600 s", "−0.5 V to +0.5 V at High Z"),
        (Levels(-0.25, 1.0), 90.5, "90.5 s", "−0.25 V to +1 V at High Z"),
        (Levels(0.1, 1.0), "none", None, "+0.1 V to +1 V at High Z"),
    ):
        notes = approval_notes(ROW, {"CH1": envelope}, {"CH1": "high_z"}, timer_s, live)
        first = (
            "Beamfind won't turn CH1 off by itself."
            if timer is None
            else TIMER_LINE.format(timer, "turning CH1 on")
        )
        assert notes == [
            first,
            ENVELOPE_LINE.format(shown),
            "Trigger Out (to scope CH3) is always live.",
        ]
    change = approval_notes(
        ROW, {"CH1": Levels(-0.5, 0.5)}, {"CH1": "high_z"}, 60, [], change=True
    )
    assert change[0] == TIMER_LINE.format("60 s", "changing CH1")


@pytest.mark.anyio
async def test_commit_values_are_the_signed_envelope(unit_config, tmp_path):
    driver, _ = _on_family(unit_config, tmp_path)
    ctx = TurnOnContext(driver.events)
    result = driver._output_on(ctx, _on_args())
    [(effect, detail, values, timer_s)] = ctx.commits
    assert effect is Effect.ENERGIZE and timer_s == 600
    assert values == {"CH1": LevelRange(high=0.55, low=-0.5)}
    assert detail["envelope"] == {"CH1": {"high": 0.55, "low": -0.5}}
    assert detail["service_timer"]["timer_s"] == 600 and "grant_range" not in detail
    # Unknown is recorded before ON, and ON goes only after the commit.
    assert driver.events == [
        ("commit", Effect.ENERGIZE),
        ("record", {"CH1": "unknown"}),
        ("on", "CH1", "op-1"),
        ("read", "CH1"),
    ]
    assert result.outputs == {"CH1": "on"} and ctx.outcome == "done"
    assert driver.timer.earliest("CH1").op_id == "op-1"

    # The class refuses ON without a commit, whatever the family checks.
    driver.events.clear()
    with pytest.raises(Refused, match="commit"):
        driver._send_on(TurnOnContext(driver.events), "CH1")
    assert driver.events == []

    # A turn-on with no timer book running sends nothing.
    driver.timer = None
    driver.output = "off"
    with pytest.raises(ToolError, match="timer"):
        driver._output_on(TurnOnContext(driver.events), _on_args())
    assert driver.events == []


def test_a_timer_loop_that_stops_after_one_on_keeps_the_next_from_going_out(
    unit_config, tmp_path
):
    both = ("CH1", "CH2")  # no family has two outputs yet

    class TwoOutputs(OnFamily):
        models = (replace(ROW, channels=both),)

        def send_on(self, ctx, channel):
            super().send_on(ctx, channel)
            self.timer.stopped()

        def read_output(self, ctx, channel):
            return "on" if ("on", channel, ctx.op_id) in self.events else "off"

    driver, _ = _on_family(unit_config, tmp_path, TwoOutputs, both)
    ctx = TurnOnContext(driver.events)
    result = driver._output_on(ctx, _on_args(channels=both))
    assert result.outputs == {"CH1": "on", "CH2": "off"} and ctx.outcome == "unknown"
    assert ctx.notes == ["CH2 wasn't turned on: the service timer stopped first"]
