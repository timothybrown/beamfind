"""The catalog of Siglent's SDG2000X and SDG1000X. The programming guide PG02_E05C is the only
source of its commands."""

import re
from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import check_form
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.siglent_sdg import SimSiglentSDG

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# Each question with its page. {} is the channel's number.
QUERIES = {"*IDN?": 12, "*OPC?": 13, "C{}:OUTP?": 15, "C{}:BSWV?": 19, "C{}:MDWV?": 24}
QUERIES |= {"C{}:SWWV?": 26, "C{}:BTWV?": 48, "C{}:HARM?": 131, "C{}:CMBN?": 131}
QUERIES |= {"COUP?": 84, "MODE?": 132, "SCFG?": 57, "VOLTPRT?": 86}
# Each setting with its page, then values that it takes and some that it doesn't.
SETS = {
    "C{}:OUTP ": (15, "ON OFF", "1,LOAD,50 STANDBY"),
    "C{}:OUTP LOAD,": (15, "50 100000 HZ", "49 100001 INF 50,PLRT,NOR"),
    "C{}:OUTP PLRT,": (15, "NOR INVT", "INV NOR,LOAD,50"),
    "C{}:BSWV WVTP,": (
        17,
        "SINE SQUARE RAMP PULSE DC",
        "NOISE ARB PRBS IQ SINE,AMP,20",
    ),
    "C{}:BSWV FRQ,": (17, "0.000001 120000000", "0 120000001 1000,AMP,20 1e+06"),
    "C{}:BSWV AMP,": (18, "0.001 20", "0 20.1 -1 2,OFST,9"),
    "C{}:BSWV OFST,": (18, "-10 10", "-10.1 10.1"),
    "C{}:BSWV HLEV,": (18, "-10 10", "10.1 5,LLEV,-5"),
    "C{}:BSWV LLEV,": (18, "-10 10", "-10.1"),
    "C{}:BSWV PHSE,": (18, "0 360", "-1 361"),
    "C{}:BSWV SYM,": (18, "0 100", "101"),
    "C{}:BSWV DUTY,": (18, "0.001 99.999", "0 100"),
    "C{}:BSWV WIDTH,": (18, "0.0000000163 1000000", "0 0.0000000162 1.63e-08"),
    "C{}:BSWV RISE,": (18, "0.0000000084 22.4", "0 0.0000000083 8.4e-09"),
    "C{}:BSWV FALL,": (18, "0.0000000084 22.4", "0 0.0000000083 8.4e-09"),
    "C{}:BSWV DLY,": (18, "0 0.0000000001 1000000", "-1 1e-10"),
    "C{}:SWWV STATE,": (25, "ON OFF", "AUTO ON,TIME,1"),
    "C{}:SWWV START,": (25, "0.000001 120000000", "0 120000001 1,STOP,2"),
    "C{}:SWWV STOP,": (25, "0.000001 120000000", "0 1e+06"),
    "C{}:SWWV TIME,": (25, "0.001 500", "0.0009 500.1"),
    "C{}:SWWV SWMD,": (26, "LINE LOG", "STEP"),
    "C{}:SWWV DIR,": (26, "UP", "DOWN UP_DOWN"),
    "C{}:SWWV TRSR,": (26, "INT MAN", "EXT BUS"),
    "C{}:SWWV ": (26, "MTRIG", "TRMD,ON MTRIG,1 STATE"),
    "C{}:MDWV STATE,": (21, "ON OFF", "AUTO ON,FM"),
    "C{}:MDWV ": (21, "FM", "AM PM FSK STATE"),
    "C{}:MDWV FM,SRC,": (22, "INT", "EXT CH2"),
    "C{}:MDWV FM,MDSP,": (22, "SINE SQUARE TRIANGLE UPRAMP DNRAMP", "NOISE ARB"),
    "C{}:MDWV FM,FRQ,": (22, "0.001 1000000", "0 1000001 1e+03"),
    "C{}:MDWV FM,DEVI,": (22, "0 60000000", "-1 60000001 5,FRQ,5"),
    "C{}:BTWV STATE,": (47, "ON OFF", "AUTO ON,TIME,1"),
    "C{}:BTWV TIME,": (47, "1 1000000", "0 1000001 INF 1.5"),
    "C{}:BTWV COUNT,": (47, "1", "0 2"),
    "C{}:BTWV DLAY,": (47, "0", "1 0.000001"),
    "C{}:BTWV PRD,": (47, "0.000001 1000", "0 0.0000009 1000.1 1e-03"),
    "C{}:BTWV TRSR,": (47, "INT MAN", "EXT"),
    "C{}:BTWV GATE_NCYC,": (47, "NCYC", "GATE"),
    "C{}:BTWV STPS,": (47, "0", "90 0.1"),
    "C{}:BTWV ": (47, "MTRIG", "DLAY,1 PLRT,NEG TRMD,RISE STATE"),
}
REFUSED = {
    "*RST": "every setting of both",
    "COUP TRACE,ON": "one channel changes the other",
    "C1:CMBN ON": "both channels' signals",
    "PACP C2,C1": "switch the other output too",
    "MODE INDEPENDENT": "both channels run",
    "EQPHASE": "both channels' waveforms again",
    "C1:HARM HARMSTATE,ON": "above the amplitude",
    "C1:BSWV MAX_OUTPUT_AMP,5": "MAX_OUTPUT_AMP",
    "C1:BSWV STDEV,1": "no noise",
    "C1:WVDT WVNM,A": "blocked one",
    "WVDT? USER,A": "stored waveforms",
    "C1:ARWV INDEX,2": "how high",
    "C1:ARWV?": "how high",
    "SCFG LAST": "starts with",
    "VOLTPRT OFF": "protection away",
    "KEY OFF": "lock the Output keys",
    "VKEY VALUE,153,STATE,1": "turn an output on",
    "CASCADE STATE,ON,MODE,SLAVE": "another generator",
    "C1:SYNC ON": "doesn't watch",
    "ROSC 10MOUT,ON": "doesn't watch",
    "SYST:COMM:LAN:IPAD A": "cut the link",
    "SYST:COMM:LAN:SMAS A": "cut the link",
    "SYST:COMM:LAN:GAT A": "cut the link",
    # A pattern's first word can't have an underscore, and the last one isn't in the guide.
    "C1:NOISE_ADD STATE,ON": "not catalogued",
    "OUT_BOTHCH ON": "not catalogued",
    "SYST:ERR?": "not catalogued",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "siglent_sdg.json")


def test_each_command_has_its_page_and_only_a_question_can_be_sent_directly(catalog):
    sim = SimSiglentSDG(clock=lambda: 0.0)
    sim.loses = False
    pages = {text.format(n): page for text, page in QUERIES.items() for n in (1, 2)}
    settings = []
    for head, (page, good, _) in SETS.items():
        pages |= {head.format(n).strip(): page for n in (1, 2)}
        settings += [head.format(n) + value for value in good.split() for n in (1, 2)]
    for text in (*(text for text in pages if "?" in text), *settings):
        parsed = parse(catalog, text)
        form = parsed.form
        assert render(form, parsed.args) == text
        for profile in ("sdg2000x", "sdg1000x"):
            assert catalog.unverified(form, text, profile, manual=True) is None
        sim.handle(text.encode())
        assert sim.log[-1].kind != "unknown", text
        switch = re.fullmatch("C[12]:OUTP (ON|OFF)", text)
        effect = Effect.ENERGIZE if switch else Effect.CONFIGURE
        assert form.effect is (Effect.PASSIVE if "?" in text else effect), text
        if "?" in text and "HARM" not in text:
            check_form("command_query", catalog, parsed, "gen", manual=True)
            continue
        for tool in ("command_query", "command_set", "command_live"):
            with pytest.raises(ToolError, match="gen_"):
                check_form(tool, catalog, parsed, "gen", manual=True)
    # Those are all, each on its page, for both series.
    cited = {"sdg2000x": {}, "sdg1000x": {}}
    for entry in catalog.entries:
        for form in filter(None, (entry.set, entry.query)):
            for profile, texts in form.manual_by_profile.items():
                cited[profile] |= texts
    named = {text: f"SDG PG02_E05C p. {page}" for text, page in pages.items()}
    assert cited == {"sdg2000x": named, "sdg1000x": named}
    index = {e.header: e for e in load_index(CATALOGS / "siglent_sdg.index.json")}
    for entry in catalog.entries:
        listed = index[entry.header]
        assert (entry.page, entry.group) == (listed.page, listed.group)


def test_a_setting_takes_one_value_within_its_range(catalog):
    for head, (_, _, bad) in SETS.items():
        for value in bad.split():
            with pytest.raises(CommandRefused):
                parse(catalog, head.format(1) + value)
    forms = [entry.set for entry in catalog.entries if entry.set]
    levels = {arg.name for form in forms for arg in form.args if arg.safety}
    assert levels == {"amplitude", "offset", "high", "low"}


def test_what_is_never_sent_says_why(catalog):
    for text, why in REFUSED.items():
        with pytest.raises(CommandRefused, match=why) as refused:
            parse(catalog, text)
        assert refused.value.catalog is ("not catalogued" not in why), text
