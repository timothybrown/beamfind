"""The catalog of the HP 34401A. The User's Guide (34401-90004, Edition 10) is the source of
its commands, so each one that can be sent names its page there."""

from pathlib import Path

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.hp34401a import SimLine34401A

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# Each setting that can be sent: by the driver alone, or by command_set too.
OURS = """FUNCtion VOLTage:DC:RANGe VOLTage:DC:RANGe:AUTO VOLTage:DC:NPLCycles
VOLTage:AC:RANGe VOLTage:AC:RANGe:AUTO RESistance:RANGe RESistance:RANGe:AUTO
RESistance:NPLCycles FRESistance:RANGe FRESistance:RANGe:AUTO FRESistance:NPLCycles
CURRent:DC:RANGe CURRent:DC:RANGe:AUTO CURRent:DC:NPLCycles CURRent:AC:RANGe
CURRent:AC:RANGe:AUTO FREQuency:VOLTage:RANGe:AUTO
PERiod:VOLTage:RANGe:AUTO TRIGger:SOURce TRIGger:COUNt
TRIGger:DELay:AUTO SAMPle:COUNt SYSTem:REMote SYSTem:LOCal"""
DIRECT = """DETector:BANDwidth INPut:IMPedance:AUTO ZERO:AUTO FREQuency:APERture
PERiod:APERture CALCulate:STATe
FREQuency:VOLTage:RANGe PERiod:VOLTage:RANGe"""
NEVER = """MEAS:CURR:DC?|MEAS:VOLT:DC?|CONF:CURR:AC|CONF:VOLT:DC|CONF?|FUNC "CURR:DC"
FUNC "VOLT:DC"|CURR:DC:RANG 1|CURR:AC:RANG:AUTO ON|CURR:DC:NPLC 1|CURR:DC:RES 1E-6|INIT
READ?|FETC?|*TRG|TRIG:SOUR EXT|DATA:FEED RDG_STORE,""|*RST|*TST?|CAL?|CAL:VAL 1|DISP OFF
CALC:STAT ON|CALC:FUNC DB|CALC:NULL:OFFS 1|SYST:LOC|SYST:REM|SYST:RWL|L1|L2|L3"""


def test_what_can_be_sent_is_the_manuals():
    """The simulated meter knows the manual's spellings and not the catalog's, so one that
    isn't the manual's gives an error there."""
    catalog = load_catalog(CATALOGS / "hp34401a.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "hp34401a.index.json")}
    clock, sent = FakeClock(), {}
    sim = SimLine34401A(clock.monotonic)  # which knows the two of RS-232 too

    def goes(form, text):
        parsed = parse(catalog, f"{form.wire} {text}".strip())
        sim.remote = True
        sim.hear(render(parsed.form, parsed.args).encode() + b"\n", True)
        clock.sleep(30)
        assert parsed.kind == "set" or sim.say(512, 0) is not None, form.wire
        assert not sim.errors, form.wire

    for entry in catalog.entries:
        assert entry.page == pages[entry.header]
        for kind in ("query", "set"):
            form = getattr(entry, kind)
            if not form or entry.refused or form.refused:
                continue
            effect = {"set": Effect.CONFIGURE, "query": Effect.PASSIVE}[kind]
            assert form.effect is effect
            assert list(form.manual_by_profile["hp34401a"]) == [form.wire]
            sent.setdefault((kind, bool(form.internal)), set()).add(form.wire)
            for arg in form.args:
                values = arg.values or [f"{v:.10g}" for v in (arg.min, arg.max) if v]
                for value in values or ['"VOLT:DC"', '"CONT"']:
                    goes(form, value)
            if not form.args:
                goes(form, "")
    assert sent["set", True] == set(OURS.split())
    assert sent["set", False] == set(DIRECT.split())
    assert sent["query", True] == {"READ?", "SYSTem:ERRor?"}
    for command in NEVER.replace("\n", "|").split("|"):
        tool = "command_query" if command.endswith("?") else "command_set"
        with pytest.raises(ToolError, match="wasn't sent"):
            _prepared(tool, catalog, "meter", command, None, "hp34401a", True)
    for assumed in sim_assumptions("hp34401a"):
        assert "Not yet settled" in assumed and not INTERNAL.search(assumed), assumed
        assert "(p. " in assumed or "(pp. " in assumed or "uess" in assumed, assumed
