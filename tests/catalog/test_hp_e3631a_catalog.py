"""The catalog of HP's and Agilent's E3631A. Its User's Guide E3631-90002 is the only source
of its commands."""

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
from beamfind.sim.hp_e3631a import SimE3631A

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
REGISTER = "STATus:QUEStionable:INSTrument:ISUMmary{}:CONDition?"
# Each question with its page and what the supply answers after the settings below, which
# leave N25V selected and everything off.
QUERIES = {
    "*IDN?": ("104", "HEWLETT-PACKARD,E3631A,0,2.1-5.0-1.0"),
    "OUTPut?": ("96", "0"),
    "OUTPut:TRACk?": ("96", "0"),
    "INSTrument?": ("93", "N25V"),
    "VOLTage?": ("97", "-1.20000000E+01"),
    "CURRent?": ("96", "+1.23000000E-01"),
    "VOLTage:TRIGgered?": ("98", "+0.00000000E+00"),
    "CURRent:TRIGgered?": ("97", "+1.00000000E+00"),
    "APPLy? P6V": ("92", '"0.000000,5.000000"'),
    "APPLy? P25V": ("92", '"0.000000,1.000000"'),
    "APPLy? N25V": ("92", '"-12.000000,0.123000"'),
    "MEASure:VOLTage? P6V": ("95", "-5.00000000E-01"),
    "MEASure:VOLTage? P25V": ("95", "-5.00000000E-01"),
    "MEASure:VOLTage? N25V": ("95", "+5.00000000E-01"),
    "MEASure:CURRent? P6V": ("95", "+0.00000000E+00"),
    "MEASure:CURRent? P25V": ("95", "+0.00000000E+00"),
    "MEASure:CURRent? N25V": ("95", "+0.00000000E+00"),
    **{REGISTER.format(n): ("121", "+0") for n in (1, 2, 3)},
    "INSTrument:COUPle?": ("94", "NONE"),
    "TRIGger:SOURce?": ("101", "BUS"),
    "TRIGger:DELay?": ("101", "+0.00000000E+00"),
    "SYSTem:VERSion?": ("104", "1995.0"),
}
# What only the driver sends, with its page, its effect and the least and most that it takes.
SETS = {
    "INSTrument P6V": ("93", Effect.CONFIGURE),
    "INSTrument P25V": ("93", Effect.CONFIGURE),
    "INSTrument N25V": ("93", Effect.CONFIGURE),
    "VOLTage -12": ("97", Effect.CONFIGURE, (-25.75, 25.75)),
    "CURRent 0.123": ("96", Effect.CONFIGURE, (0, 5.15)),
    "OUTPut ON": ("96", Effect.ENERGIZE),
    "OUTPut OFF": ("96", Effect.ENERGIZE),
    "SYSTem:ERRor?": ("103", Effect.CONFIGURE),  # it takes the error off the list
    "SYSTem:REMote": ("108", Effect.CONFIGURE),
    "SYSTem:LOCal": ("108", Effect.CONFIGURE),
}
# What could turn power on, change it or lock the panel, and a word of the reason.
REFUSED = {
    "*RCL 1": "can turn the outputs on",
    "*SAV 1": "may recall at the panel",
    "*RST": "puts every setting back",
    **dict.fromkeys(("*TRG", "INIT", "TRIG:SOUR IMM", "TRIG:DEL 5"), "trigger changes"),
    **dict.fromkeys(("VOLT:TRIG 5", "CURR:TRIG 1", "INST:COUP ALL"), "trigger changes"),
    "OUTP:TRAC ON": "changes the other too",
    "APPL P6V,5,1": "volts and amps in one",
    "SYST:RWL": "locks the panel's Local key",
    "*WAI": "holds up every later command",
    "*OPC?": "as long as a trigger waits",
    **dict.fromkeys(("CAL:VOLT 5", "CAL:SEC:STAT OFF"), "calibrating"),
    "*TST?": "tries the outputs",
    "INST:NSEL 1": "by its name",
    "*CLS": "empty a register",
}


def said(sim, text):
    """What the supply answers to a message, or None."""
    sim.hear(f"{text}\n".encode(), True)
    if not text.partition(" ")[0].endswith("?"):
        return None
    answer = sim.say(256, 5)
    return None if answer is None else answer[1].decode().removesuffix("\n")


def test_what_goes_out_has_its_page_and_is_taken_as_what_it_is():
    catalog = load_catalog(CATALOGS / "hp_e3631a.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "hp_e3631a.index.json")}
    sim = SimE3631A(clock=FakeClock().monotonic)
    for text in (*SETS, *QUERIES):
        parsed = parse(catalog, text)
        form, entry = parsed.form, parsed.entry
        assert render(form, parsed.args) == text
        assert catalog.unverified(form, text, "e3631a", manual=True) is None
        assert entry.page == pages[entry.header] == (SETS | QUERIES)[text][0], text
        if text in QUERIES:
            assert form.effect is Effect.PASSIVE
            check_form("command_query", catalog, parsed, manual=True)
            assert said(sim, text) == QUERIES[text][1], text
            continue
        _, effect, *bounds = SETS[text]
        assert form.effect is effect, text
        assert [(arg.min, arg.max) for arg in form.args if arg.safety] == bounds
        for tool in ("command_set", "command_live"):
            with pytest.raises(ToolError):
                check_form(tool, catalog, parsed, "psu")
        said(sim, text)
    assert not sim.now.output
    # It's behind an adapter here, and those two are for a serial line.
    assert sim.errors == [514, 514]


@pytest.mark.parametrize(("text", "why"), REFUSED.items())
def test_what_never_goes_out_says_why(text, why):
    with pytest.raises(CommandRefused, match=re.escape(why)) as refused:
        parse(load_catalog(CATALOGS / "hp_e3631a.json"), text)
    assert refused.value.catalog
