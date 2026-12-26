"""The catalog of the TDS1000B to TBS1000B. Tektronix's programmer manual (077-0444-03) is the
source of its commands, so each one that can be sent names its page there."""

from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import _prepared
from beamfind.instruments.base import ToolError
from beamfind.sim.tek_tds2000 import SimTDS2000

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
NEVER = {
    "*RST": "replaces the user's settings",
    "AUTOSet EXECute": "replaces the user's settings",
    "LOCk ALL": "panel should stay the user's",
    "*OPC?": "no trigger",
    "FILESystem:FORMat": "scope's drive",
    "RS232:BAUd 9600": "link",
    "WAVFrm?": "scope_capture",
    "CALibrate:FACtory": "calibration",
    "ACQuire:STATE RUN": "scope_configure.*scope_capture",
    "CURVe?": "scope_capture",
    "HARDCopy STARt": "scope_screenshot",
    "HARDCopy:PORT USB": "scope_screenshot",
    "SET?": "scope_setup_snapshot",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "tek_tds2000.json")


def test_the_scope_takes_every_command_that_can_go_out(catalog):
    """Each has its page for each channel, and the simulated scope, which has the manual's
    spellings and not the catalog's, takes every value without an event."""
    clock = FakeClock()
    sim = SimTDS2000(clock=clock.monotonic)
    clock.sleep(1)
    pages = {e.header: e.page for e in load_index(CATALOGS / "tek_tds2000.index.json")}
    windowless = set()
    for entry in catalog.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is None or entry.refused or form.refused:
                continue
            assert entry.page == pages[entry.header]
            assert not form.verified_on_bench and not form.verified_by_profile
            if "tbs1000b" not in form.manual_by_profile:
                windowless.add(entry.id)
            values = [""]
            if kind == "set":
                (arg,) = form.args
                ends = [1] if arg.min is None else [arg.min, arg.max]
                values = arg.values or ends if arg.type != "string" else ['"A"']
            for n in range(1, 5) if "{x}" in form.wire else (0,):
                for value in values:
                    said = value if isinstance(value, str) else f"{value:g}"
                    parsed = parse(
                        catalog, f"{form.wire.replace('{x}', str(n))} {said}"
                    )
                    text = render(parsed.form, parsed.args)
                    assert not catalog.unverified(form, text, "tds2000", manual=True)
                    sim.settings |= {"DATa:SOUrce": "CH1", "SELect:CH1": "ON"}
                    sim.settings |= {"DATa:STARt": 1, "DATa:STOP": 2500}
                    sim.settings["TRIGger:MAIn:EDGE:SOUrce"] = "CH1"
                    sim.events.clear()
                    sim.hear(text.encode() + b"\n", True)
                    assert sim.events == [], text
                    reply = sim.say(1 << 21, 60)
                    if kind == "query":
                        assert reply is not None and reply[0] < form.deadline_s, text
                        assert len(reply[1]) <= form.max_bytes + 6, (
                            text
                        )  # a block's head
    window = {"view", "window_scale", "window_position"}
    assert windowless == {f"horizontal.{name}" for name in window}


def test_what_is_never_sent_says_why(catalog):
    for text, why in NEVER.items():
        tool = "command_query" if "?" in text else "command_set"
        with pytest.raises(ToolError, match=why):
            _prepared(tool, catalog, "scope", text, None)
    for text in ("CH1:PRObe 5", "CH1:OFFSet 1", "ACQuire:MODe HIRes", "CH5:SCAle 1"):
        with pytest.raises(CommandRefused):
            parse(catalog, text)
