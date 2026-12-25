"""The catalog of the Tektronix 2445B, 2455B, 2465B and 2467B with Option 10. Tektronix's
interfacing guide (070-6859-00) is the source of its commands."""

from pathlib import Path

import pytest

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse, render
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
PROFILE = "tek_2400b"
# What the guide's tables have, and how it goes out
SENT = {
    "ID?": "ID?",
    "CH1 VOL:0.1": "CH1 VOLts:1.000000E-01",
    "ch4 position:-4": "CH4 POSition:-4",
    "CH2 COU:GND": "CH2 COUpling:GND",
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
}
REFUSED = {
    "CH1 COUpling:FIFty": "AC, DC, GND",
    "CH3 COUpling:DC": "use 1 to 2",
    "CH3? COUpling": "no manual page",
    "CH2 INVert:ON": "VMOde INVert",
    "DTIme REFerence:2,DELTa:4": "",
    "AUTOSetup": "replaces the user's settings",
    "INIt PANel": "replaces the user's settings",
    "RECall 3": "replaces the user's settings",
    "SAVe 3": "writes over a setup",
    "LOAdseq": "writes over a setup",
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
            assert not form.verified_on_bench and not form.verified_by_profile
            assert set(form.manual_by_profile[PROFILE].values()) == {
                f"2465B IG p. {entry.page}"
            }
            if form is entry.query and form.effect is Effect.CONFIGURE:
                asked.add(form.wire)
    # A question that takes what it reads, or makes the scope rescale itself
    assert asked == {"EVEnt?", "CTSend?", "VALue?"}


def test_what_is_never_sent_directly_says_why(catalog):
    for text, why in REFUSED.items():
        tool = "command_query" if "?" in text else "command_set"
        with pytest.raises(ToolError) as refused:
            _prepared(tool, catalog, "scope", text, None, PROFILE, True)
        assert why in str(refused.value), text
