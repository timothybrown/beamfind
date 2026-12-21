"""Synthetic pages in the layout of the AFG2021 Programmer Manual, 077-0587-01."""

import json
from pathlib import Path

from beamfind.catalog.index import IndexEntry, load_index
from tools.build_index import LAYOUTS, build_index, group_table_headers

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"


def test_tekafg_layout_parses_synthetic_pages():
    pages = """Command Groups
                             Header                 Description
                             *CAL?                  Example table row.

AFG2021 Programmer Manual                                        2-11
\fCommand Descriptions
ABORt (No Query Form)
                             Example set command.
                   Group     Trigger
                  Syntax     ABORt

*CAL? (Query Only)
                             Example query whose fields start on the next page.
AFG2021 Programmer Manual                                        2-17
\fCommand Descriptions
                   Group     Calibration and Diagnostic
                  Syntax     *CAL?

CALibration[:ALL]
                             Example command with an optional node.
                   Group     Calibration and Diagnostic
                  Syntax     CALibration[:ALL]
2-18                                      AFG2021 Programmer Manual
"""
    entries = build_index(pages, LAYOUTS["tekafg"])
    assert entries == [
        IndexEntry("ABORt", "Trigger", "2-17"),
        IndexEntry("*CAL?", "Calibration and Diagnostic", "2-17"),
        IndexEntry("CALibration[:ALL]", "Calibration and Diagnostic", "2-18"),
    ]
    assert group_table_headers(pages) == [entries[1].header]
    assert load_index(CATALOGS / "tek_afg.index.json")[:3] == entries


def test_review_distinguishes_bare_and_qualified_waveform_queries():
    # The manual shows the bare query (p. 2-89). The bench read a block
    # with EMEMory, which the renderer would send in upper case.
    review = json.loads((CATALOGS / "tek_afg.index-review.json").read_text())
    assert "TRACe:DATA?" in review["unverified_queries"]
    assert "TRACe:DATA? EMEMORY" in review["unverified_renderings"]
    assert "TRACe:DATA EMEMory,<binary_block_data>" not in review["deferred_sets"]
