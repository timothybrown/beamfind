"""Check the command indexes used by command_search. The supply and scope
indexes come from their programmer manuals via build_index. The Fluke 45 family
index was built by hand from command tables (DRIVERS.md, section 5).

The fixtures are synthetic text in the layout of ``pdftotext -layout`` output of the
programmer manuals. For the 2230's (Keithley 2220S-907-01 Rev B), ``k2230_page.txt`` has
the layout of pp. 2-35 to 2-36 (PDF pages 49-50) and ``k2230_groups.txt`` that of the
command group tables, pp. 2-7 to 2-12 (PDF pages 21-26). For the scope's (Tektronix
077-0738-00), ``tek_page.txt`` has the layout of pp. 2-221, 2-325, 2-338, 2-339 and
2-353, and ``tek_groups.txt`` that of the group tables on pp. 2-14, 2-15, 2-18 and 2-35;
each page holds a few of the entries or rows the manual prints there. The fixtures keep
the manual's page structure, running heads, form feeds, field labels and columns, table
heads, command headers, groups and page numbers; all their prose was written for the
tests.
"""

import hashlib
import importlib
import json
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest

from beamfind.catalog.index import IndexEntry, load_index, query_words, search
from beamfind.config import ConfigError
from tools.build_index import TEK2000, build_index, group_table_headers

REPO = Path(__file__).resolve().parents[2]  # never the working directory
CATALOGS = REPO / "catalogs"
K2230 = "keithley2230"
TEK = "tek_mso2000"
# The meter's index is hand-built from its manual's command tables, which have no
# alphabetical list (its review record says how).
METER = "fluke45"
# Every model with a command index.
INDEXED = [
    K2230,
    TEK,
    METER,
    "keysight34461a",
    "keysight33220a",
    "tek_afg",
    "tek_afg3000",
    "owon_oel",
    "rigol_dp800",
    "hp3456a",
    "hp3457a",
    "hp3478a",
    "hp5335a",
    "keithley197",
    "keithley195",
    "rigol_ds1000z",
    "siglent_sds",
    "siglent_sds1000xe",
    "keysight_infiniivision",
    "tek_tds",
    "tek_tds2000",
    "korad_ka",
    "owon_spe",
    "tek_2400",
    "hp34401a",
    "fluke8846a",
    "hp66xx",
    "siglent_sdg",
    "siglent_sdm",
    "rigol_dho800",
    "rigol_mho900",
    "rigol_mso5000",
    "rigol_dg1000z",
    "rigol_dg800",
    "siglent_spd",
    "siglent_spd1000x",
    "keithley2000",
    "bk_8500",
    "hp3488a",
    "hp_e3631a",
]
FIXTURES = Path(__file__).with_name("fixtures")

ENABLE7 = "STATus:QUEStionable:INSTrument:ISUMmary<x>:ENABle7"
NO_COLON = "[SOURce:]VOLTage[:LEVel][IMMediate][:AMPLitude]"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def index_entries(model: str) -> list[IndexEntry]:
    return load_index(CATALOGS / f"{model}.index.json")


def review(model: str) -> dict:
    path = CATALOGS / f"{model}.index-review.json"
    return json.loads(path.read_text(encoding="utf-8"))


def headers(entries: list[IndexEntry]) -> list[str]:
    return [e.header for e in entries]


def test_tools_package_imports(tmp_path, monkeypatch):
    # A directory named tools without __init__.py earlier on sys.path, as tests/tools/
    # will be: the repository's regular package must still win.
    (tmp_path / "tools").mkdir()
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for name in ("tools", "tools.build_index"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("tools.build_index")
    assert Path(module.__file__) == REPO / "tools" / "build_index.py"
    # A regular package, not a namespace package merged with that directory.
    assert sys.modules["tools"].__file__ == str(REPO / "tools" / "__init__.py")


def test_build_index_parses_a_page():
    entries = build_index(fixture("k2230_page.txt"))
    assert headers(entries) == [
        "[SOURce:]VOLTage:LIMit[:LEVel]",
        "[SOURce:]VOLTage:LIMit:STATe",
        "[SOURce:]VOLTage:TRIGgered[:IMMediate]",
    ]
    level, state, triggered = entries
    # STATe's heading is on p. 2-35; its Group and Syntax run onto p. 2-36.
    assert [level.page, state.page, triggered.page] == ["2-35", "2-35", "2-36"]
    assert {e.group for e in entries} == {"Source"}
    # Facts only: the manual's description of a command is never kept.
    assert asdict(level) == {
        "header": "[SOURce:]VOLTage:LIMit[:LEVel]",
        "group": "Source",
        "page": "2-35",
    }
    # The committed index is this parser's output.
    committed = {e.header: e for e in index_entries(K2230)}
    assert entries == [committed[e.header] for e in entries]


def test_build_index_refuses_an_entry_without_a_group():
    page = (
        "Commands Listed in Alphabetical Order\n"
        "*CLS (No Query Form)\n"
        "                            Example text for a command with no group.\n"
        "                  Syntax    *CLS\n"
        "2-13          Series 2200 Programmer Manual\n"
        "\f"
    )
    with pytest.raises(ValueError, match=r"\*CLS"):
        build_index(page)


def test_tek_layout_parses_synthetic_page():
    entries = build_index(fixture("tek_page.txt"), TEK2000)
    assert [(e.header, e.group, e.page) for e in entries] == [
        ("PASSWord", "Miscellaneous", "2-221"),  # "(No Query Form)", with no space
        ("PICTBridge:DATEPrint", "PictBridge", "2-221"),
        ("TRIGger:A:LOGIc:THReshold:(CH<x>|D<x>)", "Trigger", "2-325"),
        ("TRIGger:A:LOWerthreshold:CH<x>", "Trigger", "2-325"),
        ("TRIGger:A:SETHold:THReshold:D<x>", "MSO", "2-338"),
        # "(Query Only)". The heading is on p. 2-338; its Group runs onto p. 2-339.
        ("TRIGger:A{:TRANsition|:RISEFall}?", "Trigger", "2-338"),
        ("TRIGger:A{:TRANsition|:RISEFall}:DELTatime", "Trigger", "2-339"),
        ("WFMInpre?", "Waveform Transfer", "2-353"),
        ("WFMInpre:BIT_Nr", "Waveform Transfer", "2-353"),
    ]
    # The committed index is this parser's output.
    committed = {e.header: e for e in index_entries(TEK)}
    assert entries == [committed[e.header] for e in entries]


def test_tek_layout_reads_conditions_as_a_field():
    """A Conditions field before the Group field is no description."""
    page = (
        "Commands Listed in Alphabetical Order\n"
        "BUS:B<x>:LIN:BITRate\n"
        "              Conditions   Example condition text.\n"
        "                  Group    Bus\n"
        "2-77             Synthetic Fixture in the Layout of a Programmer Manual\n"
        "\f"
    )
    with pytest.raises(ValueError, match=r"LIN:BITRate \(p\. 2-77\): no description"):
        build_index(page, TEK2000)


def test_tek_group_tables_parse_synthetic_tables():
    groups = group_table_headers(fixture("tek_groups.txt"))
    assert groups == [
        "BUS:B<x>:SPI{:CLOCK|:SCLK}:SOUrce",
        "BUS:B<x>:SPI:DATA{:IN|:MISO}:POLARity",
        "BUS:B<x>:SPI:DATA{:OUT|:MOSI}:POLARity",  # cut after a colon
        "BUS:B<x>:SPI:DATA{:OUT|:MOSI}:SOUrce",
        "SEARCH:SEARCH<x>:TRIGger:A:BUS?",
        "SEARCH:SEARCH<x>:TRIGger:A:BUS:B<x>:LIN:CONDition",
        "SEARCH:SEARCH<x>:TRIGger:A:BUS:B<x>:LIN:DATa:HIVALue",
        "TRIGger:A:BUS:B<x>:LIN:CONDition",
        "TRIGger:A:BUS:B<x>:RS232C:RX:DATa:SIZe",
        "CURSor:XY:RECTangular:Y:DELta?",
        "CURSor:XY:RECTangular:Y:POSITION<x>>",
        "CURSor:XY:RECTangular:Y:UNIts?",
        "SEARCH:SEARCH<x>:TRIGger:A:EDGE:SOUrce",
        "SEARCH:SEARCH<x>:TRIGger:A:LEVel",
        "SEARCH:SEARCH<x>:TRIGger:A:LEVel:MATH",
    ]
    # With the review's corrections, every header these rows print is in the index.
    fix = review(TEK)["corrections"]
    assert {fix.get(h, h) for h in groups} <= set(headers(index_entries(TEK)))


def test_tek_index_has_the_typed_tools_headers():
    # Every header the scope's catalog uses, the typed tools' and the refusals'.
    catalog = json.loads((CATALOGS / f"{TEK}.json").read_text(encoding="utf-8"))
    used = {entry["header"] for entry in catalog["entries"]}
    assert {"ACQuire:STATE", "WAVFrm?", "HARDCopy", "SET?", "TRIGger:STATE?"} <= used
    assert used <= set(headers(index_entries(TEK)))


@pytest.mark.parametrize("model", INDEXED)
def test_index_files_match_hash(model):
    index = headers(index_entries(model))
    hash_file = CATALOGS / f"{model}.headers.sha256"
    digest, count = hash_file.read_text(encoding="ascii").splitlines()
    assert hashlib.sha256("\n".join(sorted(index)).encode()).hexdigest() == digest
    # The count was checked against the manual (the review file's notes say how).
    assert len(index) == int(count) == review(model)["alphabetical"]


def test_alphabetical_and_group_tables_agree():
    rec = review(K2230)
    fix = rec["corrections"]
    printed = headers(index_entries(K2230))
    groups = group_table_headers(fixture("k2230_groups.txt"))
    # Hand-counted rows of Tables 2-5 to 2-14; three rows are printed twice.
    assert len(groups) == 74
    assert [groups[0], groups[-1]] == ["*CLS", "DISPlay[:WINDow]:TEXT:CLEar"]
    assert groups.count("SYSTem:MODUle?") == 2
    assert rec["group_tables"] == len(set(groups))
    # Every correction is of a header one of the lists prints.
    assert set(fix) <= set(printed) | set(groups)
    alphabetical = {fix.get(h, h) for h in printed}
    in_tables = {fix.get(h, h) for h in groups}
    assert alphabetical - in_tables == set(rec["only_in_alphabetical"])
    assert in_tables - alphabetical == set(rec["only_in_group_tables"])


@pytest.mark.parametrize("model", INDEXED)
def test_review_record_is_consistent(model):
    rec = review(model)
    assert rec["error_rate"] == rec["extraction_errors"] / rec["alphabetical"]
    assert date.fromisoformat(rec["checked"])
    fix = rec["corrections"]
    alphabetical = {fix.get(h, h) for h in headers(index_entries(model))}
    assert set(rec["only_in_alphabetical"]) <= alphabetical
    assert not set(rec["only_in_group_tables"]) & alphabetical
    # The tables' headers: the alphabetical list's, less those only it has, plus
    # those only the tables have.
    only_a, only_g = rec["only_in_alphabetical"], rec["only_in_group_tables"]
    assert rec["group_tables"] == len(alphabetical) - len(only_a) + len(only_g)


def test_typos_kept_as_printed():
    index = {e.header: e for e in index_entries(K2230)}
    corrections = review(K2230)["corrections"]
    assert ENABLE7 in index and ENABLE7 in corrections
    assert index[ENABLE7].page == "2-43"
    assert corrections[ENABLE7] == "STATus:QUEStionable:INSTrument:ISUMmary<x>:ENABle"
    assert NO_COLON in index and NO_COLON in corrections
    assert index[NO_COLON].page == "2-32"


def test_index_includes_couple():
    assert "INSTrument:COUPle[:TRIGger]" in headers(index_entries(K2230))


def test_search_ranks():
    idx = index_entries(K2230)
    assert search(idx, "voltage limit")[0].header.startswith("[SOURce:]VOLTage:LIMit")


def test_search_counts_each_word_in_each_field():
    idx = [
        IndexEntry("B:VOLT", "Source", "2-1"),
        IndexEntry("A:CURR", "Source", "2-1"),
        IndexEntry("C:VOLTage", "Source", "2-2"),
        IndexEntry("D:STATus", "Status", "2-3"),
    ]
    descriptions = {
        "B:VOLT": "sets the level",
        "A:CURR": "the voltage and current",
        "C:VOLTage": "sets the voltage",
        "D:STATus": "nothing to see",
    }
    # "volt" is in C's header and description; ties are ordered by header.
    assert headers(search(idx, "VOLT", descriptions=descriptions)) == [
        "C:VOLTage",
        "A:CURR",
        "B:VOLT",
    ]
    assert headers(search(idx, "volt", limit=1, descriptions=descriptions)) == [
        "C:VOLTage"
    ]
    assert headers(search(idx, "status volt;", descriptions=descriptions)) == [
        "C:VOLTage",
        "D:STATus",  # header and group
        "A:CURR",
        "B:VOLT",
    ]
    assert search(idx, "", descriptions=descriptions) == []
    assert search(idx, "frequency", descriptions=descriptions) == []


def test_search_finds_a_word_only_in_a_catalog_description():
    """The index holds only facts (header, group and page); the catalog's own
    description of a command is the third field searched, when one is given."""
    idx = [
        IndexEntry("*CLS", "Status", "2-13"),
        IndexEntry("*ESE", "Status", "2-14"),
        IndexEntry("MEASure:FREQuency?", "Measure", "9-9"),  # not in the catalog
    ]
    descriptions = {
        "*CLS": "Empties the example registers.",
        "*ESE": "Sets the example mask.",
    }
    assert headers(search(idx, "registers", descriptions=descriptions)) == ["*CLS"]
    assert headers(search(idx, "example", descriptions=descriptions)) == [
        "*CLS",
        "*ESE",
    ]
    # Without the catalog's descriptions, only headers and groups are searched.
    assert search(idx, "registers") == []
    assert headers(search(idx, "status")) == ["*CLS", "*ESE"]
    # A header the catalog lacks is still found by its header and group.
    assert headers(search(idx, "measure", descriptions=descriptions)) == [
        "MEASure:FREQuency?"
    ]


def test_search_keeps_non_ascii_letters_and_skips_short_words():
    """Ledger carry from Task 7, before command_search exposes it: "μV" was split at
    the "μ" into "v", and a one-letter word matches nearly every entry. A word is a
    run of letters and digits in any script; words shorter than MIN_WORD are left
    out."""
    idx = [
        IndexEntry("VOLTage", "Source", "2-1"),
        IndexEntry("CURRent", "Source", "2-2"),
        IndexEntry("VOLTage:STEP", "Source", "2-3"),
    ]
    descriptions = {
        "VOLTage": "sets the voltage in V",
        "CURRent": "sets the current in A",
        "VOLTage:STEP": "sets the example step, in μV",
    }
    assert query_words("μV a VOLT;volt 1 ISUM2") == ["μv", "volt", "isum2"]
    assert query_words("v a 1 ;") == []
    # "μV" is one word, found only where "μV" is written, not wherever "v" is.
    assert headers(search(idx, "μV", descriptions=descriptions)) == ["VOLTage:STEP"]
    assert search(idx, "v", descriptions=descriptions) == []
    assert search(idx, "a", descriptions=descriptions) == []
    assert headers(search(idx, "a curr", descriptions=descriptions)) == ["CURRent"]
    # In the 2230's index and catalog, "v" was in nearly every entry.
    full = index_entries(K2230)
    assert search(full, "v", limit=100) == []


MICRO_SIGN = "\N{MICRO SIGN}"  # U+00B5, which keyboards type (macOS Option-M)
MU = "\N{GREEK SMALL LETTER MU}"  # U+03BC, which the manual's index has


def test_search_folds_case_so_the_micro_sign_is_mu():
    """Task 20's review: case folding, not lower-casing, on both sides, so the micro
    sign typed finds the mu printed, and an index's micro sign is found by mu."""
    assert query_words(MICRO_SIGN + "V") == [MU + "v"]
    idx = [IndexEntry("VOLTage", "Source", "2-1")]
    printed = {"VOLTage": f"in 1 {MU}V steps"}
    assert headers(search(idx, MICRO_SIGN + "V", descriptions=printed)) == ["VOLTage"]
    typed = {"VOLTage": f"in 1 {MICRO_SIGN}V steps"}
    assert headers(search(idx, MU + "V", descriptions=typed)) == ["VOLTage"]
    strasse = [IndexEntry("X", "G", "1")]
    folds = {"X": "die Straße"}  # folds to "strasse"
    assert headers(search(strasse, "STRASSE", descriptions=folds)) == ["X"]
    # In a header too.
    assert headers(search([IndexEntry("STRASSE", "G", "1")], "Straße")) == ["STRASSE"]


GOOD_ENTRY = {"header": "*CLS", "group": "Status", "page": "2-13"}


def entry_data(**changes) -> dict:
    return GOOD_ENTRY | changes


@pytest.mark.parametrize(
    "data",
    [
        {"entries": []},
        [{k: v for k, v in GOOD_ENTRY.items() if k != "group"}],
        [entry_data(effect="PASSIVE")],
        [entry_data(summary="x")],
        [entry_data(page=13)],
        [entry_data(), entry_data(page="2-14")],
    ],
    ids=[
        "not-a-list",
        "missing-field",
        "extra-field",
        "summary-field",
        "number-page",
        "duplicate",
    ],
)
def test_load_index_refuses_a_bad_file(tmp_path, data):
    path = tmp_path / "bad.index.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ConfigError, match="bad.index.json"):
        load_index(path)
