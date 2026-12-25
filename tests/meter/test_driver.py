"""The meter classes: ``MeterDriver``, which every meter shares, and ``CurrentPathMeter``,
its rows and its four tools.

Neither names a model, so the loader never loads it alone; a family
subclasses it, names its model and gives its table, catalog and transport. The
class checks the family with ``check_driver``, so a family with outputs, without
profiles on its rows or overriding the class's own policy never loads.
"""

import re
from dataclasses import dataclass

import pytest

from beamfind.effects import MARKED_EFFECTS, Effect
from beamfind.instruments import loader
from beamfind.instruments.base import (
    ModelRow,
    check_driver,
    equipment_class,
    tool_effects,
)
from beamfind.instruments.fluke45 import Fluke45Family
from beamfind.meter.current_path import (
    ConfigureArgs,
    CurrentPathArgs,
    CurrentPathMeter,
)
from beamfind.meter.driver import MeterDriver
from beamfind.meter.types import MeterModelRow
from beamfind.transports.serial import LineFraming

ROW = MeterModelRow("ACME", "M1", None, False, frozenset(), profile="acme")


class TestMeter(CurrentPathMeter):
    """The smallest family the class accepts: one row, a serial cable, no
    catalog read."""

    __test__ = False
    model = "testmeter"
    models = (ROW,)
    vid = None
    catalog_file = "testmeter.json"
    family_label = "test meter"
    checked_text = None
    untested_sentence = "Only for tests."
    transport_kind = "serial"
    line_framing = LineFraming()
    wiring_keys = frozenset({"volts", "current", "connector"})
    current_jacks = frozenset({"front"})

    @classmethod
    def open_transport(cls, unit):
        raise AssertionError("the test meter is never opened")

    def _never(self, *args):
        raise AssertionError("no tool of the test meter runs")

    read_sample = status_details = jack_status = _never
    configure_in = current_path_in = _never


def family(**attributes) -> type[CurrentPathMeter]:
    return type("Variant", (TestMeter,), {"__module__": __name__, **attributes})


def test_check_class_refuses_a_concrete_model_or_outputs():
    # The class names no model, so it is never a driver of its own: equipment_class
    # takes it, refuses a class that names one, and the loader never loads it.
    assert "model" not in vars(CurrentPathMeter)
    with pytest.raises(TypeError, match="names no model"):
        equipment_class(type("Concrete", (CurrentPathMeter,), {"model": "concrete"}))
    assert CurrentPathMeter not in loader.load_drivers(None).values()
    check_driver(TestMeter)
    check_driver(Fluke45Family)
    # A meter that has no current function brings tools of its own, these two at least.
    own = {n: v for n, v in vars(TestMeter).items() if not n.startswith("_")}
    own |= {"__module__": __name__, "status": CurrentPathMeter.status}
    with pytest.raises(TypeError, match="lacks a tool that every meter has.*: read"):
        check_driver(type("Plain", (MeterDriver,), own))
    check_driver(type("Plain", (MeterDriver,), own | {"read": CurrentPathMeter.read}))

    for attributes, wanted in (
        # A meter has no outputs, so nothing a safety check visits.
        ({"output_bearing": True}, "output.bearing"),
        # Every row names the profile its catalog's verification is judged by.
        (
            {"models": (ModelRow("ACME", "M1", None, False, frozenset()),)},
            "must hold MeterModelRow rows",
        ),
        (
            {"models": (MeterModelRow("ACME", "M1", None, False, frozenset(), "A"),)},
            "profile must be lower-case",
        ),
        # The bench file's current_jack is checked against the family's words.
        ({"current_jacks": frozenset()}, "current_jacks must be a non-empty"),
        # The tools call these, so a family without one never loads.
        ({"read_sample": CurrentPathMeter.read_sample}, "must implement read_sample"),
        ({"configure_in": lambda self, ctx: None}, "configure_in must take"),
        # The class's own policy stays the class's.
        ({"validate_unit": lambda self, unit: None}, "overrides validate_unit"),
    ):
        with pytest.raises(TypeError, match=wanted):
            check_driver(family(**attributes))


@dataclass(frozen=True)
class Opening:
    effect: Effect
    marked: bool
    armable: bool
    sentence: str


# Each tool's effect, marking, arming and opening sentence.
TOOLS = {
    "status": Opening(
        Effect.PASSIVE,
        False,
        False,
        "Read the meter's settings and show the last reading if Beamfind has one.",
    ),
    "read": Opening(
        Effect.PASSIVE, False, False, "Request one or more readings from the meter."
    ),
    "configure": Opening(
        Effect.CONFIGURE,
        False,
        False,
        "Ask the meter to change its settings, which can start or stop current measurement.",
    ),
    "current_path": Opening(
        Effect.ENERGIZE,
        True,
        False,
        "Changing how the meter measures current can open or close the circuit.",
    ),
}


def test_meter_tools_and_effects_are_declared_once(unit_config):
    # Declared on the class alone: every family has the same four, as the class
    # declares them, and the family declares none of its own.
    assert tool_effects(CurrentPathMeter) == {
        name: opening.effect for name, opening in TOOLS.items()
    }
    for meter in (TestMeter, Fluke45Family):
        assert tool_effects(meter) == tool_effects(CurrentPathMeter)
    for name in TOOLS:
        assert name in vars(CurrentPathMeter) and name not in vars(Fluke45Family)
    driver = TestMeter(
        unit_config(
            name="meter",
            driver="testmeter",
            usb_vid="0403",
            usb_pid="6001",
            usb_serial="A1B2C3D4",
            baud=9600,
            data_bits=8,
            parity="none",
            stop_bits=1,
            flow_control="none",
            current_jack="front",
            limits={},
            wiring={"volts": "x", "current": "nothing", "connector": "x"},
        )
    )
    # Nothing is lent until the App attaches it.
    assert driver.services is None
    specs = {
        spec.name.removeprefix("meter_"): spec for spec in driver.tool_specs("meter")
    }
    assert specs.keys() == TOOLS.keys()
    assert "can open or close the circuit" in specs["current_path"].description[:100]
    for name in ("configure", "current_path"):
        fields = specs[name].input_model.model_json_schema()["properties"]
        assert fields["range"]["description"] == "Primary display range code"
        assert fields["rate"]["description"] == (
            "Measurement speed (S slow, M medium, F fast)"
        )
    fields = specs["current_path"].input_model.model_json_schema()["properties"]
    assert fields["jack"]["description"] == "Current jack declared in the bench file"
    assert fields["wiring_mismatch"]["description"] == (
        "True if a wiring mismatch is recorded or its record is unreadable"
    )
    for name, opening in TOOLS.items():
        spec = specs[name]
        assert spec.effect is opening.effect, name
        assert spec.marked is opening.marked is (spec.effect in MARKED_EFFECTS), name
        assert spec.armable is opening.armable, name
        assert spec.description.splitlines()[0] == opening.sentence, name
        assert not re.search(r"\bunits?\b", spec.description, re.IGNORECASE), name


def test_a_display_given_must_mean_something():
    # The display names where a function goes; a range, autorange, rate or
    # modifier acts on the primary, and clearing acts on the secondary.
    expect = {
        "expect": {"primary": "ADC", "secondary": "VDC"},
        "current_path": "changes range",
        "jack": "mA",
        "wiring_mismatch": False,
        "profile": "fluke45",
    }
    for args in (
        {"display": "secondary", "range": 3},
        {"display": "secondary", "autorange": True},
        {"display": "secondary", "rate": "F"},
        {"display": "primary", "clear": "secondary"},
        {"display": "secondary", "clear": "rel"},
        {"display": "secondary", "function": "ADC", "range": 2},
    ):
        with pytest.raises(ValueError, match="display"):
            CurrentPathArgs(**expect, **args)
    for args in (
        {"display": "secondary", "range": 3},
        {"display": "secondary", "trigger": 2},
        {"display": "primary", "clear_secondary": True},
        {"display": "secondary", "hold": True},
    ):
        with pytest.raises(ValueError, match="display"):
            ConfigureArgs(**args)
    # What is meaningful still passes.
    CurrentPathArgs(**expect, range=3)
    CurrentPathArgs(**expect, clear="secondary")
    CurrentPathArgs(**expect, display="secondary", clear="secondary")
    CurrentPathArgs(**expect, display="secondary", function="AAC")
    CurrentPathArgs(**expect, function="AAC", range=2, rate="F")
    # The rate is the whole meter's, so it may go beside a secondary function.
    CurrentPathArgs(**expect, display="secondary", function="ADC", rate="F")
    ConfigureArgs(display="secondary", function="VDC", rate="F")
    ConfigureArgs(clear_secondary=True, display="secondary")
    ConfigureArgs(range=3)
