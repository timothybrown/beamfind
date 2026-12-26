"""The catalog of the HP 34401A. The User's Guide (34401-90004, Edition 10) is the source of
its commands, so each one that can be sent names its page there."""

from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# Each setting that can be sent: by the driver alone, or by command_set too.
OURS = """FUNCtion VOLTage:DC:RANGe VOLTage:DC:RANGe:AUTO VOLTage:DC:NPLCycles
VOLTage:AC:RANGe VOLTage:AC:RANGe:AUTO RESistance:RANGe RESistance:RANGe:AUTO
RESistance:NPLCycles FRESistance:RANGe FRESistance:RANGe:AUTO FRESistance:NPLCycles
FREQuency:VOLTage:RANGe FREQuency:VOLTage:RANGe:AUTO PERiod:VOLTage:RANGe
PERiod:VOLTage:RANGe:AUTO TRIGger:SOURce TRIGger:COUNt TRIGger:DELay:AUTO
SAMPle:COUNt"""
DIRECT = """DETector:BANDwidth INPut:IMPedance:AUTO ZERO:AUTO FREQuency:APERture
PERiod:APERture CALCulate:STATe"""
NEVER = """MEAS:CURR:DC?|MEAS:VOLT:DC?|CONF:CURR:AC|CONF:VOLT:DC|CONF?|FUNC "CURR:DC"
FUNC "VOLT:DC"|CURR:DC:RANG 1|CURR:AC:RANG:AUTO ON|CURR:DC:NPLC 1|CURR:DC:RES 1E-6|INIT
READ?|FETC?|*TRG|TRIG:SOUR EXT|DATA:FEED RDG_STORE,""|*RST|*TST?|CAL?|CAL:VAL 1|DISP OFF
CALC:STAT ON|CALC:FUNC DB|CALC:NULL:OFFS 1|SYST:LOC|SYST:REM|SYST:RWL|L1|L2|L3"""


def test_what_can_be_sent_is_the_manuals_and_never_reaches_current():
    catalog = load_catalog(CATALOGS / "hp34401a.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "hp34401a.index.json")}
    sent: dict[tuple[str, bool], set[str]] = {}
    for entry in catalog.entries:
        assert entry.page == pages[entry.header]
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form and not (entry.refused or form.refused):
                assert form.effect is (
                    Effect.CONFIGURE if kind == "set" else Effect.PASSIVE
                )
                assert list(form.manual_by_profile["hp34401a"]) == [form.wire]
                sent.setdefault((kind, bool(form.internal)), set()).add(form.wire)
    assert sent["set", True] == set(OURS.split())
    assert sent["set", False] == set(DIRECT.split())
    assert sent["query", True] == {"READ?", "SYSTem:ERRor?"}
    for command in NEVER.replace("\n", "|").split("|"):
        tool = "command_query" if command.endswith("?") else "command_set"
        with pytest.raises(ToolError, match="wasn't sent"):
            _prepared(tool, catalog, "meter", command, None, "hp34401a", True)
