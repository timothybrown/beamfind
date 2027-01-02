"""The words on the page, from the sample answers that Beamfind's own tests keep true."""

import copy
import json
from pathlib import Path

import pytest

from benchtop.words import NOT_READ, day, number, rows

SAMPLES = Path(__file__).parents[2] / "tests" / "door" / "samples"
VIEW = json.loads((SAMPLES / "view.json").read_text())
REPORT = json.loads((SAMPLES / "stop.json").read_text())


def shown(view=VIEW, problem="", stop=None):
    return rows(view, problem, stop, {}, (view or VIEW)["time"])


def labels(page) -> list[str]:
    return [cell["label"] for tile in page["tiles"] for cell in tile["cells"]]


def with_states(state: str, word: str, age: float = 1, away: str = "") -> dict:
    view = copy.deepcopy(VIEW)
    bench = {
        "word": word,
        "on": [],
        "unknown": [],
        "not_reached": [away] if away else [],
    }
    view["bench"] |= bench
    for unit in view["instruments"]:
        for output in unit["outputs"]:
            now = "unknown" if unit["name"] == away else state
            output |= {"state": now, "read_at": view["time"] - age}
            output["timer"] = {"off_at": None, "overdue": False, "by": "instrument"}
    return view


OFF = "last_read_off"


@pytest.mark.parametrize(
    ("view", "wanted", "headline"),
    [
        (("unknown", "unknown"), {"unknown"}, "Unknown"),
        (("something new", "unknown"), {"unknown"}, "Unknown"),
        ((OFF, OFF), {"was off"}, "Nothing on"),
        ((OFF, "answering_off", 1, "load"), {"was off", "unknown"}, "Nothing seen on"),
        (("on", "on", 59), {"on"}, "8 on"),
        (("on", "on", 61), {"was on"}, "8 on"),
    ],
)
def test_nothing_is_worded_as_surer_than_it_is(view, wanted, headline):
    """Above all nothing as plain "off". With no news, or while a stop is on its way, what was
    read before doesn't count either."""
    view = with_states(*view)
    page = shown(view)
    assert {label.partition(" ")[2] for label in labels(page)} == wanted
    assert page["room"]["headline"] == headline
    if "Nothing" in headline:
        assert page["bar"]["headline"].startswith("Nothing reads on, as last read")
    if headline == "8 on":  # with timers whose time nobody knows
        assert page["bar"]["said"][0].startswith("Goes off by itself, no time known: ")
    if headline == "Nothing seen on":
        assert "Can't be reached: load." in page["room"]["rest"]
    gone = shown(view, problem="It's gone.")
    assert not any(tile["values"] or tile["age"] for tile in gone["tiles"])
    waiting = {"state": "waiting", "sent_at": view["time"]}
    for page in (gone, shown(view, stop=waiting)):
        assert all(label.endswith(" unknown") for label in labels(page))
        assert page["room"]["headline"] == "Unknown"


def test_a_tile_says_why_it_was_not_read():
    view = with_states(OFF, "answering_off", 1, "load")
    sample = json.loads((SAMPLES / "read_now.json").read_text())["instruments"]
    why = {name: one["why"] for name, one in sample.items()} | {"meter": "failed"}
    its = {unit["name"]: unit for unit in view["instruments"]}
    its["load"] |= {"last_answered": view["time"]}

    def notes():
        page = rows(view, "", None, {}, view["time"], why)
        return {tile["name"]: tile["note"] for tile in page["tiles"]}

    said = notes()
    assert all(NOT_READ[reason] in said[name] for name, reason in why.items() if reason)
    assert said["afg"] == "" and "No reading yet" not in said["switch"]
    assert f"Last answered {day(view['time'])}." in said["load"]
    for name, kind in (
        ("dc_volts", "DC"),
        ("ac_volts", "AC"),
        ("ac_dc_volts", "AC+DC"),
    ):
        its["dvm"]["readings"][0]["name"] = name
        [dvm] = [t for t in shown(view)["tiles"] if t["name"] == "dvm"]
        assert dvm["values"][0]["unit"] == f"V {kind}"
    its["load"]["on_usb"] = True
    assert notes()["load"] == "It's on USB now, and nobody has asked it yet."


@pytest.mark.parametrize(
    ("value", "unit", "step", "wanted"),
    [
        (3.3, "V", 1e-4, ("3.3000", "V")),
        (9831.5, "ohm", 0.1, ("9.8315", "kΩ")),
        (0.00033, "A", 1e-8, ("330.00", "µA")),
        (1e6, "Hz", None, ("1", "MHz")),
        (0.0, "V", 1e-6, ("0.000000", "V")),
    ],
)
def test_a_reading_keeps_its_size_and_shows_all_its_digits(value, unit, step, wanted):
    assert number(value, unit, step) == wanted


@pytest.mark.parametrize("state", ["on", "unknown"])
def test_a_stop_that_did_not_read_all_off_names_what_is_left(state):
    report = copy.deepcopy(REPORT)
    report["all_off"] = False
    report["instruments"]["load"]["outputs"]["INPUT"] = state
    stop = {"state": "done", "sent_at": VIEW["time"], "report": report}
    page = shown(with_states("last_read_off", "last_read_off"), stop=stop)
    said = " ".join([page["bar"]["headline"], *page["bar"]["said"]])
    assert "Not read off: load INPUT." in said
    on = shown(with_states("on", "on"), stop=stop)  # what's on now comes first
    assert (
        on["bar"]["headline"] == "8 on." and "A stop was sent" in on["bar"]["said"][1]
    )
    for page in (shown(with_states(OFF, OFF), stop=stop), on):
        said = " ".join([page["bar"]["headline"], *page["bar"]["said"]])
        assert "Not read off: load INPUT." in said
        assert report["instruments"]["load"]["panel_stop"] in said
    assert "everything" not in said.lower() and "stopped" not in said.lower()


def test_an_output_that_is_on_shows_its_setting_until_it_is_measured():
    view = with_states("on", "on")
    [load] = [unit for unit in view["instruments"] if unit["name"] == "load"]
    [setting] = [r for r in load["readings"] if r["name"] == "set"]
    setting["value"] = 1.5
    sine = [
        setting | {"name": "shape", "value": None, "text": "sine"},
        setting | {"name": "frequency", "value": 1e3, "unit": "Hz"},
        setting | {"name": "offset", "value": 0.3, "unit": "V"},
    ]
    dc = [
        setting | {"name": "shape", "value": None, "text": "dc"},
        setting | {"name": "offset", "value": 0.2, "unit": "V"},
    ]
    view["bench"]["on"] = [["load", "INPUT"]]
    for readings, line, big in (
        (load["readings"], "0.000 V", "0.000 V"),
        ([setting], "set 1.5 A", "1.5 A set"),
        (dc, "set 0.2 V", "0.2 V set"),
        (sine, "sine", "1 kHz"),
    ):
        load["readings"] = readings
        page = shown(view)
        [tile] = [tile for tile in page["tiles"] if tile["name"] == "load"]
        assert tile["cells"][0]["lines"][0] == line
        assert ("offset 0.3 V" in tile["cells"][0]["lines"]) is (readings is sine)
        far = [n for n in page["room"]["numbers"] if n["label"].startswith("load")]
        assert [f"{n['digits']} {n['unit']}" for n in far] == [big]
