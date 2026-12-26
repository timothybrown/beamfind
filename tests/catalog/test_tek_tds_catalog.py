"""The catalog of the TDS 540C, 754C and 784C. Tektronix's programmer manual (070-9876-00)
is the source of its commands, so each one that can be sent names its page there."""

import re
from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import _prepared
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.tek_tds import SimTekTDS

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
# What a direct command may set. Everything else is the driver's, or nobody's.
OPEN = {
    "ACQuire:MODe",
    "ACQuire:NUMAVg",
    "ACQuire:NUMEnv",
    "ACQuire:REPEt",
    "DISplay:MODe",
    "HORizontal:EXTDACQ",
    "HORizontal:FASTframe:STATE",
    "HORizontal:FITtoscreen",
    "HORizontal:MAIn:SCAle",
    "HORizontal:MODe",
    "HORizontal:RECORDLength",
    "HORizontal:TRIGger:POSition",
    "TRIGger:MAIn:EDGE:COUPling",
    "TRIGger:MAIn:EDGE:SLOpe",
    "TRIGger:MAIn:EDGE:SOUrce",
    "TRIGger:MAIn:HOLDOff:BY",
    "TRIGger:MAIn:HOLDOff:TIMe",
    "TRIGger:MAIn:LEVel",
    "TRIGger:MAIn:MODe",
    "TRIGger:MAIn:TYPe",
    "SELect:CH{x}",
    "CH{x}:BANdwidth",
    "CH{x}:COUPling",
    "CH{x}:OFFSet",
    "CH{x}:POSition",
    "CH{x}:SCAle",
}
REFUSED = {
    "*RST": "scope_setup_restore",
    "FACtory": "replaces the user's settings",
    "AUTOSet EXECute": "replaces the user's settings",
    "RECAll:SETUp 1": "replaces the user's settings",
    "TEKSecure": "wipes",
    "*CAL?": "calibration",
    "LOCk ALL": "panel should stay the user's",
    '*PUD "mine"': "password",
    'PASSWord "abc"': "password",
    "*WAI": "no trigger",
    "*OPC": "no trigger",
    "*TST?": "GPIB port",
    "SAVe:SETUp 1": "writes over",
    "FILESystem:DELEte": "disks",
    "RS232:BAUd 9600": "link",
    "CURVe #10": "scope_capture",
    "LIMit:STATE ON": "limit test",
    "CH1:VOLts 1": "another name",
}
INTERNAL = {
    "CH1:IMPedance FIFty": "scope_configure.*highest voltage",
    "ACQuire:STATE RUN": "scope_configure.*scope_capture",
    "TRIGger FORCe": "scope_capture",
    "WAVFrm?": "scope_capture",
    "SET?": "scope_setup_snapshot",
    "HARDCopy STARt": "scope_screenshot",
    "HARDCopy:FORMat EPSCOLImg": "scope_screenshot",
    "ALLEv?": "worker",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "tek_tds.json")


def forms(catalog):
    for entry in catalog.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is not None and not (entry.refused or form.refused):
                yield entry, kind, form


def test_the_scope_takes_every_command_that_can_go_out(catalog):
    """Each has its page for each channel, and the simulated scope, which knows the
    manual's spellings and not the catalog's, takes every value without an event."""
    clock = FakeClock()
    sim = SimTekTDS(clock=clock.monotonic)
    clock.sleep(1)
    pages = {e.header: e.page for e in load_index(CATALOGS / "tek_tds.index.json")}

    def goes(text):
        parsed = parse(catalog, text)
        assert render(parsed.form, parsed.args) == text
        assert catalog.unverified(parsed.form, text, "tds700c", manual=True) is None
        # Confirmed on a real one, where a page counts no more
        assert parsed.kind == "set" or not catalog.unverified(
            parsed.form, text, "tds784c"
        )
        # A record to read, whatever was set before.
        sim.settings |= {"DATa:SOUrce": "CH1", "SELect:CH1": "ON", "DATa:STARt": 1}
        sim.settings["DATa:STOP"] = 500
        sim.events.clear()
        assert sim.hear(text.encode() + b"\n", True) == 0
        said = sim.say(1 << 21, 60)
        assert sim.events in ([], [420]), text  # 420 for the read of what says nothing
        return parsed.form, said

    for entry, kind, form in forms(catalog):
        assert entry.page == pages[entry.header]
        assert set(form.manual_by_profile) == {"tds700c", "tds784c"}
        assert not form.verified_on_bench and "tds700c" not in form.verified_by_profile
        assert set(form.manual_by_profile["tds700c"].values()) == {
            f"TDS PM p. {entry.page}"
        }
        wires = {form.wire.replace("{x}", str(n)) for n in range(1, 5)}
        assert set(form.manual_by_profile["tds700c"]) == wires
        if kind == "query" and not form.wire.startswith("HORizontal:EXTDACQ"):
            for wire in wires:
                sent, said = goes(wire)
                assert said is not None and len(said[1]) <= sent.max_bytes, wire
                assert said[0] < sent.deadline_s, wire
        for arg in form.args if kind == "set" else ():
            assert (form.wire in OPEN) is (not form.internal), form.wire
            values = arg.values or ([arg.min, arg.max] if arg.min is not None else [1])
            for value in values:
                text = value if isinstance(value, str) else f"{value:g}"
                goes(parsed_as_sent(catalog, f"{min(wires)} {text}"))
    # Only reading the events and the status register clears what it reads.
    clears = {
        f.wire
        for _, k, f in forms(catalog)
        if k == "query" and f.effect is not Effect.PASSIVE
    }
    assert clears == {"ALLEv?", "*ESR?"}


def parsed_as_sent(catalog, text):
    parsed = parse(catalog, text)
    return render(parsed.form, parsed.args)


def test_what_is_never_sent_says_why(catalog):
    for text, why in (REFUSED | INTERNAL).items():
        tool = "command_query" if "?" in text else "command_set"
        with pytest.raises(ToolError, match=why):
            _prepared(tool, catalog, "scope", text, None)
    for text in ("CH5:SCAle 1", "ACQuire:NUMAVg 1", "CH1:POSition 6", "DISplay:MODe X"):
        with pytest.raises(CommandRefused):
            parse(catalog, text)
    # Every command of a list, by its short words too.
    listed = [e for e in catalog.entries if e.refused and not (e.set or e.query)]
    assert len(listed) > 80
    for entry in listed:
        header = re.sub(r"<\w+>", "1", entry.header.rstrip("?")).replace("RS1", "RS232")
        for text in (header, re.sub("[a-z]", "", header)):
            for end in ("", "?"):
                with pytest.raises(CommandRefused) as refused:
                    parse(catalog, text + end)
                assert "never sent" in str(refused.value), text + end
