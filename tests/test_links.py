"""A driver that more than one link leads to: the entry in the bench file picks one."""

from pathlib import Path

import pytest

from beamfind import daemon
from beamfind.config import ConfigError, load_bench_bytes
from beamfind.instruments.base import IdentitySequence, check_driver
from beamfind.instruments.fluke45 import Fluke45Family
from beamfind.instruments.owon_oel import OwonOELFamily
from beamfind.instruments.rigol_dp800 import RigolDP800
from beamfind.instruments.tek_afg import TekAFGFamily
from beamfind.transports import discovery
from beamfind.transports.discovery import DeviceNode
from beamfind.transports.line import LineTransport
from beamfind.transports.open import Serial, Usbtmc, Vxi11, kind_of, link_of
from beamfind.transports.owon_oel import OwonOELTransport
from beamfind.transports.serial import LineFraming, LineSettings, SerialTransport
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.transports.usbtmc import UsbtmcTransport, _without_class_requests
from tests.instruments.test_rigol_dp import BENCH
from tests.test_app_swap import write_bench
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


@pytest.mark.parametrize(
    ("links", "says"),
    [
        ((Usbtmc(), Usbtmc()), "two links of one kind"),
        ((Usbtmc(), Vxi11(behind_adapter=True)), "nothing else can lead to it"),
        ((), "a tuple of links"),
        ((Usbtmc(), "serial"), "a tuple of links"),
        (Usbtmc(), "a tuple of links"),  # a comma forgotten
        ((Usbtmc(), Serial()), "needs a prompt after each line"),
    ],
)
def test_links_that_do_not_go_together_are_refused(links, says):
    check_driver(TwoWays)
    wrong = type("Wrong", (TwoWays,), {"model": "wrong", "reached_by": links})
    with pytest.raises(TypeError, match=says):
        check_driver(wrong)


def afg_unit(unit_config):
    return unit_config(driver="tek_afg", limits={"CH1": {}}, wiring={})


def load_unit(unit_config):
    return unit_config(driver="owon_oel", **OEL, usb_serial="A1", limits={}, wiring={})


def meter_unit(unit_config):
    return unit_config(driver="fluke45", **CABLE, **LINE, limits={}, wiring={})


@pytest.mark.parametrize("says", ["super", "kind", "simulator", "name"])
@pytest.mark.parametrize(
    ("family", "make", "transport"),
    [
        (TekAFGFamily, afg_unit, TekAFGTransport),
        (OwonOELFamily, load_unit, OwonOELTransport),
        (Fluke45Family, meter_unit, SerialTransport),
    ],
)
def test_a_driver_derived_from_a_built_in_keeps_its_link(
    unit_config, monkeypatch, family, make, transport, says
):
    """However it speaks of the link, as such drivers did before ``reached_by``. Without
    it a load's turn-off never went out."""

    class Pretend(transport):
        """For the simulator alone."""

    def open_transport(cls, unit):
        return super(mine, cls).open_transport(unit)

    def by_name(cls, unit):
        assert cls.sim_transport is transport
        return super(mine, cls).open_transport(unit)

    more = {
        "super": {"open_transport": classmethod(open_transport)},
        "kind": {"transport_kind": family.transport_kind},
        "simulator": {"sim_transport": Pretend},
        "name": {"open_transport": classmethod(by_name)},
    }[says]
    mine = type("Mine", (family,), {"model": "mine", **more})
    check_driver(mine)
    node = DeviceNode(Path("/dev/x"), "1-2", "0699", "0349", "A1")
    for find in ("find_usbtmc", "find_serial"):
        monkeypatch.setattr(discovery, find, lambda *ids, **by: node)
    unit = make(unit_config)
    assert type(mine.open_transport(unit)) is transport
    simulated = link_of(mine, unit, simulated=True).transport
    assert simulated is (Pretend if says == "simulator" else transport)
