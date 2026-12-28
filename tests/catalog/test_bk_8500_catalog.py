"""The catalog of BK's 8500 and ITECH's IT8500+ loads, from the two makers' manuals. Each
form goes through Beamfind's own link to the simulated load, and back."""

from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import check_form
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.bk_8500 import SimBK8500
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import ReplyContract
from beamfind.transports.bk_8500 import LINE_FRAMING, BK8500Transport
from beamfind.transports.serial import LineSettings

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"
BK, ITECH = "BK 8500 manual 032218 p. ", "8500-401 p. "
CONFIGURE, ENERGIZE = Effect.CONFIGURE, Effect.ENERGIZE
VOLTS, AMPS, WATTS = (0, 800_000, True), (0, 2_400_000, True), (0, 5_000_000, True)
# What only the driver sends, in an order that the load takes: its pages in the two guides,
# its effect, and the limits of its value. BK's manual lacks the ones without a first page.
SETS = {
    "X20 1": (54, 13, CONFIGURE, (0, 1, False)),
    "X22 16230": (54, 13, ENERGIZE, VOLTS),
    "X24 31200": (55, 13, ENERGIZE, AMPS),
    "X26 213450": (55, 14, ENERGIZE, WATTS),
    "X02 200000": (None, 21, ENERGIZE, WATTS),
    "X80 31000": (None, 22, ENERGIZE, AMPS),
    "X82 2": (None, 22, ENERGIZE, (0, 255, True)),
    "X84 1": (None, 22, ENERGIZE, (0, 1, True)),
    "X28 3": (56, 14, CONFIGURE, (0, 3, False)),
    "X2A 1100": (56, 14, CONFIGURE, AMPS),
    "X2C 5000": (57, 15, CONFIGURE, VOLTS),
    "X2E 605": (57, 15, CONFIGURE, WATTS),
    "X30 200000": (58, 16, CONFIGURE, (50, 7_500_000, True)),
    "X21 1": (54, 13, ENERGIZE, (0, 1, True)),
    "X21 0": (54, 13, ENERGIZE, (0, 1, True)),
}
# Each question with its pages and what it gives after those. ITECH's guide lacks 0x6A.
STATE = (12_000).to_bytes(4, "little") + bytes(8) + b"\x14"  # in remote and off
QUERIES = {
    "X23?": (54, 13, (16_230).to_bytes(4, "little")),
    "X25?": (55, 13, (31_200).to_bytes(4, "little")),
    "X27?": (56, 14, (213_450).to_bytes(4, "little")),
    "X29?": (56, 14, b"\x03"),
    "X2B?": (56, 14, (1100).to_bytes(4, "little")),
    "X2D?": (57, 15, (5000).to_bytes(4, "little")),
    "X2F?": (57, 15, (605).to_bytes(4, "little")),
    "X31?": (58, 16, (200_000).to_bytes(4, "little")),
    "X03?": (None, 21, (200_000).to_bytes(4, "little")),
    "X81?": (None, 22, (31_000).to_bytes(4, "little")),
    "X83?": (None, 22, b"\x02"),
    "X85?": (None, 22, b"\x01"),
    "X57?": (66, 19, b""),
    "X5E?": (68, 20, b""),
    "X5F?": (68, 20, STATE),
    "X6A?": (69, None, b"8512+\x03\x021234567"),
}
REFUSED = {
    "50 52": "counts after an on by command",
    "51 53": "a timer of its own",
    "54": "a new address cuts the link",
    "55": "without its Local key",
    "56": "Turn it off at the panel",
    "5D": "a short circuit draws all",
    "5B": "overwrites a stored setup",
    "5C": "replaces every setting",
    "32 33 34 35 36 37 38 39": "transient",
    "3A 3B 3C 3D 3E 3F 40 41 42 43 44 45 46 47 48 49 4A 4B 4C 4D": "a list changes",
    "4E 4F": "battery test",
    "58 59 5A": "triggers",
    "60 61 62 63 64 65 66 67 68 69": "calibration",
    "6B": "bar code",
    "86 87 88 89": "no command that switches its shutoff for watts on",
    "8A 8B 8C 8D 8E 8F 90": "ITECH's measuring points",
}


def test_each_form_goes_through_the_link_with_its_pages_effect_and_limits():
    catalog = load_catalog(CATALOGS / "bk_8500.json")
    clock = FakeClock()
    sim = SimBK8500("IT8512+", baud=4800, clock=clock.monotonic)
    sim.set_source(12, 5)
    line = LineSettings(4800, 8, "none", 1, "none", LINE_FRAMING)
    times = {"clock": clock.monotonic, "sleep": clock.sleep}
    link = BK8500Transport(lambda: SimSerialPort(sim, line, **times), line, **times)
    link.open()
    for text, (page, itech, *more) in (SETS | QUERIES).items():
        parsed, end = parse(catalog, text), clock.monotonic() + 9
        form = parsed.form
        assert render(form, parsed.args) == text
        assert parsed.entry.page == str(page or f"{ITECH}{itech}")
        bk = page and f"manual, {BK}{page}"
        cited = [bk, f"manual, {ITECH}{itech}" if itech else bk]
        assert [catalog.backing(form, text, p) for p in ("bk", "itech")] == cited
        link.send(text, end)
        if text in SETS:
            effect, limits = more
            [arg] = form.args
            assert (form.effect, (arg.min, arg.max, arg.safety)) == (effect, limits)
            for tool in ("command_set", "command_live"):
                with pytest.raises(ToolError):
                    check_form(tool, catalog, parsed, "load")
            assert form.internal and sim.input_on is (text == "X21 1")
            clock.sleep(0.2)  # its readings are that far behind
        else:
            check_form("command_query", catalog, parsed, manual=True)
            contract = ReplyContract(form.reply, form.max_bytes, form.deadline_s)
            data = bytes.fromhex(link.receive(contract, end).decode("ascii"))
            assert (form.effect, data) == (Effect.PASSIVE, more[0].ljust(22, b"\0")), (
                text
            )
    heard = [e.detail for e in sim.log if e.kind in ("write", "query")]
    assert heard == [*SETS, *QUERIES]


def test_every_other_command_of_both_makers_is_refused_with_its_reason():
    catalog = load_catalog(CATALOGS / "bk_8500.json")
    sent = {
        f"X{e.header[2:]}{mark}"
        for e in catalog.entries
        for mark, form in (("", e.set), ("?", e.query))
        if form
    }
    assert sent == {text.split()[0] for text in SETS | QUERIES}
    for commands, why in REFUSED.items():
        for command in commands.split():
            for typed in (f"X{command} 1", f"X{command}?", f"x{command.lower()} 0"):
                with pytest.raises(CommandRefused, match=why) as refused:
                    parse(catalog, typed)
                assert refused.value.catalog
    listed = {f"0x{text[1:3]}" for text in SETS | QUERIES}
    listed |= {f"0x{c}" for commands in REFUSED for c in commands.split()}
    index = {e.header: e.page for e in load_index(CATALOGS / "bk_8500.index.json")}
    assert {e.header: e.page for e in catalog.entries} == index
    assert index.keys() == listed
    # A question's frame is that of a set of 0. So none may ask what is a set.
    for text in ("X21?", "X20?", "X24?", "X5F 0", "X21 2"):
        with pytest.raises(CommandRefused):
            parse(catalog, text)
