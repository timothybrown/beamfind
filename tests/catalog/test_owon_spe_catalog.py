"""The catalog of OWON's SPE supplies, whose programming manual is its only source."""

from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import check_form
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.owon_spe import SimOwonSPE

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# Each question with its page, and the answer after the sets below.
QUERIES = {
    "*IDN?": ("4", "OWON,SPE6103,1234567,FV:V5.2.0"),
    "MEAS:VOLT?": ("5", "0.000"),
    "MEAS:CURR?": ("5", "0.000"),
    "MEAS:POW?": ("6", "0.000"),
    "MEAS:ALL?": ("6", "0.000,0.000"),
    "MEAS:ALL:INFO?": ("6", "0.000,0.000,0.000,OFF,OFF,OFF,0"),
    "OUTP?": ("7", "OFF"),
    "CURR?": ("8", "2.225"),
    "CURR:LIM?": ("8", "3.500"),
    "VOLT?": ("9", "20.500"),
    "VOLT:LIM?": ("9", "24.000"),
}
# What only the driver sends, with its page, its effect and the most that it takes.
SETS = {
    "CURR 2.225": ("8", Effect.CONFIGURE, 10),
    "CURR:LIM 3.5": ("8", Effect.ENERGIZE, 10),
    "VOLT 20.5": ("9", Effect.CONFIGURE, 60),
    "VOLT:LIM 24": ("9", Effect.ENERGIZE, 60),
    "OUTP OFF": ("7", Effect.ENERGIZE),
}
REFUSED = {
    "*RST": "nobody says",
    "SYSTem:LOCal": "keys",
    "SYSTem:REMote": "locks the keys",
}


def test_what_goes_out_has_its_page_and_is_taken_and_the_rest_is_refused():
    catalog = load_catalog(CATALOGS / "owon_spe.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "owon_spe.index.json")}
    clock = FakeClock()
    sim, found = SimOwonSPE(clock=clock.monotonic), {}

    def said(text):
        clock.sleep(1)
        sim.receive_bytes(f"{text}\n".encode(), clock.monotonic())
        clock.sleep(0.2)
        return b"".join(byte for _, _, byte in sorted(sim._sent)).decode()

    for text in (*SETS, *QUERIES):
        parsed = parse(catalog, text)
        form = parsed.form
        assert render(form, parsed.args) == text
        assert catalog.unverified(form, text, "spe", manual=True) is None
        found |= form.manual_by_profile["spe"]
        sim._sent.clear()
        if text in QUERIES:
            assert form.effect is Effect.PASSIVE
            check_form("command_query", catalog, parsed, manual=True)
            assert said(text) == QUERIES[text][1] + "\r\n"
            continue
        _, effect, *top = SETS[text]
        assert form.effect is effect and said(text) == ""
        limits = [(arg.min, arg.max, arg.safety) for arg in form.args if arg.max]
        assert limits == [(0, most, True) for most in top]
        for tool in ("command_set", "command_live"):
            with pytest.raises(ToolError, match="output_on|psu_configure"):
                check_form(tool, catalog, parsed, "psu")
    # Those are all, and each is on the page that the index gives.
    rows = [(text, row[0]) for text, row in (SETS | QUERIES).items()]
    assert found == {text.split(" ")[0]: f"OWON PM p. {page}" for text, page in rows}
    assert {entry.header: entry.page for entry in catalog.entries} == pages
    for text, why in REFUSED.items():
        with pytest.raises(CommandRefused, match=why):
            parse(catalog, text)
    assert {e.header for e in catalog.entries if e.refused} == REFUSED.keys()
