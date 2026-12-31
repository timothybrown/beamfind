"""The catalog of Fluke's 8845A and 8846A. Their Programmers Manual (Rev. 3, 3/11) is the source
of its commands, so each one that can be sent names its page there."""

from pathlib import Path

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.fluke8846a import SimLine8846A

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
DIRECT = """DETector:BANDwidth INPut:IMPedance:AUTO ZERO:AUTO FREQuency:APERture
PERiod:APERture CALCulate:STATe CALCulate:KMATh:STATe FREQuency:VOLTage:RANGe
PERiod:VOLTage:RANGe"""
# What the 34401A has too, and what only these have.
NEVER = """MEAS:CURR:DC?|CONF:CURR:AC|CONF?|FUNC "CURR:DC"|CURR:DC:RANG 1|INIT|READ?|FETC?
FETC2?|FETC3?|FUNC2?|FUNC2 "NONE"|TRIG:SOUR EXT|*RST|*TST?|CAL?|CAL:DATE 1|DISP OFF|L2|L3
CALC:STAT ON|CALC:KMAT:STAT ON|CALC:KMAT:MMF 2|CALC:NULL:OFFS 1|IDN ON|CAP:RANG 1
SYST:LOC|SYST:REM|SYST:RWL|SYST:DATE 10/25/2007|UNIT:TEMP F"""


def test_what_can_be_sent_is_the_manuals():
    """The simulated meter knows the manual's spellings and not the catalog's, so one that
    isn't the manual's gives an error there."""
    catalog = load_catalog(CATALOGS / "fluke8846a.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "fluke8846a.index.json")}
    clock, direct = FakeClock(), set()
    sim = SimLine8846A(clock.monotonic)

    def goes(form, text):
        parsed = parse(catalog, f"{form.wire} {text}".strip())
        sim.remote = True
        sim.hear(render(parsed.form, parsed.args).encode() + b"\n", True)
        clock.sleep(30)
        assert parsed.kind == "set" or sim.say(512, 0) is not None, form.wire
        assert not sim.errors, (form.wire, text, sim.errors)

    for entry in catalog.entries:
        assert entry.page == pages[entry.header]
        for kind in ("query", "set"):
            form = getattr(entry, kind)
            if not form or entry.refused or form.refused:
                continue
            effect = {"set": Effect.CONFIGURE, "query": Effect.PASSIVE}[kind]
            assert form.effect is effect
            assert list(form.manual_by_profile["fluke8846a"]) == [form.wire]
            if kind == "set" and not form.internal:
                direct.add(form.wire)
            for arg in form.args:
                values = arg.values or [f"{v:.10g}" for v in (arg.min, arg.max) if v]
                for value in values or ['"VOLT:DC"', '"CONT"']:
                    goes(form, value)
            if not form.args:
                goes(form, "")
    assert direct == set(DIRECT.split())
    for command in NEVER.replace("\n", "|").split("|"):
        tool = "command_query" if command.endswith("?") else "command_set"
        with pytest.raises(ToolError, match="wasn't sent"):
            _prepared(tool, catalog, "meter", command, None, "fluke8846a", True)
    for assumed in sim_assumptions("fluke8846a"):
        assert "Not yet settled" in assumed and not INTERNAL.search(assumed), assumed
        assert "(p. " in assumed or "(U p" in assumed or "uess" in assumed, assumed
