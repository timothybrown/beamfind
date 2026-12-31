"""The meter classes: ``MeterDriver``, which every meter shares, and ``Multimeter``.

Neither names a model, so the loader never loads it alone; a family
subclasses it, names its model and gives its table, catalog and transport. The
class checks the family with ``check_driver``, so a family with outputs, without
profiles on its rows or without the tools of every meter never loads.
"""

import re
from typing import get_args

import pytest
from meter.conformance import meter_unit

from beamfind.effects import Effect
from beamfind.instruments import loader
from beamfind.instruments._fluke45_types import WORDS as FLUKE_WORDS
from beamfind.instruments._fluke45_types import ConfigureArgs
from beamfind.instruments._keithley_x import KINDS
from beamfind.instruments._scpi_meter import WORDS
from beamfind.instruments.base import (
    ModelRow,
    check_driver,
    equipment_class,
    tool_effects,
)
from beamfind.instruments.fluke45 import _UNITS, Fluke45Family
from beamfind.instruments.hp3456a import _FUNCTIONS
from beamfind.instruments.siglent_sdm import SiglentSDM
from beamfind.meter.driver import MeterDriver, Multimeter
from beamfind.meter.types import FunctionWord, MeterModelRow, UnitWord
from beamfind.transports.serial import LineFraming
from tests.conftest import NeverOpened

ROW = MeterModelRow("ACME", "M1", None, False, frozenset(), profile="acme")


class TestMeter(Multimeter):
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
    reached_by = (NeverOpened(),)
    line_framing = LineFraming()
    wiring_keys = frozenset({"volts", "current", "connector"})
    current_jacks = frozenset({"front"})
    status = Fluke45Family.status
    read = Fluke45Family.read
    measure = Fluke45Family.measure

    def read_sample(self, *args):
        raise AssertionError("no tool of the test meter runs")


def family(**attributes) -> type[Multimeter]:
    return type("Variant", (TestMeter,), {"__module__": __name__, **attributes})


def test_check_class_refuses_a_concrete_model_or_outputs():
    # The class names no model, so it is never a driver of its own: equipment_class
    # takes it, refuses a class that names one, and the loader never loads it.
    assert "model" not in vars(Multimeter)
    with pytest.raises(TypeError, match="names no model"):
        equipment_class(type("Concrete", (Multimeter,), {"model": "concrete"}))
    assert Multimeter not in loader.load_drivers(None).values()
    check_driver(TestMeter)
    check_driver(Fluke45Family)
    # A meter brings tools of its own, these two at least.
    own = {n: v for n, v in vars(TestMeter).items() if not n.startswith("_")}
    own["__module__"] = __name__
    check_driver(type("Plain", (Multimeter,), own))
    del own["measure"]
    with pytest.raises(TypeError, match="lacks the tool measure"):
        check_driver(type("Plain", (Multimeter,), own))
    del own["read"]
    with pytest.raises(TypeError, match="lacks a tool that every meter has.*: read"):
        check_driver(type("Plain", (Multimeter,), own))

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
        ({"read_sample": MeterDriver.read_sample}, "must implement read_sample"),
        ({"read_sample": lambda self, ctx: None}, "read_sample must take"),
    ):
        with pytest.raises(TypeError, match=wanted):
            check_driver(family(**attributes))


def test_no_meter_tool_asks_for_approval():
    # Everything a meter measures is an ordinary setting, current too.
    meters = {
        driver
        for driver in loader.load_drivers(None).values()
        if issubclass(driver, MeterDriver)
    }
    for meter in meters:
        effects = tool_effects(meter)
        assert effects["status"] is effects["read"] is Effect.PASSIVE, meter
        assert set(effects.values()) == {Effect.PASSIVE, Effect.CONFIGURE}, meter
    names = {"status", "read", "measure", "configure"}
    assert tool_effects(Fluke45Family).keys() == names
    # What it can do to the circuit is said where the tool is chosen.
    said = " ".join(Fluke45Family.configure.__doc__.split())
    assert "can start or stop current measurement" in said[:100]
    assert "can open the circuit in the current jack, for a moment or for good" in said
    assert not re.search(r"\bunits?\b", said, re.IGNORECASE)


def test_every_multimeter_takes_and_gives_the_shared_words():
    words, units = {*get_args(FunctionWord)}, {*get_args(UnitWord)}
    kinds = [*KINDS.values(), *((w, unit) for w, (_, unit, _) in _FUNCTIONS.items())]
    kinds += [(w, _UNITS.get(name, "Hz")) for name, w in FLUKE_WORDS.items()]
    kinds += [(WORDS[name], f.unit or "K") for name, f in SiglentSDM.functions.items()]
    assert {w for w, _ in kinds} | {*WORDS.values()} <= words
    assert {unit for _, unit in kinds} <= units
    meters = {
        d for d in loader.load_drivers(None).values() if issubclass(d, Multimeter)
    }
    assert len(meters) == 11
    for meter in meters:
        jack = {"current_jack": min(meter.current_jacks)} if meter.current_jacks else {}
        for spec in meter(meter_unit(meter, **jack)).tool_specs("meter"):
            asked = spec.input_model.model_json_schema()["properties"]
            for name, field in asked.items():
                forms = field.get("anyOf", [field])
                if name == "function":
                    [names] = [form["enum"] for form in forms if "enum" in form]
                    assert {*names} <= words, meter
                if name == "range":  # "auto" or a number, and mostly nothing
                    kinds_of = {f.get("const", f.get("type")) for f in forms}
                    assert {"auto", "number"} <= kinds_of <= {"auto", "number", "null"}


def test_a_display_given_must_mean_something():
    # The display names where a function goes; a range, rate or
    # modifier acts on the primary, and clearing acts on the secondary.
    for args in (
        {"display": "secondary", "range": 3},
        {"display": "secondary", "trigger": 2},
        {"display": "primary", "clear_secondary": True},
        {"display": "secondary", "hold": True},
    ):
        with pytest.raises(ValueError, match="display"):
            ConfigureArgs(**args)
    # What is meaningful still passes. The rate is the whole meter's.
    ConfigureArgs(display="secondary", function="dc_volts", rate="F")
    ConfigureArgs(clear_secondary=True, display="secondary")
    ConfigureArgs(range=3)
