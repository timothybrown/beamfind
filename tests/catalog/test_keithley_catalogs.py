"""The catalogs of Keithley's 197 and 195 families. Their manuals are the only sources of the
commands: 1973-901-01 Rev C and, for the 175, 1753-901-01 Rev E, and 195A-901-01 Rev F and,
for the 195, 195-901-01 Rev C."""

from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# Of both: the calibration and its storage, what changes how a reply ends or looks, service
# requests, stored readings, and triggers that Beamfind can't give.
NEVER = "V1.9 V1.9X L0 L0X L1 L1X K0 K1 Y0 M1 M33 B1 G1 T2 T3 T4 T5"
FAMILIES = {
    "keithley197": (
        "R0 R1 R2 R3 R4 R5 Z0 Z1 D0 D1 G0 T0 X",
        "B0 R6 F3 F4 H1 J1 Q1 T1",  # T1 can freeze a 197A
        {"keithley197": "1973-901-01", "keithley175": "1753-901-01"},
    ),
    "keithley195": (
        """F0 F1 F2 R0 R1 R2 R3 R4 R5 R6 R7 S0 S1 S2 S3 S4 S5 S6 S7 S8 S9 P0 P1 Z0 Z1 B0 G4
        T0 T1 X""",
        # Current and temperature, a key press, the self-test, the display, the buffer, the
        # multiplexer and the delay
        "F3 F4 F5 F6 F3X H2 H2X J1 DX D1 Q01 A1 W250 P2 P3 T6 T7 U1 U5",
        {"keithley195a": "195A-901-01", "keithley195": "195-901-01"},
    ),
}


@pytest.mark.parametrize("family", FAMILIES)
def test_nothing_reaches_the_calibration_and_only_the_status_word_is_asked_for(family):
    codes, never, manuals = FAMILIES[family]
    catalog = load_catalog(CATALOGS / f"{family}.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / f"{family}.index.json")}
    assert {e.header: e.page for e in catalog.entries} == pages
    sets = {e.set.wire: e.set for e in catalog.entries if e.set}
    asks = {e.query.wire: e.query for e in catalog.entries if e.query}
    assert [*sets] == codes.split() and [*asks] == ["U0X"]
    for wire, form in (sets | asks).items():
        assert form.effect is (Effect.PASSIVE if wire == "U0X" else Effect.CONFIGURE)
        assert form.internal and form.manual_by_profile.keys() == manuals.keys()
        for profile, manual in manuals.items():  # each its own manual's page
            [(text, page)] = form.manual_by_profile[profile].items()
            assert text == wire and page.startswith(f"{manual} p. ")
    for command in f"{NEVER} {never} {codes} U0X".split():
        with pytest.raises(ToolError, match="wasn't sent|isn't sent"):
            _prepared("command_set", catalog, "dmm", command, None, profile, True)
    assert parse(catalog, "U0X").kind == "query"
