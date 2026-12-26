"""A driver that more than one link leads to: the entry in the bench file picks one."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from beamfind import daemon
from beamfind.config import ConfigError, UnitConfig, load_bench_bytes
from beamfind.instruments.base import Driver, IdentitySequence, check_driver
from beamfind.instruments.keysight34461a import Keysight34461A
from beamfind.instruments.rigol_dp800 import RigolDP800
from beamfind.instruments.tek_afg import TekAFGFamily
from beamfind.setup_tools import network_words
from beamfind.sim.vxi11 import SimAnswerer
from beamfind.transports import discovery
from beamfind.transports.base import AmbiguousIO
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.line import LineTransport
from beamfind.transports.open import Serial, Usbtmc, Vxi11, kind_of
from beamfind.transports.serial import LineFraming, LineSettings
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.transports.usbtmc import UsbtmcTransport, _without_class_requests
from tests.conftest import FakeClock
from tests.instruments.test_rigol_dp import BENCH
from tests.test_adapter_asks import LINK, Answers, behind_one, reachable
from tests.test_adapter_asks import installed as by_adapter
from tests.test_app_swap import write_bench
from tests.test_identify_port import FTDI, ask, cables  # noqa: F401
from tests.test_setup_tools import edit, edited, served, text

pytestmark = pytest.mark.anyio

LF_LINES = LineFraming(line_ending=b"\n", prompts=(), clear_byte=None)
CABLE = {"usb_vid": "0403", "usb_pid": "6001"}
LINE = {
    "baud": 9600,
    "data_bits": 8,
    "parity": "none",
    "stop_bits": 1,
    "flow_control": "none",
}
OEL = LINE | {"usb_vid": "1a86", "usb_pid": "7523", "baud": 115200}
NETWORK = {"address": "192.0.2.10", "link": "gpib0,1", "gateway_serial": "1234567"}


class TwoWays(RigolDP800):
    """By USB, or by its RS-232 port."""

    model = "twoways"
    reached_by = (Usbtmc(), Serial(LineTransport))
    line_framing = LF_LINES
    identity_sequence = IdentitySequence()
    over_network = False  # as in a class that hasn't shown it


class LineOrBus(Answers):
    """A meter by its RS-232 port, or behind an adapter."""

    reached_by = (Serial(LineTransport), Vxi11(behind_adapter=True, late_s=7))
    line_framing = LF_LINES
    identity_sequence = IdentitySequence(again_if_silent=True)


class UsbOrPort(Keysight34461A):
    """The same by USB, or by its own network port."""

    model = "answers"
    reached_by = (Usbtmc(), Vxi11(late_s=7))
    identity_sequence = IdentitySequence()


class AnyWay(TekAFGFamily):
    """A generator by its own network port, by USB or behind an adapter. Over USB more goes
    out than the question."""

    model = "answers"
    reached_by = (
        Vxi11(late_s=7),
        Usbtmc(TekAFGTransport),
        Vxi11(behind_adapter=True, late_s=7),
    )
    identity_sequence = TekAFGFamily.identity_sequence


def installed(path: Path) -> Path:
    """``path``, a bench file, with ``TwoWays`` in the drivers folder beside it."""
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir(exist_ok=True)
    (folder / "twoways.py").write_text(
        "from tests.test_links import TwoWays\n\n"
        'class DropIn(TwoWays):\n    model = "twoways"\n'
        "    identity_sequence = TwoWays.identity_sequence\n"
    )
    return path


def bench_with(tmp_path, **more) -> Path:
    """A bench file with one instrument on ``TwoWays``, and ``more`` in its entry."""
    extra = "".join(f"{name} = {value!r}\n" for name, value in more.items())
    entry = BENCH.replace("rigol_dp800", "twoways").replace(
        'driver = "twoways"\n', f'driver = "twoways"\n{extra}'
    )
    path = tmp_path / "bench.toml"
    path.write_text(f'state_dir = "{tmp_path / "state"}"\n{entry}')
    return installed(path)


@pytest.mark.parametrize(
    ("more", "kind", "transport"),
    [({}, "usbtmc", UsbtmcTransport), (CABLE | LINE, "serial", LineTransport)],
)
def test_the_entry_says_which_link_is_opened(
    tmp_path, monkeypatch, more, kind, transport
):
    path = bench_with(tmp_path, **more)
    daemon.check_bench(path, drivers_dir=tmp_path / daemon.DRIVERS_FOLDER)
    [unit] = load_bench_bytes(path)[0].units.values()
    assert kind_of(unit, TwoWays) == kind
    node = DeviceNode(Path("/dev/x"), "1-2", "1ab1", "0e11", unit.usb_serial)
    for find in ("find_usbtmc", "find_serial"):
        monkeypatch.setattr(discovery, find, lambda *ids, **by: node)
    # A line has no USBTMC class request to keep from it.
    opener = _without_class_requests(
        lambda: TwoWays.open_transport(unit), "psu", pytest.fail, "a reason"
    )
    assert type(opener()) is transport
    # Setup has found the device, and has line settings only for a cable.
    settings = LineSettings(9600, 8, "none", 1, "none", LF_LINES)
    found = TwoWays.transport_to(node, settings if more else None, lambda: None)
    assert type(found) is transport


@pytest.mark.parametrize(
    ("more", "says"),
    [
        (NETWORK, "by USBTMC or through a USB-serial cable, and this entry is for one"),
        (CABLE, "leaves out baud"),
        ({"usb_port": "1-2"}, "needs usb_serial and doesn't accept usb_port"),
    ],
)
async def test_an_entry_that_fits_no_link_is_refused_by_what_it_is_for(
    tmp_path, more, says
):
    folder = tmp_path / daemon.DRIVERS_FOLDER
    with pytest.raises(ConfigError, match=says):
        daemon.check_bench(bench_with(tmp_path, **more), drivers_dir=folder)
    # Setup shows both ways, and says the same of what's missing or doesn't fit.
    async with served(installed(write_bench(tmp_path))) as (_, client):
        supported = edited(await client.call_tool("bench_scan"))["supported"]
        ways = {
            row["connects_by"]: row["sends"] is not None
            for row in supported
            if row["driver"] == "twoways"
        }
        assert ways == {"USB": False, "serial cable": True}
        after = {"driver": "twoways", **more}
        refused = text(await edit(client, "psu2", after=after))
        expected = {"address": says, "usb_vid": "baud, data_bits"}
        assert expected.get(next(iter(more)), "usb_port") in refused


OWN = {"address": "192.0.2.10", "instrument_serial": "MY1234567"}
LIMITS = {"CH1": {"high": 1.0, "low": -1.0, "load": 50}}
GENERATOR = {"limits": LIMITS, "wiring": {"CH1": "nothing"}}


@pytest.mark.parametrize(
    ("cls", "entry", "opens", "lacks"),
    [
        (LineOrBus, NETWORK, "192.0.2.10 gpib0,1", "gateway_serial"),
        (
            UsbOrPort,
            OWN | {"current_jack": "none"},
            "192.0.2.10 inst0",
            "instrument_serial",
        ),
        (AnyWay, OWN | GENERATOR, "192.0.2.10 inst0", "instrument_serial"),
        (AnyWay, NETWORK | GENERATOR, "192.0.2.10 gpib0,1", "gateway_serial"),
    ],
)
def test_a_network_link_stands_beside_another(cls, entry, opens, lacks):
    check_driver(cls)
    given = {"name": "meter", "driver": "answers", "wiring_date": "2026-12-26"}
    given["wiring"] = dict.fromkeys(("volts", "current", "vm_comp"), "nothing")
    unit = UnitConfig(**(given | entry))
    transport = cls.open_transport(unit)
    assert (transport.node, transport._late_s) == (opens, 7)
    assert transport.adapter_due is ("link" in entry)
    # Setup asks through no driver that only inherits how.
    heir, kind = type("Heir", (cls,), {}), kind_of(unit, cls)
    assert network_words(cls, kind) and network_words(heir, kind) is None
    asked = []

    def silent(entry):
        asked.append(entry)
        raise AmbiguousIO("read", "*IDN?", "nothing came")

    with pytest.raises(
        AmbiguousIO
    ):  # and only on a serial line would it be asked again
        ctx = SimpleNamespace(query=silent, clear=lambda: None)
        Driver.identify(cls(unit), ctx)
    assert len(asked) == 1
    with pytest.raises((ConfigError, ValidationError), match=f"{lacks}|link"):
        cls(UnitConfig(**(given | entry | {lacks: None})))
    other = {**entry, "usb_serial": "MY1234567"}
    with pytest.raises(ConfigError, match="can't give usb_serial"):
        cls(UnitConfig(**(given | other)))


@pytest.mark.parametrize("cls", ["LineOrBus", "AnyWay"])
async def test_setup_asks_at_the_link_that_the_tool_is_for(
    tmp_path,
    monkeypatch,
    cables,  # noqa: F811
    cls,
):
    """Nobody answers, and only a serial line is asked again for that. Over a network one
    question goes out, whatever its driver sends over USB."""
    silent = SimpleNamespace(
        gone=False,
        receive_bytes=lambda data, now: None,
        output=lambda now, settings: b"",
        line_settings_match=lambda settings: True,
    )
    cables.plug("ttyUSB0", "1-3", silent, **FTDI)
    b = behind_one(FakeClock())
    b.meter.sim.handle = lambda message: None
    path = by_adapter(write_bench(tmp_path), cls, "tests.test_links")
    async with served(path) as (app, client):
        call = await reachable(monkeypatch, b, app)(client.call_tool)
        if cls == "AnyWay":
            rows = edited(await client.call_tool("bench_scan"))["supported"]
            port, adapter = (
                {name: row[name] for name in ("sends", "note")}
                for row in rows
                if (row["driver"], row["connects_by"]) == ("answers", "network")
            )
            wrong = edited(
                await client.call_tool("bench_identify_network", call | port)
            )
            assert wrong["outcome"] == "not_asked"
            says = {b"*IDN?\n": b"TEKTRONIX,AFG2021,1234567,SCPI:99.0 FV:1.1.9\n"}
            for link, words in ((call["link"], adapter), (None, port)):
                there = b.server.devices[link or "inst0"] = SimAnswerer(says)
                asked = edited(
                    await client.call_tool(
                        "bench_identify_network", call | words | {"link": link}
                    )
                )
                assert asked["outcome"] == "identified", asked
                assert there.heard == [b"*IDN?\n"]
            # With its own port alone, too, limits can be shown before there's an entry.
            alone = {"reached_by": (Vxi11(),), "vid": None}
            alone["identity_sequence"] = IdentitySequence()
            alone["models"] = tuple(replace(row, pid=None) for row in AnyWay.models)
            for name, value in alone.items():
                monkeypatch.setattr(f"tests.test_links.AnyWay.{name}", value)
            proposed = {"driver": "answers", "limits": LIMITS}
            shown = await client.call_tool("bench_file_read", {"proposed": proposed})
            assert edited(shown)["shown"]
            return
        asked = edited(await client.call_tool("bench_identify_network", call))
        assert (asked["outcome"], b.meter.heard) == ("no_answer", ["*IDN?"])
        app.scan_root = cables.root
        rows = edited(await client.call_tool("bench_scan"))["supported"]
        [row] = [
            row
            for row in rows
            if (row["driver"], row["connects_by"]) == ("answers", "serial cable")
        ]
        words = {name: row[name] for name in ("sends", "note")}
        asked = await ask(client, "1-3", "answers", **words)
        assert asked["outcome"] == "no_answer", asked
        assert cables.log == ["open, raised", b"*IDN?\n", b"*IDN?\n", "close"]


def in_the_file(serial="1234567", **link):
    """An entry ``gen`` by USB, a cable or an adapter, with limits if it has outputs."""
    known = link | ({} if "link" in link else {"instrument_serial": serial})
    limits = "limits.CH1 = { high = 1, low = -1, load = 50 }"
    limits = "" if "usb_vid" in link else limits
    lines = "\n".join(f"{name} = {json.dumps(value)}" for name, value in known.items())
    return (
        f'\n[units.gen]\ndriver = "answers"\nwiring_date = 2026-12-26\n{lines}\n{limits}\n'
        'wiring = { volts = "nothing", current = "nothing", vm_comp = "nothing" }\n'
    )


@pytest.mark.parametrize(
    ("cls", "filed", "link", "note", "add"),
    [
        (AnyWay, in_the_file(usb_serial="A1"), LINK, "remove that entry", "so first"),
        (AnyWay, in_the_file(usb_serial="A1"), None, "remove that entry", "the same"),
        (AnyWay, in_the_file(**NETWORK), None, "`gen` before", ""),
        # Every one of these gives 0 for its serial number, so it may be another.
        (LineOrBus, in_the_file("0", **CABLE | LINE, usb_serial="A1"), LINK, "", ""),
    ],
    ids=["by USB, then GPIB", "by USB, then its port", "by GPIB first", "no serial"],
)
async def test_setup_sees_one_that_is_in_the_file_by_another_link(
    tmp_path, monkeypatch, cls, filed, link, note, add
):
    """Two entries for one instrument could undo each other's limits. ``note`` is what
    setup says, and ``add`` why the add is refused, if it is."""
    b = behind_one(FakeClock())
    path = by_adapter(write_bench(tmp_path), cls.__name__, "tests.test_links")
    path.write_text(path.read_text() + filed)
    said = b"TEKTRONIX,AFG2021,1234567,SCPI:99.0 FV:1.1.9\n"
    rest, more = GENERATOR, {"shown": ["CH1 −1 V to +1 V at 50 Ω"]}
    if cls is LineOrBus:
        said, more = b"Keysight Technologies,34461A,0,1.0\n", {}
        wiring = dict.fromkeys(("volts", "current", "vm_comp"), "nothing")
        rest = {"wiring": wiring, "unconfirmed": True}
    b.server.devices[link or "inst0"] = SimAnswerer({b"*IDN?\n": said})
    async with served(path) as (app, client):
        call = await reachable(monkeypatch, b, app)(client.call_tool) | {"link": link}
        rows = edited(await client.call_tool("bench_scan"))["supported"]
        [row] = [
            row
            for row in rows
            if (row["driver"], row["connects_by"]) == ("answers", "network")
            and ("the adapter" in row["sends"]) is (link is not None)
        ]
        call |= {name: row[name] for name in ("sends", "note")}
        asked = edited(await client.call_tool("bench_identify_network", call))
        assert note in " ".join(asked["notes"]) and asked["model"], asked
        assert (asked["add"] is None) is bool(add), asked
        own = {"link": link, "gateway_serial": asked["adapter_serial"]}
        own = own if link else {"instrument_serial": "1234567"}
        after = {"driver": "answers", "address": call["address"], **own, **rest}
        after["wiring_date"] = "2026-12-26"
        added = await edit(client, "gen2", after=after, **more)
        assert added.is_error is bool(add) and add in text(added), text(added)


@pytest.mark.parametrize(
    ("links", "says"),
    [
        ((Usbtmc(), Usbtmc()), "two links of one kind"),
        ((Usbtmc(), Vxi11(behind_adapter=True)), "say over_network"),
        ((Usbtmc(), Vxi11()), "say over_network"),
        ((), "a tuple of links"),
        ((Usbtmc(), "serial"), "a tuple of links"),
        (Usbtmc(), "a tuple of links"),  # a comma forgotten
        ((Usbtmc(), Serial()), "needs a prompt after each line"),
        ((Usbtmc(LineTransport),), "LineTransport on the wrong link"),
        ((Usbtmc(), Serial(UsbtmcTransport)), "UsbtmcTransport on the wrong link"),
        ((Usbtmc(TekAFGTransport),), "must name plain Usbtmc"),
    ],
)
def test_links_that_do_not_go_together_are_refused(links, says):
    check_driver(TwoWays)
    own = {"identity_sequence": IdentitySequence()}
    wrong = type("Wrong", (TwoWays,), {"model": "wrong", "reached_by": links, **own})
    with pytest.raises(TypeError, match=says):
        check_driver(wrong)
