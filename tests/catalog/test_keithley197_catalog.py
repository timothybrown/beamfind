"""The catalog of Keithley's 197 and 175 families. Their interface manuals, 1973-901-01 Rev C
and 1753-901-01 Rev E, are the only sources of its commands."""

from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
CODES = "R0 R1 R2 R3 R4 R5 Z0 Z1 D0 D1 G0 T0 T1 X"
# The calibration and its storage, what changes how a reply ends or looks, service requests,
# the logger's old readings, and triggers that Beamfind can't give.
NEVER = "V1.9 V1.9X L0 L0X K0 K1 Y0 M1 M33 B0 B1 G1 T2 T3 T4 T5 R6 F3 F4 H1 J1 Q1"


def test_nothing_reaches_the_calibration_and_only_the_status_word_is_asked_for():
    path = CATALOGS / "keithley197.json"
    catalog = load_catalog(path)
    pages = {e.header: e.page for e in load_index(CATALOGS / "keithley197.index.json")}
    assert {e.header: e.page for e in catalog.entries} == pages
    sets = {e.set.wire: e.set for e in catalog.entries if e.set}
    asks = {e.query.wire: e.query for e in catalog.entries if e.query}
    assert [*sets] == CODES.split() and [*asks] == ["U0X"]
    for wire, form in (sets | asks).items():
        assert form.effect is (Effect.PASSIVE if wire == "U0X" else Effect.CONFIGURE)
        assert form.internal
        for profile in ("keithley197", "keithley175"):  # each its own manual's page
            [(text, page)] = form.manual_by_profile[profile].items()
            manual = "1973-901-01" if profile == "keithley197" else "1753-901-01"
            assert text == wire and page.startswith(manual)
    for command in f"{NEVER} {CODES} U0X".split():
        with pytest.raises(ToolError, match="wasn't sent|isn't sent"):
            _prepared("command_set", catalog, "dmm", command, None, "keithley197", True)
    assert parse(catalog, "U0X").kind == "query"
