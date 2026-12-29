"""The catalog of Keithley's 2000. The User's Manual 2000-900-01 Rev. F is the source of its
commands, so each one that can be sent names its page there."""

from pathlib import Path

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.keithley2000 import Sim2000

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
ANALOG = "VOLTage:DC VOLTage:AC CURRent:DC CURRent:AC RESistance FRESistance"
# Each setting that can be sent: by the driver alone, or by command_set too.
OURS = {f"{f}:{t}" for f in ANALOG.split() for t in ("RANGe", "RANGe:AUTO")}
OURS |= {f"{f}:NPLCycles" for f in ANALOG.split() if f[-3:] != ":AC"}
OURS |= {"FUNCtion", "INITiate:CONTinuous", "TRIGger:SOURce", "TRIGger:DELay:AUTO"}
OURS |= {"SAMPle:COUNt"}
FILTERED = (*ANALOG.split(), "TEMPerature")
DIRECT = {f"{f}:AVERage:{t}" for f in FILTERED for t in ("STATe", "TCONtrol", "COUNt")}
DIRECT |= {f"{f}:REFerence:STATe" for f in (*FILTERED, "FREQuency", "PERiod")}
DIRECT |= {f"{f}:THReshold:VOLTage:RANGe" for f in ("FREQuency", "PERiod")}
MORE = """FREQuency:APERture PERiod:APERture VOLTage:AC:DETector:BANDwidth
CURRent:AC:DETector:BANDwidth TEMPerature:NPLCycles UNIT:TEMPerature
TEMPerature:TCouple:TYPE DIODe:CURRent:RANGe CONTinuity:THReshold UNIT:VOLTage:DC
UNIT:VOLTage:AC HOLD:STATe CALCulate:STATe SYSTem:BEEPer:STATe"""
DIRECT |= set(MORE.split())
ASKS = """*IDN *OPT FUNCtion VOLTage RESistance FRESistance FREQuency PERiod TEMPerature
CONTinuity DIODe CURRent UNIT CALCulate TRIGger SAMPle INITiate HOLD FORMat SYSTem ROUTe"""
NEVER = """FUNC "CURR:DC"|FUNC "VOLT"|CURR:DC:RANG 0.01|CURR:RANG:AUTO ON|CURR:AC:NPLC 1
CURR:REF:ACQ|CURR:REF 1|ROUT:CLOS (@2)|ROUT:OPEN:ALL|ROUT:MULT:CLOS (@11)
ROUT:MULT:OPEN (@1)|ROUT:SCAN (@1:3)|ROUT:SCAN:EXT (@1:3)|ROUT:SCAN:LSEL NONE|INIT|ABOR
INIT:CONT ON|INIT:CONT OFF|TRIG:SIGN|*TRG|READ?|FETC?|DATA?|DATA:FRES?|CALC:DATA?|MEAS?
MEAS:VOLT:DC?|MEAS:CURR?|CONF:CURR|CONF:VOLT:DC|*OPC|*OPC?|*WAI|*RST|*RCL 0|*SAV 0|*TST?|*CLS
SYST:PRES|SYST:POS RST|SYST:KEY 26|SYST:LOC|SYST:REM|SYST:RWL|SYST:AZER:STAT OFF|SYST:ERR?
SYST:CLE|DISP:ENAB OFF|VOLT:REF:ACQ|VOLT:REF:STAT ON|VOLT:REF 1|UNIT:VOLT:DC DB|HOLD:STAT ON
CALC:STAT ON|CALC:KMAT:PERC:ACQ|TRAC:CLE|TRAC:DATA?|STAT:QUE?|STAT:PRES|TRIG:SOUR EXT
TRIG:DEL 5|SAMP:COUN 2|VOLT:RANG 10|SENS:VOLT:DC:RANG:AUTO ON|OUTP ON|FORM:ELEM READ"""


def test_what_can_be_sent_is_the_manuals_and_never_reaches_too_far():
    """Not a relay, a key, a scan, the setups and a measurement. The simulated meter
    knows the manual's spellings, and not the catalog's."""
    catalog = load_catalog(CATALOGS / "keithley2000.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "keithley2000.index.json")}
    clock, sent = FakeClock(), {}
    sim = Sim2000(clock=clock.monotonic)
    sim.card = True

    def goes(form, value):
        parsed = parse(catalog, f"{form.wire} {value}".strip())
        sim.hear(render(parsed.form, parsed.args).encode() + b"\n", True)
        clock.sleep(30)
        assert parsed.kind == "set" or sim.say(512, 0), form.wire
        assert not sim.errors and not sim.moved, form.wire

    for entry in catalog.entries:
        assert entry.page == pages[entry.header]
        for kind, effect in (("query", Effect.PASSIVE), ("set", Effect.CONFIGURE)):
            form = getattr(entry, kind)
            if not form or entry.refused or form.refused:
                continue
            assert form.effect is effect
            wire = form.wire.removesuffix("?")
            sent.setdefault((kind, bool(form.internal)), set()).add(wire)
            [cited] = form.manual_by_profile["keithley2000"].values()
            assert set(form.manual_by_profile) == {"keithley2000"}
            assert entry.page in cited
            values = [""]
            for arg in form.args:
                bounds = [f"{v:.10g}" for v in (arg.min, arg.max) if v]
                values = arg.values or bounds or ['"VOLT:DC"' if arg.max_len else "ON"]
            for value in values:
                goes(form, value)
    assert sent["set", True] == OURS
    assert sent["set", False] == DIRECT
    assert sent["query", True] == {"SYSTem:ERRor", "DATA:FRESh"}
    assert {wire.split(":")[0] for wire in sent["query", False]} == set(ASKS.split())
    for command in NEVER.replace("\n", "|").split("|"):
        tool = "command_query" if "?" in command else "command_set"
        with pytest.raises(ToolError, match="wasn't sent"):
            _prepared(tool, catalog, "meter", command, None, "keithley2000", True)
    for assumed in sim_assumptions("keithley2000"):
        assert "Not yet settled" in assumed and not INTERNAL.search(assumed), assumed
        assert "(p. " in assumed or "(pp. " in assumed or "uess" in assumed, assumed
