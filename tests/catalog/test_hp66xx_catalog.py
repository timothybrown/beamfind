"""The catalog of HP's and Agilent's 663xB, 66332A and 661xC. Their programming guide
5962-8198 is the only source of its commands."""

import re
from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import check_form
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.hp66xx import SimHP66xx

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
NR3 = r"\+\d\.\d{5}E[+-]\d+"
# Each question with its page and what a 6632B answers after the sets below.
QUERIES = {
    "*IDN?": ("70", r"HEWLETT-PACKARD,6632B,0,A\.01\.04"),
    "*OPT?": ("71", "760"),
    "OUTPut?": ("55", "0"),
    "VOLTage?": ("59", r"\+5\.01000E\+0"),
    "CURRent?": ("58", r"\+1\.23000E-1"),
    "VOLTage:PROTection?": ("60", r"\+2\.00000E\+1"),
    "CURRent:PROTection:STATe?": ("58", "1"),
    "OUTPut:PROTection:DELay?": ("56", NR3),
    "STATus:OPERation:CONDition?": ("61", r"\+0"),
    "STATus:QUEStionable:CONDition?": ("63", r"\+0"),
    "MEASure:VOLTage?": ("50", NR3),
    "MEASure:CURRent?": ("48", NR3),
    "OUTPut:PON:STATe?": ("56", "RST"),
    "OUTPut:RI:MODE?": ("57", "LATC"),
    "OUTPut:RELay:POLarity?": ("57", "NORM"),
    "VOLTage:ALC:BANDwidth?": ("60", NR3),
    "VOLTage:TRIGgered?": ("60", NR3),
    "CURRent:TRIGgered?": ("58", NR3),
    "SYSTem:LANGuage?": ("69", "SCPI"),
    "SYSTem:VERSion?": ("69", r"1995\.0"),
}
# What only the driver sends, with its page, its effect and the most that it takes.
SETS = {
    "VOLTage 5.01": ("59", Effect.CONFIGURE, 102.38),
    "CURRent 0.123": ("58", Effect.CONFIGURE, 10.237),
    "VOLTage:PROTection 20": ("60", Effect.ENERGIZE, 110),
    "CURRent:PROTection:STATe ON": ("58", Effect.ENERGIZE),
    "OUTPut ON": ("55", Effect.ENERGIZE),
    "OUTPut OFF": ("55", Effect.ENERGIZE),
}
# What could turn power on, change it or cut the link, and a word of the reason.
REFUSED = {
    "OUTP:PROT:CLE": "can turn the output on",
    "*RCL 0": "can turn the output on",
    "*SAV 0": "wake up with",
    "*RST": "shutoffs included",
    "INIT:SEQ1": "trigger",
    "TRIG:TRAN": "trigger",
    "*TRG": "trigger",
    "VOLT:TRIG 5": "trigger",
    "SYST:LANG COMP": "the output wakes up on",
    "OUTP:PON:STAT RCL0": "wake up with its output on",
    "OUTP:RI:MODE LIVE": "can then switch the output",
    "OUTP:REL:POL REV": "swaps plus and minus",
    "OUTP:REL ON": "moves the relays",
    "OUTP:PROT:DEL 1": "when the over-current shutoff acts",
    "SYST:LOC": "here it's an error",
    "CAL:STAT ON": "calibration",
    "*TST?": "can move the output",
}


def said(sim, text):
    """What the supply answers to a message, or None."""
    sim.hear(f"{text}\n".encode(), True)
    if not text.partition(" ")[0].endswith("?"):
        return None
    answer = sim.say(256, 5)
    return None if answer is None else answer[1].decode().removesuffix("\n")


def test_what_goes_out_has_its_page_and_is_taken_and_the_rest_is_refused():
    catalog = load_catalog(CATALOGS / "hp66xx.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "hp66xx.index.json")}
    sim = SimHP66xx(options="760", clock=FakeClock().monotonic)
    for text in (*SETS, *QUERIES):
        parsed = parse(catalog, text)
        form = parsed.form
        assert render(form, parsed.args) == text
        assert catalog.unverified(form, text, "b", manual=True) is None
        entry = next(e for e in catalog.entries if form in (e.set, e.query))
        assert entry.page == pages[entry.header] == (SETS | QUERIES)[text][0], text
        if text in SETS:
            _, effect, *top = SETS[text]
            assert form.effect is effect
            assert [arg.max for arg in form.args if arg.safety] == top
            for tool in ("command_set", "command_live"):
                with pytest.raises(ToolError):
                    check_form(tool, catalog, parsed, "psu")
            said(sim, text)
            continue
        assert form.effect is Effect.PASSIVE
        check_form("command_query", catalog, parsed, manual=True)
        assert re.fullmatch(QUERIES[text][1], said(sim, text)), text
    assert not sim.errors and not sim.now.output
    for text, why in REFUSED.items():
        with pytest.raises(CommandRefused, match=why) as refused:
            parse(catalog, text)
        assert refused.value.catalog
    # A C model has no switch for its capacitor.
    band = parse(catalog, "VOLT:ALC:BAND?")
    assert catalog.unverified(band.form, "VOLTage:ALC:BANDwidth?", "c", manual=True)
