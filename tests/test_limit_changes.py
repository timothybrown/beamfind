"""The limits frame (``beamfind.limit_changes``): the shared readers turn a
lower's and a raise's tables into checked policies, refusing in the class's
words; the prepared change touches only the fields named; and the generator's
refusals read as they did before the frame became shared code."""

import hashlib
from types import SimpleNamespace

import pytest
import tomlkit

from beamfind import limit_changes
from beamfind.daemon import build_app
from beamfind.generator.levels import GENERATOR_LIMITS
from beamfind.generator.limit_changes import yield_to_turn_off
from beamfind.instruments.base import ToolError
from beamfind.limit_changes import (
    LimitsWords,
    complete_policies,
    lower_policies,
    prepare_limits,
)
from beamfind.limits import FieldKind, LimitField, LimitsModel
from beamfind.sim.tek_afg import SimTekAFG
from tests.conftest import FakeClock
from tests.generator.test_generator_driver import ExampleFamily
from tests.test_benchfile import write_bench

# The shared readers, in words and with a model that are the tests' own: they
# take both from the instrument's class. Three ceilings, as a load's might be.
SINK_LIMITS = LimitsModel(
    fields=(
        LimitField("volts", FieldKind.CEILING),
        LimitField("amps", FieldKind.CEILING),
        LimitField("watts", FieldKind.CEILING),
    ),
    caps=frozenset(),
)
WORDS = LimitsWords(
    unknown_channels="{name} has no {channels}",
    unreadable="{error}; raise with {name}_limits_raise",
    loosens="{name}: only a raise loosens",
    unchanged="{name}: lower something",
    channel_unchanged="{name} {channel}: lower something",
    incomplete="{name}: give every field for {channels}",
)
SINK = {
    "A": {"volts": 30, "amps": "none", "watts": 100},
    "B": {"volts": "none", "amps": 5, "watts": 300},
}


class Sink:
    """What the readers use of a driver: its limits model, its name and
    channels, the policy in force on a channel, and its own check of a policy
    (here, a 150 V rating)."""

    limits_model = SINK_LIMITS

    def __init__(self, limits):
        self.unit = SimpleNamespace(name="sink", limits=limits)

    def policy(self, channel):
        return SINK_LIMITS.parse(channel, self.unit.limits[channel])

    def check_policy(self, channel, policy):
        volts = policy["volts"]
        if volts != "none" and volts > 150:
            return "volts must be at most 150"
        return None


# A change that tightens one field and loosens another, in the tests' words.
SPLIT = (
    "this change tightens {} and loosens {}, so split it into a lower and a raise;"
    " raise with sink_limits_raise"
)


def _refused(read, *args) -> str:
    with pytest.raises(ToolError) as refused:
        read(*args)
    assert refused.value.unit is None and refused.value.next_step is None
    return str(refused.value)


def test_a_lower_is_read_into_checked_policies_and_a_loosening_field_is_refused():
    sink = Sink(SINK)

    # The policies in force on the channels named, and those with the fields
    # given merged in, as plain dicts. A number in place of "none" tightens.
    before, after = lower_policies(sink, {"A": {"amps": 2, "watts": 50}}, WORDS)
    assert before == {"A": {"volts": 30.0, "amps": "none", "watts": 100.0}}
    assert after == {"A": {"volts": 30.0, "amps": 2.0, "watts": 50.0}}
    assert all(type(p) is dict for p in (*before.values(), *after.values()))
    before, after = lower_policies(
        sink, {"A": {"watts": 99}, "B": {"volts": 150}}, WORDS
    )
    assert after == {
        "A": {"volts": 30.0, "amps": "none", "watts": 99.0},
        "B": {"volts": 150.0, "amps": 5.0, "watts": 300.0},
    }
    assert before == {ch: dict(sink.policy(ch)) for ch in ("A", "B")}

    # A field that loosens is refused, alone, as "none" or beside one that
    # tightens, on its channel or another; so is a lower that changes nothing.
    for tables, refusal in (
        ({"A": {"watts": 120}}, "sink: only a raise loosens"),
        ({"A": {"volts": "none"}}, "sink: only a raise loosens"),
        ({"A": {"watts": 50, "volts": 40}}, SPLIT.format("A.watts", "A.volts")),
        ({"A": {"watts": 50}, "B": {"amps": 6}}, SPLIT.format("A.watts", "B.amps")),
        (
            {"A": {"ohms": 1}},
            "A.ohms: unknown limit field; raise with sink_limits_raise",
        ),
        ({"C": {"volts": 1}, "A": {"volts": 1}}, "sink has no C"),
        ({"A": {}}, "sink: lower something"),
        ({"A": {"volts": 30}}, "sink: lower something"),
        ({"A": {"watts": 50}, "B": {}}, "sink B: lower something"),
        ({"A": {"watts": 50, "volts": 30}}, "sink A: lower something"),
        # A tightening the driver's own check refuses: past its rating.
        ({"B": {"volts": 200}}, "B volts must be at most 150"),
    ):
        assert _refused(lower_policies, sink, tables, WORDS) == refusal, tables
    # Reading never changes the limits in force.
    assert sink.unit.limits == SINK


def test_a_raise_needs_complete_tables_for_every_channel():
    sink = Sink(SINK)
    whole = {"volts": 60, "amps": "none", "watts": 600}

    # Every field of every channel, in any order: read as whole plain policies,
    # whichever way they change.
    tables = {"B": whole, "A": SINK["A"]}
    assert complete_policies(sink, tables, WORDS) == {
        "B": {"volts": 60.0, "amps": "none", "watts": 600.0},
        "A": {"volts": 30.0, "amps": "none", "watts": 100.0},
    }
    # Any channel missing or added, or any field left out or unreadable, is
    # refused.
    for tables, refusal in (
        ({"A": whole}, "sink: give every field for A, B"),
        ({"B": whole}, "sink: give every field for A, B"),
        ({"A": whole, "B": whole, "C": whole}, "sink: give every field for A, B"),
        ({"A": whole, "B": {"volts": 60, "amps": 1}}, "B.watts: field required"),
        ({"A": whole, "B": whole | {"ohms": 1}}, "B.ohms: unknown limit field"),
        (
            {"A": whole | {"volts": "max"}, "B": whole},
            'A.volts: expected a number or "none"',
        ),
    ):
        assert _refused(complete_policies, sink, tables, WORDS) == refusal, tables
    assert sink.unit.limits == SINK


def test_the_prepared_change_touches_only_the_named_fields(
    tmp_path, unit_config, monkeypatch
):
    limits = {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}}
    unit = unit_config(name="afg", driver="tek_afg", limits=limits, wiring={})
    table = unit.model_dump(exclude={"name"}, exclude_none=True)
    body = tomlkit.dumps({"units": {"afg": table}})
    assert body.count("high = 1.0\n") == 1
    body = "# Kept as written.\n" + body.replace(
        "high = 1.0\n", "high = 1.0 # the scope's range\n"
    )
    path = write_bench(tmp_path, body)
    original = path.read_bytes()
    clock = FakeClock()
    app = build_app(
        path,
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"afg": SimTekAFG(clock=clock.monotonic, serial=unit.instrument_serial)},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    before = {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}}
    after = {"CH1": {"high": 0.8, "low": -0.5, "load": "high_z"}}
    change = "afg CH1 −0.5 V to +1 V at High Z → −0.5 V to +0.8 V at High Z"
    args = (SimpleNamespace(app=app), "afg", "limits_lower", before, after, change)

    pending = prepare_limits(*args)
    # Only the changed field's line, its comment kept; nothing written yet.
    candidate = pending.candidate
    old, new = original.decode().splitlines(), candidate.text.decode().splitlines()
    assert len(new) == len(old) and "# Kept as written." in new
    assert [(a, b) for a, b in zip(old, new) if a != b] == [
        ("high = 1.0 # the scope's range", "high = 0.8 # the scope's range")
    ]
    afg = app.config.units["afg"]
    updated = afg.model_copy(update={"limits": afg.limits | after})
    assert candidate.config == app.config.model_copy(
        update={"units": app.config.units | {"afg": updated}}
    )
    assert path.read_bytes() == original
    assert candidate.operation == "limits_lower"
    assert candidate.sha256_before == hashlib.sha256(original).hexdigest()
    assert candidate.sha256_after == hashlib.sha256(candidate.text).hexdigest()
    assert (pending.before, pending.after, pending.change) == (before, after, change)
    assert pending.record() == {
        "kind": "limits_lower",
        "before": before,
        "after": after,
        "change": change,
        "sha256_before": candidate.sha256_before,
        "sha256_after": candidate.sha256_after,
    }

    # A field beyond those named is refused before anything is written.
    set_limits = limit_changes.set_limits

    def and_the_load(doc, unit, channel, fields):
        set_limits(doc, unit, channel, fields | {"load": 50.0})

    monkeypatch.setattr(limit_changes, "set_limits", and_the_load)
    refusal = _refused(prepare_limits, *args)
    assert refusal == "unexpected change outside the requested limit fields"
    assert path.read_bytes() == original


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
