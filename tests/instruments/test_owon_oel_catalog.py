"""OWON OEL15&30&60 Series Programming Manual V1.0.2, pp. 8–58, and OEL1520 probes."""

import re
from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import ArgType, for_unit, load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import check_form
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.transports.base import ReplyKind

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
CATALOG = CATALOGS / "owon_oel.json"

# OEL1520 V1.5.0, 2026-12-21. VOLT:ON? gave an empty line even in remote.
COMPACT = {
    "*IDN?",
    "INP?",
    "INP:SHOR?",
    "FUNC?",
    "MODE?",  # Read the test program before turn-on. MODE itself stays refused.
    "CURR?",
    "VOLT?",
    "RES?",
    "POW?",
    "CURR:PROT?",
    "VOLT:PROT?",
    "POW:PROT?",
    "MEAS:VOLT?",
    "MEAS:CURR?",
    "MEAS:POW?",
    "MEAS:ALL:INFO?",
    "SYST:SENS?",
    "SYST:ERR?",
    "CURR:LIM?",
    "CURR:RANG?",
    "VOLT:RANG?",
    "*OPC?",
}
ENERGIZE = {"INP", "CURR:PROT", "VOLT:PROT", "POW:PROT"}
CONFIGURE = {"FUNC", "CURR", "VOLT", "RES", "POW", "SYST:REM", "SYST:LOC"}


@pytest.fixture
def catalog():
    return load_catalog(CATALOG)


def test_every_form_has_its_effect_class_whatever_its_internal_flag(catalog):
    assert catalog.model == "owon_oel"
    assert catalog.entry("common.idn").query.wire == "*IDN?"
    index = {e.header: e for e in load_index(CATALOGS / "owon_oel.index.json")}
    assert len(index) == 70
    extra = {"*OPC?", "SYST:ERR?", "*TRG", "*SAV", "*RCL", "*CLS"}
    assert {e.header for e in catalog.entries} == index.keys() | extra
    assert len(catalog.entries) == len(index) + len(extra)
    for entry in catalog.entries:
        if entry.header in index:
            printed = index[entry.header]
            assert (entry.page, entry.group) == (printed.page, printed.group)
        if form := entry.set:
            assert not form.raw and not form.block_arg and form.reply is ReplyKind.NONE
            if form.wire in ENERGIZE:
                assert form.effect is Effect.ENERGIZE
            elif form.wire in CONFIGURE:
                assert form.effect is Effect.CONFIGURE
            else:
                assert form.effect is Effect.FORBIDDEN
                assert not form.internal and (form.refused or entry.refused)
        elif entry.description:
            assert entry.header.endswith("?")
            assert entry.query or entry.refused
        else:  # one of a list, which only says why it's never sent
            assert entry.refused and not entry.query
        if form := entry.query:
            assert form.effect is Effect.PASSIVE
            assert form.reply is ReplyKind.LINE and not form.args
            assert not form.internal


def test_the_input_switch_and_the_levels_are_energize_and_internal(catalog):
    forms = {
        e.set.wire: e.set
        for e in catalog.entries
        if e.set and e.set.effect is Effect.ENERGIZE
    }
    assert forms.keys() == ENERGIZE
    for form in forms.values():
        assert "<unit>_input_on" in form.internal
    switch = forms["INP"]
    assert "<unit>_input_off" in switch.internal
    [arg] = switch.args
    assert arg.type is ArgType.INT and arg.safety and (arg.min, arg.max) == (0, 1)
    for state in (0, 1):
        assert render(switch, {"state": state}) == f"INP {state}"
    for state in (-1, 2):
        with pytest.raises(CommandRefused):
            render(switch, {"state": state})
    for value in ("ON", "OFF", "1.0", "1e0", "2", "-1"):
        with pytest.raises(CommandRefused):
            parse(catalog, f"INP {value}")


def test_no_set_form_is_a_direct_command(catalog):
    internal = set()
    for entry in catalog.entries:
        if not (form := entry.set):
            continue
        if reason := entry.refused or form.refused:
            with pytest.raises(CommandRefused) as exc:
                render(form, {})
            assert exc.value.reason == reason
            with pytest.raises(CommandRefused) as exc:
                parse(catalog, form.wire)
            assert exc.value.reason == reason
            continue
        internal.add(form.wire)
        assert form.internal
        values = {
            "INP": ["0", "1"],
            "FUNC": ["CURR", "VOLT", "RES", "POW"],
            "SYST:REM": [""],
            "SYST:LOC": [""],
        }.get(form.wire, ["0.25"])
        for value in values:
            text = f"{form.wire} {value}".rstrip()
            parsed = parse(catalog, text)
            assert parsed.form is form and render(form, parsed.args) == text
            for tool in ("command_set", "command_live"):
                with pytest.raises(ToolError) as exc:
                    check_form(tool, catalog, parsed, "sink", profile="compact")
                assert for_unit(form.internal, "sink") in str(exc.value)
    assert internal == ENERGIZE | CONFIGURE

    mode = parse(catalog, "FUNC CURR").form
    assert set(mode.args[0].values) == {"CURR", "VOLT", "RES", "POW"}
    for value in ("DYN", "dynamic"):
        with pytest.raises(CommandRefused, match="isn't one of"):
            parse(catalog, f"FUNC {value}")
        with pytest.raises(CommandRefused, match="isn't one of"):
            render(mode, {"mode": value})
    for text in (
        "INP:SHOR 1",
        "MODE NORM",
        "MODE BATTERY",
        "DYN:HIGH 1",
        "DYN:MODE?",
        "BAT 1",
        "BAT:STAT?",
        "OCP:ISET 1",
        "OPP:PSET 1",
        "*TRG",
        "PAR?",
        "PAR:NUM?",
        "PAR:IDENTITY?",
        "SYST:SENS ON",
        "CURR:SLEW 1",
        "VOLT:SLEW:RISE FAST",
        "RES:SLEW:FALL SLOW",
        "POW:SLEW:RISE NORM",
        "VOLT:ON 1",
        "VOLT:ON?",
        "VOLT:RANG 1",
        "CURR:RANG 1",
        "CURR:LIM 1",
        "*RST",
        "*SAV 1",
        "*RCL 1",
        "*CLS",
    ):
        with pytest.raises(CommandRefused, match="<unit>_") as exc:
            parse(catalog, text)
        assert exc.value.catalog


def test_verified_queries_match_the_probe_list_for_compact_and_none_for_oel85(catalog):
    assert catalog.queries_require_verification
    queries = {e.query.wire: e.query for e in catalog.entries if e.query}
    assert queries.keys() == COMPACT
    profiles = {"compact": COMPACT, "oel85": {"*IDN?"}}
    for wire, form in queries.items():
        assert not form.verified_on_bench
        parsed = parse(catalog, wire)
        assert parsed.form is form and render(form, parsed.args) == wire
        assert form.verified_by_profile.keys() == {
            p for p, allowed in profiles.items() if wire in allowed
        }
        for profile, allowed in profiles.items():
            if wire in allowed:
                records = form.verified_by_profile[profile]
                assert records.keys() == {wire}
                assert all(
                    s in records[wire] for s in ("2026-12-21", "OEL1520", "V1.5.0")
                )
                assert catalog.unverified(form, wire, profile) is None
                assert catalog.unverified(form, wire.lower(), profile)
                check_form("command_query", catalog, parsed, profile=profile)
            else:
                assert catalog.unverified(form, wire, profile)
                with pytest.raises(ToolError, match="isn't verified"):
                    check_form("command_query", catalog, parsed, profile=profile)


def test_safety_arguments_take_plain_decimals_with_bounds(catalog):
    # Compact family bounds (OWON OEL15&30&60 Series User Manual V1.0.5,
    # pp. 3 and 37). Limit trip settings to the same ceilings as the input, but for the
    # 320 W that a load came with, which have to go back.
    bounds = {"CURR": (0, 30), "VOLT": (0, 600), "POW": (0, 300), "RES": (0.05, 7500)}
    for wire in bounds.keys() | (ENERGIZE - {"INP"}):
        low, high = bounds[wire.split(":")[0]]
        high = 320 if wire == "POW:PROT" else high
        parsed = parse(catalog, f"{wire} 0.125")
        [arg] = parsed.form.args
        assert arg.safety and arg.type is ArgType.NUMBER and not arg.nr3
        assert (arg.min, arg.max) == (low, high)
        assert render(parsed.form, parsed.args) == f"{wire} 0.125"
        for value in (low, high):
            assert render(parsed.form, {arg.name: value}) == f"{wire} {value}"
        for value in (low - 0.01, high + 0.01):
            with pytest.raises(CommandRefused):
                render(parsed.form, {arg.name: value})
        for bad in ("MAX", "1e0", "1V", "NaN", "INF", low - 0.01, high + 0.01):
            with pytest.raises(CommandRefused):
                parse(catalog, f"{wire} {bad}")


def test_notes_fit_and_use_the_placeholder(catalog):
    assert 0 < len(catalog.notes) <= 300
    assert "<unit>_status" in catalog.notes and "<unit>_configure" in catalog.notes
    assert "load_" not in CATALOG.read_text()
    tools = {
        "status",
        "configure",
        "preview_input_on",
        "input_on",
        "input_off",
        "limits_lower",
        "limits_raise",
    }
    for entry in catalog.entries:
        reasons = [entry.refused]
        for form in (entry.set, entry.query):
            if form:
                reasons.extend((form.internal, form.refused))
        for reason in filter(None, reasons):
            names = re.findall(r"<unit>_(\w+)", reason)
            assert names and set(names) <= tools, reason
