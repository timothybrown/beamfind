"""The catalog model's rules for arguments (Plan 2, Task 1): which numbers may be
written in NR3, and how enumerated values may be spelt."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from beamfind.catalog.model import Argument, Catalog
from beamfind.catalog.scpi import CommandRefused, parse, render

MINI = Path(__file__).with_name("mini.json")


def test_nr3_is_off_by_default():
    assert Argument(name="v", type="number").nr3 is False
    assert Argument(name="v", type="number", nr3=True).nr3 is True


def test_nr3_refused_on_safety_arguments():
    with pytest.raises(ValidationError, match="a safety argument takes plain decimal"):
        Argument(name="v", type="number", min=0, max=30, safety=True, nr3=True)


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "int"},
        {"type": "int", "min": 0, "max": 5, "safety": True},
        {"type": "bool"},
        {"type": "enum", "values": ["ON", "OFF"]},
        {"type": "channel", "values": ["CH1"]},
        {"type": "string", "max_len": 8},
    ],
)
def test_nr3_only_on_numbers(fields):
    with pytest.raises(ValidationError, match="nr3 is only for number arguments"):
        Argument(name="a", nr3=True, **fields)


def catalog_with(values: list[str]) -> Catalog:
    """mini.json and a set whose one argument is an enum of ``values``."""
    data = json.loads(MINI.read_text(encoding="utf-8"))
    data["entries"].append(
        {
            "id": "data.composition",
            "header": "DATa:COMPosition",
            "page": "2-126",
            "group": "Waveform Transfer",
            "description": "Sets which waveform data a transfer sends.",
            "pattern": "DATa:COMPosition",
            "set": {
                "wire": "DATA:COMPOSITION",
                "effect": "CONFIGURE",
                "args": [{"name": "value", "type": "enum", "values": values}],
            },
        }
    )
    return Catalog.model_validate(data)


@pytest.mark.parametrize(
    "values,text,value,wire",
    [
        (
            ["COMPOSITE_YT", "SINGULAR_YT"],
            "DATA:COMP composite_yt",
            "COMPOSITE_YT",
            "DATA:COMPOSITION COMPOSITE_YT",
        ),
        (
            ["COMPOSITE_YT", "SINGULAR_YT"],
            "DAT:COMP SINGULAR_YT",
            "SINGULAR_YT",
            "DATA:COMPOSITION SINGULAR_YT",
        ),
        (
            ["100000", "1000000"],
            "DATA:COMP 1000000",
            "1000000",
            "DATA:COMPOSITION 1000000",
        ),
        (["1", "2"], "DATA:COMP 2", "2", "DATA:COMPOSITION 2"),
        # Capitals then lower case still give a short form, before the underscore.
        (["COMPosite_YT", "RUNSTop"], "DATA:COMP comp_yt", "COMPOSITE_YT", None),
        (["CH1", "MATH_2A"], "DATA:COMP math_2a", "MATH_2A", None),
    ],
)
def test_enum_values_take_underscores_and_digits(values, text, value, wire):
    cat = catalog_with(values)
    p = parse(cat, text)
    assert p.args == {"value": value}
    assert render(p.form, p.args) == (wire or f"DATA:COMPOSITION {value}")


@pytest.mark.parametrize(
    "text", ["DATA:COMP 10000", "DATA:COMP 01000000", "DATA:COMP 1e6", "DATA:COMP 1_0"]
)
def test_digit_values_match_exactly(text):
    with pytest.raises(CommandRefused, match="isn't one of"):
        parse(catalog_with(["100000", "1000000"]), text)


@pytest.mark.parametrize(
    "value",
    [
        *("on", "_YT", "YT_", "COMPOSITE__YT", "COMPOSITE_yt", "COMPOSITE-YT"),
        *("1A", "1_000", "-1", "+1", "1.5", "", " 1", "COMPOSITE_YT ", "Ab_"),
    ],
)
def test_malformed_values_refused(value):
    with pytest.raises(ValidationError, match="isn't a value"):
        Argument(name="m", type="enum", values=[value])


def test_values_that_share_a_form_refused():
    with pytest.raises(ValidationError, match="share the form COMP_YT"):
        Argument(name="m", type="enum", values=["COMPosite_YT", "COMP_YT"])


def test_nr3_is_written_out_only_when_set():
    """Plan 2 Task 1's review (Sol): an argument without nr3 serializes as it did
    before nr3 existed, so the 2230's search results keep their size."""
    plain = Argument(name="v", type="number", min=0, max=5)
    assert "nr3" not in plain.model_dump() and "nr3" not in plain.model_dump_json()
    marked = Argument(name="v", type="number", nr3=True)
    assert marked.model_dump()["nr3"] is True
    for arg in (plain, marked):
        assert Argument.model_validate_json(arg.model_dump_json()) == arg
