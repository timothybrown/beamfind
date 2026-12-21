"""Whole-unit edits checked by the bench-file writer."""

import tomllib

import pytest

from beamfind.benchfile import (
    BenchFileRefused,
    add_unit,
    remove_unit,
    set_unit_field,
    set_wiring,
)
from beamfind.config import load_bench
from tests.conftest import LIMITS_2220, WIRING_2220
from tests.test_benchfile import EXAMPLE, UNIT, anything, make_bench_file, write_bench


def example_path(tmp_path):
    # The edit tests start with just the two USBTMC instruments. Some add a
    # serial meter themselves and others remove both to exercise an empty file.
    body = EXAMPLE.read_text().partition("[units.meter]")[0]
    scope = tomllib.loads(body)["units"]["scope"]
    return write_bench(tmp_path, body.replace(scope["usb_serial"], "1234567"))


def prepare(path, edit):
    writer = make_bench_file(path, path.parent.parent)
    return writer.prepare(
        "bench_edit", edit, in_force=load_bench(path), allowed=anything
    )


def test_add_unit_appends_tables(tmp_path, unit_config):
    path = example_path(tmp_path)
    original = path.read_bytes()
    supply2 = unit_config(
        name="supply2",
        usb_serial="7654321",
        instrument_serial="7654321",
        limits=LIMITS_2220,
        wiring=WIRING_2220,
    )
    table = supply2.model_dump(mode="json", exclude={"name"})
    candidate = prepare(path, lambda doc: add_unit(doc, "supply2", table))
    assert candidate.config.units["supply2"] == supply2
    assert candidate.text.startswith(original)
    appended = candidate.text[len(original) :].decode()
    assert appended.index("[units.supply2]") < appended.index("[units.supply2.limits]")
    assert appended.index("[units.supply2.limits]") < appended.index(
        "[units.supply2.wiring]"
    )
    assert "CH1 = {" in appended
    assert "wiring_date = 2026-12-09" in appended


def test_add_unit_refuses_an_existing_name(tmp_path):
    path = example_path(tmp_path)
    table = tomllib.loads(path.read_text())["units"]["supply"]
    with pytest.raises(BenchFileRefused, match="supply"):
        prepare(path, lambda doc: add_unit(doc, "supply", table))


def test_remove_unit_keeps_the_rest(tmp_path):
    path = example_path(tmp_path)
    original = path.read_bytes()
    candidate = prepare(path, lambda doc: remove_unit(doc, "scope"))
    assert list(candidate.config.units) == ["supply"]
    assert b"[units.scope]" not in candidate.text
    assert b"[units.scope.wiring]" not in candidate.text
    assert candidate.text.startswith(original.split(b"# Remove this instrument")[0])

    candidate = prepare(path, lambda doc: remove_unit(doc, "supply"))
    assert list(candidate.config.units) == ["scope"]
    assert candidate.text.endswith(
        original[original.index(b"\n\n# Remove this instrument") :]
    )

    # A note after the file's last table is the file's, not the unit's.
    note = "\n# Supply CH1 needs the external fuse.\n"
    path.write_text(path.read_text() + note)
    candidate = prepare(path, lambda doc: remove_unit(doc, "scope"))
    assert list(candidate.config.units) == ["supply"]
    assert b"[units.scope" not in candidate.text
    assert candidate.text.endswith(note.encode())


def test_remove_unit_out_of_order_tables(tmp_path):
    path = write_bench(
        tmp_path,
        UNIT
        + """
[units.scope]
driver = "tek_mso2000"
usb_serial = "7654321"
instrument_serial = "7654321"
wiring_date = 2026-12-09

[units.supply.limits]
CH1 = { volts = 5, amps = 1 }
CH2 = { volts = 5, amps = 1 }
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }
""",
    )
    candidate = prepare(path, lambda doc: remove_unit(doc, "supply"))
    assert b"supply" not in candidate.text
    assert list(candidate.config.units) == ["scope"]


def test_remove_the_last_unit(tmp_path):
    def remove_both(doc):
        remove_unit(doc, "scope")
        remove_unit(doc, "supply")

    candidate = prepare(example_path(tmp_path), remove_both)
    assert b"[units]" in candidate.text.splitlines()
    assert candidate.config.units == {}
    path = example_path(tmp_path)
    path.write_text(path.read_text() + "\n[units] # inventory\n")
    assert b"[units] # inventory" in prepare(path, remove_both).text.splitlines()


def test_set_unit_field_changes_one_line(tmp_path):
    path = example_path(tmp_path)
    original = path.read_bytes()
    candidate = prepare(
        path, lambda doc: set_unit_field(doc, "supply", "timer_default_s", 600)
    )
    assert candidate.text == original.replace(
        b"timer_default_s = 3600", b"timer_default_s = 600"
    )


INLINE_ROOT = (
    'units = { scope.driver = "tek_mso2000", scope.usb_serial = "7654321",'
    ' scope.instrument_serial = "7654321", scope.wiring_date = 2026-12-09 }\n'
)


def test_set_wiring_adds_the_first_entry_under_an_inline_root(tmp_path):
    """The root ``units`` is inline and the scope's table is made of dotted keys
    inside it: its first wiring entry goes in that inline table."""
    path = write_bench(tmp_path, INLINE_ROOT)
    loaded = load_bench(path).units["scope"]
    assert loaded.wiring == {}
    candidate = prepare(path, lambda doc: set_wiring(doc, "scope", "CH1", "probe"))
    scope = candidate.config.units["scope"]
    assert scope.wiring == {"CH1": "probe"}
    assert scope.model_copy(update={"wiring": {}}) == loaded
