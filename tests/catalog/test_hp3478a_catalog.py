"""The catalog of HP's 3478A. Its commands come from its manuals alone: the Operator's Manual
03478-90000 and, for what never goes out, the Service Manual 03478-90001."""

from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# What Beamfind sends, by the page of the Operator's Manual that has it.
SENT = {
    "59": "F1 F2 F3 F4 F5 F6 R-2 R-1 R0 R1 R2 R3 R4 R5 R6 R7 RA N3 N4 N5 T1 T3 T4",
    "60": "Z0 Z1",
    "61": "B",
}
REFUSED = "H0 H1 H2 H3 H4 H5 H6 H7 F7 T2 T5 D1 D2 D3 K M M20 E S"


def test_each_code_is_on_its_page_and_the_calibration_is_closed():
    catalog = load_catalog(CATALOGS / "hp3478a.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "hp3478a.index.json")}
    assert {e.header: e.page for e in catalog.entries} | {"R-3": "SM 3-12"} == pages
    sent = {}
    for entry in catalog.entries:
        form = entry.set or entry.query
        if entry.refused or entry.id == "common.idn":
            continue
        status = form.wire == "B"
        assert form.effect is (Effect.PASSIVE if status else Effect.CONFIGURE)
        assert form.internal and parse(catalog, form.wire).form is form
        [(text, page)] = form.manual_by_profile["hp3478a"].items()
        assert text == form.wire and page == f"03478-90000 p. {entry.page}"
        sent.setdefault(entry.page, []).append(form.wire)
    assert {page: " ".join(codes) for page, codes in sent.items()} == SENT
    for entry in ("calibration.c", "calibration.w", "calibration.x"):
        assert catalog.entry(entry).set.effect is Effect.FORBIDDEN
    everything = f"{' '.join(SENT.values())} {REFUSED} C W X".split()
    for command in (*everything, "c", "w", "x", "W1", "X12", "R-3"):
        for tool, typed in (("command_set", command), ("command_query", f"{command}?")):
            with pytest.raises(ToolError, match="wasn't sent|isn't sent") as refusal:
                _prepared(tool, catalog, "dmm", typed, None, "hp3478a", True)
            if command.upper() in ("C", "W", "X"):
                assert "never sent" in str(refusal.value)
                assert "calibration" in str(refusal.value)
