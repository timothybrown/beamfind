"""The catalog of the Tektronix 2445B, 2455B, 2465B and 2467B with Option 10. Tektronix's
interfacing guide (070-6859-00) is the source of its commands."""

from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.command_tools import _by_header, _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
PROFILE, MINE = "tek_2400b", "tek2465b"
# What the guide's tables have, and how it goes out
SENT = {
    "ID?": "ID?",
    "CH1 VOL:0.1": "CH1 VOLts:1.000000E-01",
    "ch4 position:-4": "CH4 POSition:-4",
    "CH1? PRO": "CH1? PROBE",
    "CH2? INV": "CH2? INVERT",
    "VMO CH3:OFF": "VMOde CH3:OFF",
    "HOR ASE:5E-9": "HORizontal ASEcdiv:5.000000E-09",
    "HMO ALT": "HMOde ALTERNATE",
    "ATR INI50": "ATRigger INIT50",
    "ATR MOD:AUTOL": "ATRigger MODe:AUTOLEVEL",
    "ATR? MINI": "ATRigger? MINIMUM",
    "BTR COU:NOI": "BTRigger COUpling:NOISEREJ",
    "DELA 9.95": "DELAy 9.95",
    "DELT MOD:CPERT": "DELTa MODe:CPERTIME",
    "DTI REF:-0.05": "DTIme REFerence:-0.05",
    "VAL? FRE": "VALue? FREQUENCY",
    "ATR MOD:SGL": "ATRigger MODe:SGLSEQ",
    "ATR HOL:10": "ATRigger HOLdoff:10",
    "BTR MOD:TRIGGERA": "BTRigger MODe:TRIGGERABLE",
    "MSET MINF:HZ10": "MSETup MINFreq:HZ10",
    "DVO DELT:-8": "DVOlts DELTa:-8",
}
REFUSED = {
    "CH3 COUpling:DC": "use 1 to 2",
    "CH3? COUpling": "no manual page",
    "CH1 VOLts:0": "below the minimum",
    "HOR ASE:2E-9": "below the minimum",
    "HOR BSE:0.5": "above the maximum",
    "HOR POS:6": "above the maximum",
    "DELA 10": "above the maximum",
    "INTE SWE:200": "scope_setup_restore",
    "PATh OFF": "driver",
    "CH1 COUpling:FIFty": "scope_configure",
    "CH2 COU:GND": "scope_configure",
    "CH2 INVert:ON": "VMOde INVert",
    "DTIme REFerence:2,DELTa:4": "",
    "AUTOSetup": "replaces the user's settings",
    "INIt PANel": "replaces the user's settings",
    "RECall 3": "replaces the user's settings",
    "SAVe 3": "lost for good",
    "LOAdseq": "lost for good",
    "LLSet?": "scope_setup_snapshot",
    "TESt?": "diagnostic",
    "BALance": "diagnostic",
    "LOCk ON": "panel should stay the user's",
    'MESsage "A"': "writes over the readout",
    "EVEnt?": "worker",
    "VALue? FREquency": "scope_measure",
    "CTSend? IMMediate": "scope_read",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "tek_2400.json")


def test_the_guides_commands_go_out_with_their_pages(catalog):
    for text, sent in SENT.items():
        parsed = parse(catalog, text)
        assert render(parsed.form, parsed.args) == sent
        assert catalog.unverified(parsed.form, sent, PROFILE, manual=True) is None
    pages = {e.header: e.page for e in load_index(CATALOGS / "tek_2400.index.json")}
    asked = set()
    for entry in catalog.entries:
        assert entry.page == pages[entry.header]
        for form in (entry.set, entry.query):
            if form is None or form.refused:
                continue
            assert form.effect in (Effect.PASSIVE, Effect.CONFIGURE)
            # Every question was answered on the bench's own model, and that counts for no other.
            asks = form is entry.query
            assert not form.verified_on_bench
            assert form.verified_by_profile.keys() == ({MINE} if asks else set())
            assert not asks or (
                form.verified_by_profile[MINE].keys()
                == form.manual_by_profile[MINE].keys()
            )
            # On the header's page or just after it
            for cited in form.manual_by_profile[PROFILE].values():
                on = int(cited.removeprefix("2465B IG p. 6-"))
                assert 0 <= on - int(entry.page[2:]) <= 2, (form.wire, cited)
            if form is entry.query and form.effect is Effect.CONFIGURE:
                asked.add(form.wire)
    vertical = catalog.entry("channel").query.manual_by_profile[PROFILE]
    assert vertical["CH1?"][-3:] == "6-1" and vertical["CH2?"][-3:] == "6-2"
    # The search finds what one entry has for several lines of the index.
    index = load_index(CATALOGS / "tek_2400.index.json")
    lines = _by_header(catalog, index)
    assert lines["VMOde CH3:"].id == "display.channel" and lines["CH4"].id == "channel"
    # A question that takes what it reads, or makes the scope rescale itself
    assert asked == {"EVEnt?", "CTSend?", "VALue?"}


def test_what_is_never_sent_directly_says_why(catalog):
    for text, why in REFUSED.items():
        tool = "command_query" if "?" in text else "command_set"
        with pytest.raises(ToolError) as refused:
            _prepared(tool, catalog, "scope", text, None, PROFILE, True)
        assert why in str(refused.value), text
