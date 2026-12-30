"""The catalogs of Siglent's SPD3303X and SPD3303X-E, whose commands are all from the quick
start EN_02A, and of the SPD1305X and SPD1168X, whose are from the user manual E03B."""

import re
from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import check_form
from beamfind.effects import Effect
from beamfind.instruments.base import Driver, ToolError
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.siglent_spd import SimSiglentSPD
from beamfind.transports.base import ReplyContract
from beamfind.transports.open import Usbtmc

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
LINK = Usbtmc(after_reply_s=0.1, after_set_s=0.3)
# Each setting with its page, in the order they go out.
SETS = {
    "CH1:VOLTage 3.333": 29,
    "CH2:VOLTage 32": 29,
    "CH1:CURRent 0.12": 28,
    "CH2:CURRent 3.2": 28,
    "OUTPut CH1,ON": 29,
    "OUTPut CH2,ON": 29,
    "OUTPut CH1,OFF": 29,
    "OUTPut CH3,OFF": 29,
}
# Each question with its page, and its answer after those.
QUERIES = {
    "*IDN?": (27, "Siglent Technologies, SPD3303X, 1234567, 1.01.01.02.05,V3.0"),
    "SYSTem:STATus?": (30, "0x24"),
    "SYSTem:VERSion?": (30, "1.01.01.02.05"),
    "SYSTem:ERRor?": (30, "0 No Error"),
    "CH1:VOLTage?": (29, "3.333"),
    "CH2:VOLTage?": (29, "32.000"),
    "CH1:CURRent?": (28, "0.120"),
    "CH2:CURRent?": (28, "3.200"),
    "MEASure:VOLTage? CH1": (28, "0.000"),
    "MEASure:VOLTage? CH2": (28, "32.000"),
    "MEASure:CURRent? CH1": (28, "0.000"),
    "MEASure:CURRent? CH2": (28, "0.000"),
    "MEASure:POWEr? CH1": (28, "0.000"),
    "MEASure:POWEr? CH2": (28, "0.000"),
}
REFUSED = {
    "*SAV 1": "overwrites one of the five",
    "*RCL 1": "whether an output comes on",
    "INSTrument CH1": "moves the selection",
    "INSTrument?": "moves the selection",
    "VOLTage 5": "without a channel",
    "CURRent?": "without a channel",
    "OUTPut:TRACK 0": "drives both channels",
    "OUTPut:WAVE CH1,ON": "no work at the bench",
    "TIMEr CH1,ON": "by itself",
    "TIMEr:SET CH1,2,3,0.5,2": "by itself",
    "TIMEr:SET? CH1,2": "by itself",
    "IPaddr 192.0.2.10": "network settings",
    "MASKaddr 255.255.255.0": "network settings",
    "GATEaddr 192.0.2.1": "network settings",
    "DHCP OFF": "network settings",
    # What the guide hasn't got, and what the supply hasn't
    "*LOCK": "not catalogued",
    "OUTPut? CH1": "no query form",
    "CH3:VOLTage 5": "use 1 to 2",
    "CH1:VOLTage 32.1": "above the maximum",
    "CH1:CURRent 3.21": "above the maximum",
    "MEASure:VOLTage?": "takes 1 argument",
    "MEASure:VOLTage? CH3": "CH1, CH2",
}
SPD3303X = ("siglent_spd", "SPD3303X QS EN_02A", ("spd3303x", "spd3303xe"))
SPD3303X += ({"CH2"}, SETS, QUERIES, REFUSED)
# The same for one of the two with one output.
SETS_1000X = {
    "CH1:VOLTage 30": 56,
    "CH1:CURRent 0.12": 56,
    "OUTPut CH1,ON": 58,
    "OUTPut CH1,OFF": 58,
}
QUERIES_1000X = {
    "*IDN?": (54, "Siglent Technologies, SPD1305X, 1234567, 1.01.01.02.05,V3.0"),
    "SYSTem:STATus?": (59, "0x0"),
    "SYSTem:VERSion?": (59, "1.01.01.02.05"),
    "SYSTem:ERRor?": (59, "0 No Error"),
    "CH1:VOLTage?": (56, "30.000"),
    "CH1:CURRent?": (56, "0.120"),
    "MEASure:VOLTage? CH1": (55, "0.000"),
    "MEASure:CURRent? CH1": (55, "0.000"),
    "MEASure:POWEr? CH1": (55, "0.000"),
}
REFUSED_1000X = {
    "*SAV 1": "overwrites or deletes one",
    "*DEL 1": "overwrites or deletes one",
    "*RCL 1": "whether the output comes on",
    "INSTrument CH1": "only one output",
    "VOLTage 5": "without the channel",
    "MODE:SET 4W": "sense leads",
    "OVP 16": "older firmware",
    "OCP?": "older firmware",
    "OUTPut:RESEt:PROTect": "comes on again",
    "OUTPut:WAVE CH1,ON": "no work at the bench",
    "TIMEr CH1,ON": "by itself",
    "TIMEr:SET? CH1,2": "by itself",
    "*LOCK": "take the keys",
    "*UNLOCK": "take the keys",
    "DHCP OFF": "network settings",
    "OUTPut? CH1": "no query form",
    "OUTPut CH3,OFF": "CH1",
    "OUTPut CH2,ON": "CH1",
    "CH2:VOLTage 5": "use 1 to 1",
    "CH1:VOLTage 30.1": "above the maximum",
    "CH1:CURRent 8.01": "above the maximum",
    "MEASure:VOLTage? CH2": "CH1",
}
SPD1305X = ("siglent_spd1000x", "SPD1000X UM E03B", ("spd1305x", "spd1168x"))
SPD1305X += (set(), SETS_1000X, QUERIES_1000X, REFUSED_1000X)


@pytest.mark.parametrize(
    "name,guide,profiles,live,sets,queries,refused",
    [SPD3303X, SPD1305X],
    ids=["SPD3303X", "SPD1305X"],
)
def test_what_goes_out_has_its_page_and_is_taken_and_the_rest_is_refused(
    name, guide, profiles, live, sets, queries, refused
):
    catalog = load_catalog(CATALOGS / f"{name}.json")
    clock = FakeClock()
    times = {"clock": clock.monotonic, "sleep": clock.sleep}
    sim = SimSiglentSPD(profiles[0].upper(), clock=clock.monotonic)
    link = LINK.over(Driver, None, lambda: SimKernelPort(sim, **times), **times)
    link.open()
    pages = {}
    for text in (*sets, *queries):
        parsed = parse(catalog, text)
        form = parsed.form
        assert render(form, parsed.args) == text
        for profile in profiles:
            assert catalog.unverified(form, text, profile, manual=True) is None
        link.send(text, clock.now + 9)
        if text in sets:
            pages[text.partition(" ")[0]] = sets[text]
            switch = text.startswith("OUTPut")
            assert form.effect is (Effect.ENERGIZE if switch else Effect.CONFIGURE)
            assert switch or [arg.safety for arg in form.args] == [True]
            for tool in ("command_set", "command_live"):
                with pytest.raises(ToolError, match="psu_"):
                    check_form(tool, catalog, parsed, "psu", manual=True)
            continue
        pages[text], answer = queries[text]
        if text == "SYSTem:STATus?":
            clock.sleep(2)  # until CH1 has emptied
        contract = ReplyContract(form.reply, form.max_bytes, form.deadline_s)
        assert link.receive(contract, clock.now + 9).decode() == answer, text
        if text != "SYSTem:ERRor?":  # which may take the error away
            assert form.effect is Effect.PASSIVE
            check_form("command_query", catalog, parsed, "psu", manual=True)
    assert sim.live() == live
    assert {event.kind for event in sim.log} == {"set", "ask", "change"}
    # Those are all, each on its page, and the rest is refused.
    cited = {profile: {} for profile in profiles}
    index = {e.header: e for e in load_index(CATALOGS / f"{name}.index.json")}
    for entry in catalog.entries:
        listed = index[entry.header]
        assert (entry.page, entry.group) == (listed.page, listed.group)
        for form in filter(None, (entry.set, entry.query)):
            for profile, texts in form.manual_by_profile.items():
                cited[profile] |= texts
    named = {text: f"{guide} p. {page}" for text, page in pages.items()}
    assert cited == dict.fromkeys(profiles, named)
    assert index.keys() == {entry.header for entry in catalog.entries}
    for text, why in refused.items():
        with pytest.raises(CommandRefused, match=re.escape(why)):
            parse(catalog, text)
