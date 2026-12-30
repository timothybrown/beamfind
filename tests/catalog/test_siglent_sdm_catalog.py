"""The catalog of Siglent's SDM3000 and SDM4000A meters. The programming guide EN02A is the
source of its commands, so each one that can be sent names its page there. The SDM4000A's have
their page in the SDM4000A Remote Manual EN01A instead."""

import re
from pathlib import Path

import pytest
from conftest import INTERNAL, FakeClock, sim_assumptions

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.siglent_sdm import SimSiglentSDM

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
SMALL, BIG = {"sdm3045x", "sdm3055", "sdm3055sc"}, {"sdm3065x", "sdm3065xsc"}
NEW_BIG = {"sdm4065a", "sdm4065asc"}
NEW = {"sdm4055a", "sdm4055asc", *NEW_BIG}
CARDS = {name for name in SMALL | BIG | NEW if name.endswith("sc")}
# Each setting that can be sent: by the driver alone, or by command_set too.
OURS = """FUNCtion VOLTage:DC:RANGe VOLTage:DC:RANGe:AUTO VOLTage:DC:NPLC
VOLTage:AC:RANGe VOLTage:AC:RANGe:AUTO RESistance:RANGe RESistance:RANGe:AUTO
RESistance:NPLC FRESistance:RANGe FRESistance:RANGe:AUTO FRESistance:NPLC
FREQuency:VOLTage:RANGe:AUTO
PERiod:VOLTage:RANGe:AUTO CURRent:DC:RANGe CURRent:DC:RANGe:AUTO CURRent:DC:NPLC
CURRent:AC:RANGe CURRent:AC:RANGe:AUTO CAPacitance:RANGe CAPacitance:RANGe:AUTO
TRIGger:SOURce TRIGger:COUNt TRIGger:DELay:AUTO SAMPle:COUNt SYSTem:LOCal"""
DIRECT = """VOLTage:DC:NULL:STATe VOLTage:AC:NULL:STATe RESistance:NULL:STATe
FRESistance:NULL:STATe FREQuency:NULL:STATe PERiod:NULL:STATe TEMPerature:NULL:STATe
CAPacitance:NULL:STATe CALCulate:SCALe:STATe VOLTage:DC:IMPedance VOLTage:FILTer
VOLTage:DC:AZ VOLTage:AC:BANDwidth RESistance:AZ FRESistance:AZ FREQuency:APERture
UNIT:TEMPerature CONTinuity:THReshold:VALue SYSTem:BEEPer:STATe CURRent:DC:NULL:STATe
CURRent:AC:NULL:STATe CURRent:FILTer CURRent:DC:AZ CURRent:AC:BANDwidth
FREQuency:VOLTage:RANGe PERiod:VOLTage:RANGe"""
ASKS = """*IDN FUNCtion VOLTage RESistance FRESistance FREQuency PERiod TEMPerature
CAPacitance CONTinuity CURRent UNIT CALCulate TRIGger SAMPle DATA OUTPut CONFigure SYSTem
ROUTe"""
# What only some of the models have.
ONLY = {
    "VOLTage:FILTer": SMALL,
    "CURRent:FILTer": SMALL,
    "CURRent:DC:AZ": BIG | NEW_BIG,
    "CURRent:AC:BANDwidth": BIG | NEW_BIG,
    "ROUTe:STATe": CARDS,
    "ROUTe:SCAN": CARDS,
    "VOLTage:DC:AZ": BIG | NEW_BIG,
    "RESistance:AZ": BIG | NEW_BIG,
    "FRESistance:AZ": BIG | NEW_BIG,
    "VOLTage:AC:BANDwidth": BIG | NEW_BIG,
    "FREQuency:APERture": BIG | NEW,
    "SYSTem:LOCal": NEW,
}
NEVER = """MEAS:CURR:DC?|MEAS:VOLT:DC?|CONF:CURR:AC|CONF:VOLT:DC|FUNC "CURR"|FUNC "VOLT"
CURR:DC:RANG 0.2|CURR:AC:RANG:AUTO ON|CURR:DC:NPLC 1|CURR:DC:NULL ON|INIT|ABOR|*TRG
READ?|DATA:LAST?|FETC?|R?|DATA:REM? 1|CALC:CLE|*RST|SYST:PRES|TRIG:SOUR EXT|TRIG:DEL 0
SAMP:COUN 2|VOLT:DC:RANG 2|VOLT:DC:NULL ON|CALC:SCAL ON|ROUT:SCAN ON|ROUT:STAR ON
ROUT:CHAN 1,ON,DCI,2A,SLOW|ROUT:CHAN? 1|ROUT:DATA? 1|ROUT:IMP 10M|ROUT:FUNC STEP
SYST:COMM:LAN:IPAD "192.0.2.9"|SYST:COMM:GPIB:ADDR 3|SYST:LOC|SYST:ERR?|ROUT:TERM?
SYST:LFR?"""


def test_what_can_be_sent_is_the_guides_for_that_model_and_never_reaches_too_far():
    """Not the card's relays, a reset, the stored readings and a measurement. Each
    simulated meter knows the guide's spellings, and not the catalog's."""
    catalog = load_catalog(CATALOGS / "siglent_sdm.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "siglent_sdm.index.json")}
    clock, sent = FakeClock(), {}
    names = ("SDM3045X", "SDM3055", "SDM3055-SC", "SDM3065X", "SDM3065X-SC")
    names += ("SDM4055A", "SDM4055A-SC", "SDM4065A", "SDM4065A-SC")
    sims = [SimSiglentSDM(name, clock=clock.monotonic) for name in names]
    refused: list[int] = []

    def goes(sim, form, value):
        parsed = parse(catalog, f"{form.wire} {value}".strip())
        sim._error = lambda code, words: refused.append(code)
        sim.handle(render(parsed.form, parsed.args).encode() + b"\n")
        clock.sleep(30)
        assert parsed.kind == "set" or sim.next_transfer(512), form.wire
        assert not {-113, -224} & {*refused}, form.wire

    for entry in catalog.entries:
        assert entry.page == pages[entry.header]
        for kind, effect in (("query", Effect.PASSIVE), ("set", Effect.CONFIGURE)):
            form = getattr(entry, kind)
            if not form or entry.refused or form.refused:
                continue
            assert form.effect is effect
            wire = form.wire.removesuffix("?")
            sent.setdefault((kind, bool(form.internal)), set()).add(wire)
            cited = form.manual_by_profile
            assert set(cited) == ONLY.get(wire, SMALL | BIG | NEW), wire
            for name, texts in cited.items():
                page = r"SDM4000A RM pp?\. \d.*" if name in NEW else f".*{entry.page}.*"
                assert all(re.fullmatch(page, cite) for cite in texts.values()), wire
            values = [""]
            for arg in form.args:
                bounds = [f"{v:.10g}" for v in (arg.min, arg.max) if v]
                values = arg.values or bounds or ['"VOLT"' if arg.max_len else "ON"]
            for sim, name in zip(sims, names):
                for value in values if name.lower().replace("-", "") in cited else ():
                    goes(sim, form, value)
    assert sent["set", True] == set(OURS.split())
    assert sent["set", False] == set(DIRECT.split())
    assert sent["query", True] == {"READ", "DATA:LAST"}
    assert {wire.split(":")[0] for wire in sent["query", False]} == set(ASKS.split())
    for command in NEVER.replace("\n", "|").split("|"):
        tool = "command_query" if "?" in command else "command_set"
        with pytest.raises(ToolError, match="wasn't sent"):
            _prepared(tool, catalog, "meter", command, None, "sdm3065xsc", True)
    for assumed in sim_assumptions("siglent_sdm"):
        assert "Not yet settled" in assumed and not INTERNAL.search(assumed), assumed
        assert "(p. " in assumed or "(pp. " in assumed or "uess" in assumed, assumed
