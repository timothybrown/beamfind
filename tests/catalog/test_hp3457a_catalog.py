"""The catalog of HP's 3457A, from its Operating Manual 03457-90003 alone."""

from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# What would touch the calibration, a relay, or what somebody has stored in the meter.
NEVER = "CAL ACAL SECURE TEST RESET PRESET SCRATCH MSIZE MFORMAT SSTATE RSTATE SUB CALL"
NEVER += " CHAN CLOSE OPEN CRESET SADV LOCK ADDRESS RMEM F10 F48 FUNC"


def test_each_command_is_on_its_page_and_what_does_harm_is_closed():
    catalog = load_catalog(CATALOGS / "hp3457a.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "hp3457a.index.json")}
    assert {e.header: e.page for e in catalog.entries} == pages
    for entry in catalog.entries:
        for form in filter(None, (entry.set, entry.query)):
            [(wire, page)] = form.manual_by_profile["hp3457a"].items()
            assert wire == form.wire and page.startswith("03457-90003 p. 4-")
            asks = wire.endswith("?")
            assert form.effect is (Effect.PASSIVE if asks else Effect.CONFIGURE)
            assert asks or (form.internal and page.endswith(entry.page))
    for command in NEVER.split():
        for tool in ("command_set", "command_query"):
            typed = command + "?" * (tool == "command_query")
            with pytest.raises(ToolError, match="wasn't sent|isn't sent"):
                _prepared(tool, catalog, "dmm", typed, None, "hp3457a", True)
