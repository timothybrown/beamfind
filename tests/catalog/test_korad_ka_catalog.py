"""The catalog of Korad's KA3005P family. Two makers' command sheets are the only source of
its commands, and Tenma's has a program beside Korad's, run on three of its models."""

import re
from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import check_form
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.korad_ka import SimKoradKA
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import ReplyContract
from beamfind.transports.line import LineTransport
from beamfind.transports.serial import LineFraming, LineSettings

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
FRAMING = LineFraming(b"", (), None, after_reply_s=0.25, after_set_s=0.6, quiet_s=0.1)
LINE = LineSettings(9600, 8, "none", 1, "none", FRAMING)
TENMAS = "the program tenma-serial, run on a 72-2535, a 72-2540 and a 72-2550"
# Each profile's model and where its commands are. The sheets agree on every page here.
PROFILES = {
    "korad": ("KA3005P", "KA Syntax V4.0 p. {}"),
    "rnd": ("320-KA3005P", "RND 320-KA Syntax V3.0 p. {}"),
    "tenma": ("72-2540", f"KA Syntax V4.0 p. {{}}, and {TENMAS}"),
}
# Each question with its page, how its answer ends and how long that may be, and the
# answer after the sets below.
QUERIES = {
    "*IDN?": ("2", "quiet", 40, rb"[A-Z]+ (320-|72-|KA)\w+ V5\.8 SN:1234567\x01"),
    "STATUS?": ("2", "count", 1, rb"\x11"),
    "VSET1?": ("1", "quiet", 16, rb"20\.50"),
    "ISET1?": ("1", "quiet", 16, rb"2\.225[ 2]"),
    "VOUT1?": ("1", "quiet", 16, rb"00\.00"),
    "IOUT1?": ("1", "quiet", 16, rb"0\.000"),
}
# What only the driver sends, with its page, its effect and the most that it takes.
SETS = {
    "VSET1:20.50": ("1", Effect.CONFIGURE, 60),
    "ISET1:2.225": ("1", Effect.CONFIGURE, 5),
    "OUT1": ("2", Effect.ENERGIZE),
    "OUT0": ("2", Effect.ENERGIZE),
}
REFUSED = {
    "RCL": ("1", "5", "9", "may turn the output on"),
    "SAV": ("1", "5", "9", "overwrites a memory"),
    "OCP": ("0", "1", "may bring the output back"),
    "OVP": ("0", "1", "tripped at once"),
    "BEEP": ("0", "1", "no work at the bench needs it"),
    "LOCK": ("0", "1", "only the mains switch"),
}


def linked(model):
    """A simulated supply, and Beamfind's own serial link to it."""
    clock = FakeClock()
    sim = SimKoradKA(model, clock=clock.monotonic)
    times = {"clock": clock.monotonic, "sleep": clock.sleep}
    link = LineTransport(lambda: SimSerialPort(sim, LINE, **times), LINE, **times)
    link.open()
    return clock, sim, link


@pytest.mark.parametrize("profile", PROFILES)
def test_what_goes_out_has_its_page_and_is_taken_and_the_rest_is_refused(profile):
    catalog = load_catalog(CATALOGS / "korad_ka.json")
    pages = {e.header: e.page for e in load_index(CATALOGS / "korad_ka.index.json")}
    model, cited = PROFILES[profile]
    clock, sim, link = linked(model)
    found = {}
    for text in (*SETS, *QUERIES):
        parsed = parse(catalog, text)
        form, end = parsed.form, clock.monotonic() + 9
        assert render(form, parsed.args) == text
        assert catalog.unverified(form, text, profile, manual=True) is None
        found |= form.manual_by_profile[profile]
        link.send(text, end)
        if text in SETS:
            _, effect, *top = SETS[text]
            assert form.effect is effect and form.internal
            limits = [(arg.min, arg.max, arg.safety) for arg in form.args]
            assert limits == [(0, most, True) for most in top]
            for tool in ("command_set", "command_live"):
                with pytest.raises(ToolError, match="use psu_"):
                    check_form(tool, catalog, parsed, "psu")
            continue
        _, kind, most, answer = QUERIES[text]
        assert (form.effect, form.reply, form.max_bytes) == (Effect.PASSIVE, kind, most)
        check_form("command_query", catalog, parsed, manual=True)
        contract = ReplyContract(form.reply, form.max_bytes, form.deadline_s)
        assert re.fullmatch(answer, link.receive(contract, end)), text
    clock.sleep(1)
    assert sim.told is False and not {e.kind for e in sim.log} - {"command", "change"}
    # Those are all, and each is on the page that the sheet and the index give.
    rows = [(text, row[0]) for text, row in (SETS | QUERIES).items()]
    assert found == {re.sub(":.*", ":", text): cited.format(at) for text, at in rows}
    for entry in catalog.entries:
        assert entry.page == pages.get(entry.header, "none")
        assert (entry.set is None and entry.query is None) is bool(entry.refused)
    assert pages.keys() - {e.header for e in catalog.entries} == set()
    # The rest is refused by name, whichever number it has.
    for command, (*numbers, why) in REFUSED.items():
        for text in (command + n + end for n in numbers for end in ("", "?", " 1")):
            for typed in (text, text.lower()):
                with pytest.raises(CommandRefused, match=why) as refused:
                    parse(catalog, typed)
                assert refused.value.catalog
    refused = {e.header.partition("<")[0] for e in catalog.entries if e.refused}
    assert refused == REFUSED.keys()
