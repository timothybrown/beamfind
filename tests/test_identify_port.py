"""bench_identify_port: what setup may open and send on a serial cable.

Each instrument is simulated at the far end of a cable in a fake sysfs, and reached
through its family's real transport and ``open_serial_port``. Only pyserial is a stand-in.
"""

import errno
import fcntl
import re
import sys
import termios
import time
import tomllib
from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace

import anyio
import pytest

from beamfind import setup_record, setup_tools
from beamfind.config import LINE_FIELDS, UnitConfig
from beamfind.instruments.base import CallContext, ToolError
from beamfind.setup_tools import IdentifyPortArgs
from beamfind.sim.ar488 import SimAr488
from beamfind.sim.fluke45 import SimDMM4020
from beamfind.sim.hp3488a import Sim3488A
from beamfind.sim.hp34401a import Sim34401A, SimLine34401A
from beamfind.sim.hp_e3631a import SimLineE3631A
from beamfind.sim.keithley2000 import SimLine2000
from beamfind.sim.korad_ka import SimKoradKA
from beamfind.sim.owon_oel import SimOwonOEL
from beamfind.sim.owon_spe import SimOwonSPE
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports import ar488, serial
from beamfind.transports.serial import LineFraming, LineSettings
from beamfind.workers import Authority
from tests.test_app_swap import write_bench
from tests.test_first_contact import lose_reply
from tests.test_server import new_session, settle, text, wait_for
from tests.test_setup_tools import (
    cancel_from_inside,
    drop_in_meter,
    edit,
    edited,
    served,
    table,
)
from tests.transports.test_discovery import FakeTtys

pytestmark = pytest.mark.anyio

FTDI = {"vid": "0403", "pid": "6001", "serial": "A1B2C3D4"}
CH340 = {"vid": "1a86", "pid": "7523", "serial": None}
LINE = {"data_bits": 8, "parity": "none", "stop_bits": 1, "flow_control": "none"}
BAUD = {"owon_oel": 115200, "owon_spe": 115200}  # any other is at 9600
RAISES = "Opening this port raises DTR and RTS, which resets some boards."
LOWERS = (
    "Beamfind lowers DTR and RTS on this port. They may pulse as it opens, which resets"
    " some boards."
)
CTRL_C = "Ctrl-C. If that's answered, *IDN? once. Nothing else."
AT_EACH = (
    "Ctrl-C once at each speed, in this order: baud, then other_speeds. A meter set to"
    " another speed gets it as noise. No speed is tried after the first that's answered,"
    " which gets *IDN? once. Nothing else. It can take about 1 s for each speed, and"
    " 2 s for *IDN?. 9600 8N1 is"
    " the factory setting, not read from the menu."
)
LOAD_TABLE = """
[units.load]
driver = "owon_oel"
usb_port = "1-2"
usb_vid = "1a86"
usb_pid = "7523"
instrument_serial = "1234567"
baud = 115200
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-21
limits = { INPUT = { volts = 30, amps = 2, watts = "none" } }
wiring = { INPUT = "supply CH1" }
"""


# A 34401A, which gives 0 for its serial number, as they all do.
HP_LINE = {"data_bits": 7, "parity": "even", "stop_bits": 2}
HP_WIRES = ("volts", "current", "vm_comp")
HP_TABLE = """
[units.dmm]
driver = "hp34401a"
usb_port = "1-2"
usb_vid = "1a86"
usb_pid = "7523"
instrument_serial = "0"
baud = 9600
data_bits = 7
parity = "even"
stop_bits = 2
flow_control = "none"
wiring_date = 2026-12-26
unconfirmed = true
wiring = { volts = "nothing", current = "nothing", vm_comp = "nothing" }
"""


class Port(SimSerialPort):
    """pyserial's ``Serial``. Like the kernel, it opens with DTR and RTS raised unless
    they were lowered first."""

    def __init__(self, cables, port, baudrate, bytesize, parity, stopbits, **more):
        flows = [name for name in ("xonxoff", "rtscts", "dsrdtr") if more[name]]
        parities = {"N": "none", "E": "even", "O": "odd"}
        self.lines = LineSettings(
            *(baudrate, bytesize, parities[parity], stopbits),
            *("".join(flows) or "none", LineFraming()),
        )
        assert more["exclusive"] is True
        self.cables, self.port, self.dtr, self.rts = cables, port, True, True
        if port is not None:
            self.open()

    def open(self):
        self.cables.log.append("open, raised" if self.dtr or self.rts else "open, low")
        came = self.cables.as_its_opened()
        sim = self.cables.behind[self.port]
        super().__init__(sim, self.lines, clock=time.monotonic, sleep=time.sleep)
        self._received += came or b""

    @property
    def baudrate(self):
        return self.settings.baud

    @baudrate.setter
    def baudrate(self, baud):
        self.cables.log.append(baud)
        SimSerialPort.baudrate.fset(self, baud)
        self._received += self.cables.as_its_changed() or b""

    def write(self, data):
        self.cables.log.append(bytes(data))
        super().write(data)
        self._received += self.cables.as_its_sent() or b""
        return len(data)

    def close(self):
        self.cables.log.append("close")
        super().close()

    def fileno(self):
        return -1


class Cables(FakeTtys):
    """``log`` has every open, write, change of speed and close of a port, in order.
    What ``as_its_opened``, ``as_its_changed`` (its speed) and ``as_its_sent`` return
    comes in then, whatever the speed."""

    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path / "sys")
        self.behind, self.log = {}, []
        self.as_its_opened = self.as_its_changed = self.as_its_sent = lambda: None
        self.dev.mkdir()
        monkeypatch.setattr(setup_tools, "DEV_ROOT", self.dev)
        pyserial = SimpleNamespace(Serial=partial(Port, self))
        monkeypatch.setitem(sys.modules, "serial", pyserial)
        monkeypatch.setattr(termios, "tcgetattr", lambda fd: [0] * 7)
        monkeypatch.setattr(termios, "tcsetattr", lambda *args: None)
        # Only Linux says which start of the computer this is.
        boot = tmp_path / "bus_boot"
        boot.write_text("this start of the computer")
        monkeypatch.setattr(setup_record, "BOOT_ID", boot)

    def plug(self, name, usb_path, sim, *, devnum=5, product="USB Serial", **ids):
        self.add_cable(name, usb_path, **ids)
        self.set_attribute(usb_path, "devnum", str(devnum))
        self.set_attribute(usb_path, "product", product)
        (self.bus_devices / usb_path).symlink_to(self._usb_dir(usb_path))
        (self.dev / name).touch()
        self.behind[str(self.dev / name)] = sim
        return sim


@pytest.fixture
def cables(tmp_path, monkeypatch):
    return Cables(tmp_path, monkeypatch)


def bench(folder, *tables):
    """The example bench file, with ``tables`` after its own."""
    path = write_bench(folder)
    path.write_text("".join([path.read_text(), *tables]))
    return path


async def approved(client, usb_path, driver, **changes) -> dict:
    """The call as Claude makes it from a scan, for the cable at ``usb_path``."""
    scan = edited(await client.call_tool("bench_scan"))
    [port] = [p for p in scan["serial_ports"] if p["usb_path"] == usb_path]
    model = {
        "dmm4020": "TEKTRONIX DMM4020",
        "owon_oel": "OWON OEL1520",
        "hp34401a": "HEWLETT-PACKARD 34401A",
        "hp_e3631a": "HEWLETT-PACKARD E3631A",
        "keithley2000": "KEITHLEY INSTRUMENTS INC. 2000",
        "korad_ka": "KORAD KA3005P",
        "owon_spe": "OWON SPE6103",
        "bk_8500": "BK Precision 8500",
        "itech_it8500": "ITECH IT8512+",
    }.get(driver)
    rows = [
        row
        for row in scan["supported"]
        if model in row["models"] and row["connects_by"] == "serial cable"
    ]
    words = {name: rows[0][name] or "" if rows else "" for name in ("sends", "note")}
    if rows and "other_speeds" in changes:
        words["sends"] = rows[0]["sends_with_other_speeds"] or ""
    line = {**LINE, "baud": BAUD.get(driver, 9600)}
    call = {**words, **line, "driver": driver}
    return {**call, "cable": port["cable"], "port": port["node"], **changes}


async def ask(client, usb_path, driver, **changes) -> dict:
    call = await approved(client, usb_path, driver, **changes)
    result = await client.call_tool("bench_identify_port", call)
    # In words a newcomer can use: no exception's class.
    assert not re.search(r"[a-z](Error|IO|Gone|Exceeded|Uncertain)\b", text(result))
    return edited(result)["asked"]


async def test_a_port_opens_only_by_the_prompt(tmp_path, cables):
    cables.plug("ttyUSB0", "1-3", SimDMM4020(), **FTDI)

    async def no_progress(progress, total, message) -> None:
        pass

    async with served(write_bench(tmp_path)) as (app, client):
        app.scan_root = cables.root
        call = await approved(client, "1-3", "dmm4020")
        spec = app.registry.get("bench_identify_port")
        assert spec.marked
        session = new_session()
        for route in ("none", "arming", "safe"):
            by_route = CallContext(
                session=session,
                app=app,
                authority=Authority(session.token, session.label, route),
                report_progress=no_progress,
            )
            with pytest.raises(ToolError, match="an arming grant never covers it"):
                await spec.handler(by_route, IdentifyPortArgs.model_validate(call))
        armed = {"tool": "bench_identify_port", "arguments": call}
        refused = await client.call_tool("bench_armed_call", armed)
        assert refused.is_error and "cannot run under an arming grant" in text(refused)
        assert cables.log == []
        assert (await ask(client, "1-3", "dmm4020"))["outcome"] == "identified"


async def test_an_older_korad_is_known_by_its_model_and_its_port(tmp_path, cables):
    """It gives no serial number to compare, its cable's isn't used, and it has no menu."""
    sim = cables.plug("ttyUSB0", "1-3", SimKoradKA(serial=None), **FTDI)
    async with served(write_bench(tmp_path)) as (app, client):
        app.scan_root = cables.root
        scan = edited(await client.call_tool("bench_scan"))
        notes = " ".join(scan["serial_ports"][0]["notes"])
        assert "For `korad_ka`, copy `usb_path` into `usb_port`" in notes
        call = await approved(client, "1-3", "korad_ka")
        result = await client.call_tool("bench_identify_port", call)
        asked = edited(result)["asked"]
        assert asked["serial"] is None and "compare the model" in text(result)
        assert asked["add"]["instrument_serial"] == "KORAD/KA3005P/V2.0"
        sim.switch_off()
        silent = await ask(client, "1-3", "korad_ka")
        assert silent["outcome"] == "no_answer" and "once more" in silent["reason"]
        assert "baud" not in silent["reason"] and "SCPI" not in silent["reason"]


async def test_an_owon_supply_is_added_by_its_port_with_its_shutoffs(tmp_path, cables):
    """Its USB chip gives no number. One whose first answer is lost is asked once more."""
    sim = cables.plug("ttyUSB0", "1-3", SimOwonSPE(), **CH340)
    answers = iter([None])
    sim.spoil = lambda asked, answer: next(answers, answer)
    async with served(write_bench(tmp_path)) as (app, client):
        app.scan_root = cables.root
        asked = await ask(client, "1-3", "owon_spe")
        assert cables.log[1:] == [b"*IDN?\n", b"*IDN?\n", "close"]
        assert (asked["model"], asked["firmware"]) == ("SPE6103", "V5.2.0")
        add = asked["add"]
        assert (add["usb_port"], add.get("usb_serial")) == ("1-3", None)
        limits = {"volts": 12, "amps": 1, "supply_volts_cap": True}
        rest = {"wiring_date": "2026-12-28", "wiring": {"CH1": "a board"}}
        after = add | rest | {"limits": {"CH1": limits}}
        refused = await edit(client, "psu", after=after)
        assert "Ask the user whether they accept that" in text(refused)
        after["unconfirmed"] = True
        edited(await edit(client, "psu", after=after))
        assert (await table(client, "psu"))["limits"]["CH1"].items() >= limits.items()


def cable(**changes):
    return lambda call: {"cable": {**call["cable"], **changes}}


# The cable, the driver, what differs from the right call, and why it's refused. The bench
# file has the load at 1-2, and one it had at the start, at 1-5, was removed since.
REFUSED = {
    "in the bench file": ("1-2", "owon_oel", {}, "of `load`, which is in"),
    "removed": ("1-5", "owon_oel", {}, "was `spare`, which was removed"),
    "a worker's": ("1-6", "dmm4020", {}, "connects to it as `other`"),
    "a USB instrument": ("1-7", "dmm4020", {}, "Ask it with bench_identify."),
    "gone": ("1-3", "dmm4020", cable(usb_path="1-9"), "Call bench_scan again"),
    "devnum": ("1-3", "dmm4020", cable(devnum=4), "no longer has device 4"),
    "vid": ("1-3", "dmm4020", cable(vid="0404"), "another device now"),
    "pid": ("1-3", "dmm4020", cable(pid="6002"), "another device now"),
    "serial": ("1-3", "dmm4020", cable(usb_serial="A9"), "another device now"),
    "no serial": ("1-3", "dmm4020", cable(usb_serial=None), "another device now"),
    "name": ("1-3", "dmm4020", cable(name="a meter"), "isn't named as"),
    "port": ("1-3", "dmm4020", {"port": "/dev/ttyUSB1"}, "not /dev/ttyUSB1"),
    "USB driver": ("1-3", "keithley2230", {}, "not through a serial port"),
    "no such driver": ("1-3", "nosuch", {}, "hasn't loaded a driver 'nosuch'"),
    "no sequence": ("1-3", "serialmeter", {}, "sequence. bench_file_edit adds it"),
    "flow control": ("1-3", "dmm4020", {"flow_control": "rtscts"}, "not 'rtscts'"),
    # Its real reason, though the words are wrong too.
    "baud": ("1-4", "owon_oel", {"baud": 9600, "note": "x"}, "Correct baud"),
    "a cable without a number": ("1-4", "dmm4020", {}, "reports no USB serial number"),
    "stop bits": ("1-4", "hp34401a", {}, "always 2 stop bits"),
    "a Keithley's": ("1-4", "keithley2000", {"baud": 300}, "300 baud is too slow"),
    "another cable": ("1-3", "owon_oel", {}, "the load's own USB port"),
    "sends": ("1-3", "dmm4020", {"sends": "*IDN? once. Nothing else."}, "own words"),
    "note": ("1-3", "dmm4020", {"note": LOWERS}, "own words"),
    # A list of speeds.
    "speed": ("1-3", "dmm4020", {"other_speeds": [4800, 38400]}, "300, not 38400"),
    "first speed": ("1-3", "dmm4020", {"baud": 38400, "other_speeds": [300]}, "not 38"),
    "a Fluke 45's": ("1-3", "fluke45", {"other_speeds": [19200]}, "300, not 19200"),
    "speed twice": ("1-3", "dmm4020", {"other_speeds": [300, 9600]}, "speed once"),
    "a load's": ("1-4", "owon_oel", {"other_speeds": [9600]}, "no list of speeds"),
    "native USB": ("1-8", "dmm4020", {"other_speeds": [4800]}, "ignores the speed"),
    "one speed's words": (
        *("1-3", "dmm4020"),
        *({"other_speeds": [4800], "sends": CTRL_C}, "own words"),
    ),
    "a list's words": ("1-3", "dmm4020", {"sends": AT_EACH}, "own words"),
}


async def test_a_port_that_isnt_as_approved_is_never_opened(tmp_path, cables):
    spare = LOAD_TABLE.replace("units.load", "units.spare").replace("1-2", "1-5")
    spare = spare.replace("1234567", "7654321")
    path = bench(tmp_path, LOAD_TABLE, spare)
    drop_in_meter(path)
    for minor, port in enumerate(("1-2", "1-4", "1-5")):
        cables.plug(f"ttyUSB{minor}", port, SimOwonOEL(), **CH340)
    for minor, port in ((3, "1-3"), (6, "1-6")):
        ids = {**FTDI, "serial": f"A{minor}"}
        cables.plug(f"ttyUSB{minor}", port, SimDMM4020(), **ids)
    cables.plug("ttyACM0", "1-7", SimDMM4020(), vid="05e6", pid="2230", serial="S1")
    cables.plug("ttyACM1", "1-8", SimDMM4020(), **{**FTDI, "serial": "A8"})
    async with served(path) as (app, client):
        app.scan_root = cables.root
        await settle(app)
        edited(await edit(client, "spare", before=await table(client, "spare")))
        with app.device_locks.held("1-6", 5, unit="other"):
            pass
        for name, (port, driver, changes, why) in REFUSED.items():
            if callable(changes):
                changes = changes(await approved(client, port, driver))
            asked = await ask(client, port, driver, **changes)
            assert asked["outcome"] == "not_asked" and why in asked["reason"], name
        call = await approved(client, "1-3", "dmm4020")
        app.scan_root, root = None, app.scan_root
        simulated = await client.call_tool("bench_identify_port", call)
        assert "running a simulation" in text(simulated)
        app.scan_root, app.draining = root, True
        stopping = await client.call_tool("bench_identify_port", call)
        assert stopping.is_error and "restarting" in text(stopping)
        app.draining = False
        assert cables.log == [] and not app.setup_record.path.exists()
        # The scan says so too, of a cable that can't be asked about.
        ports = edited(await client.call_tool("bench_scan"))["serial_ports"]
        offered = {p["usb_path"]: "that lists its model" in str(p) for p in ports}
        assert [port for port, can in offered.items() if can] == ["1-8", "1-4", "1-3"]


ONCE_MORE = (
    "*IDN? once, and once more only if another message garbles the reply. Nothing else."
)
IF_SILENT = "*IDN? once, and once more only if no whole reply comes. Nothing else."


REMOTE = (
    "*IDN? once. If no whole reply comes, SYSTem:REMote, which puts it in remote and changes"
    " no output, and *IDN? once more. Nothing else."
)


UNUSUAL = {"baud": 4800, "data_bits": 7, "parity": "even", "stop_bits": 2}


def unusual(sim):
    """A meter at other line settings, that adds a digit to its serial."""
    sim.turn("line_settings", LineSettings(*UNUSUAL.values(), "none", LineFraming()))
    sim.set_extra_serial_digit(4)


# What the prompt says, what setup needs beside what it found, and the wiring to write.
METER_WIRES = ("volts", "current", "connector")
FAMILIES = {
    "dmm4020": (SimDMM4020, CTRL_C, RAISES, "current_jack", METER_WIRES),
    "owon_oel": (SimOwonOEL, ONCE_MORE, LOWERS, "limits", ()),
    "hp34401a": (SimLine34401A, IF_SILENT, RAISES, "unconfirmed", HP_WIRES),
    "keithley2000": (SimLine2000, IF_SILENT, RAISES, "unconfirmed", HP_WIRES),
    "hp_e3631a": (SimLineE3631A, REMOTE, RAISES, "limits unconfirmed", ()),
}


def no_number(sim):
    sim.serial = "0"


def first_lost(sim):
    """The first line after each opening of the port."""
    sim.serial, sim.port_opened = "1234567", lambda now: setattr(sim, "deaf", 1)


def in_local(sim):
    """At each opening of the port, and silent there. Its name stands for its number."""
    opened, sim.serial = sim.port_opened, "HEWLETT-PACKARD/E3631A/2.1-5.0-1.0"
    sim.port_opened = lambda now: (sim.local(), opened(now))


def old_reading(sim):
    sim.identity = "+5.00000000E+00"


GPIB_TABLE = """
[units.gpib]
driver = "hp34401a"
address = "192.0.2.10"
link = "gpib0,22"
gateway_serial = "1234567"
wiring_date = 2026-12-26
wiring = { volts = "nothing", current = "nothing", vm_comp = "nothing" }
"""
PORT = 'usb_port = "1-2"'
# Three more 34401As in the bench file, on other cables, and what setup says of each, and of
# the one behind an adapter.
OTHERS = {
    "dmma": HP_TABLE.replace(PORT, 'usb_serial = "A1"'),
    "dmmb": HP_TABLE.replace(PORT, 'usb_serial = "A2"'),
    "far": HP_TABLE.replace(PORT, 'usb_port = "1-9"').replace("1a86", "0403"),
}
FILED = [
    f"The bench file has `{name}` {where}. If this is that meter, {step}."
    for name, where, step in (
        ("dmm", "at USB port 1-2", "change its usb_port instead"),
        *(
            (name, where, f"remove `{name}` before you add this one")
            for name, where in (
                ("dmma", "with the cable whose USB serial is A1"),
                ("dmmb", "with the cable whose USB serial is A2"),
                ("far", "at USB port 1-9"),
                ("gpib", "behind an adapter"),
            )
        ),
    )
]


@pytest.mark.parametrize(
    ("driver", "change", "outcome", "sent"),
    [
        ("dmm4020", unusual, "identified", [b"\x03", b"*IDN?\r\n"]),
        ("dmm4020", lambda sim: sim.mute(True), "no_answer", [b"\x03"]),
        ("owon_oel", None, "identified", [b"*IDN?\n"]),
        ("owon_oel", lose_reply, "no_answer", [b"*IDN?\n"]),
        # A serial that can't be the label's.
        (
            "dmm4020",
            lambda sim: setattr(sim, "serial", "NOT-SET"),
            *("not_usable", [b"\x03", b"*IDN?\r\n"]),
        ),
        # Beamfind only recognises this one.
        ("owon_oel", "OEL8511", "identified", [b"*IDN?\n"]),
        # Another says 0 too. Only a meter's port tells them apart: a load's timers go by
        # its serial number.
        ("hp34401a", no_number, "identified", [b"*IDN?\n"]),
        ("hp34401a", old_reading, "not_usable", [b"*IDN?\n"]),
        ("keithley2000", first_lost, "identified", [b"*IDN?\r"] * 2),
        ("owon_oel", no_number, "identified", [b"*IDN?\n"]),
        (
            *("hp_e3631a", in_local, "identified"),
            [b"*IDN?\n", b"SYSTem:REMote\n", b"*IDN?\n"],
        ),
    ],
)
async def test_a_port_gets_what_the_prompt_says_and_is_closed(
    driver, change, outcome, sent, tmp_path, cables
):
    meter = driver == "dmm4020"
    make_sim, sends, note, lacks, wires = FAMILIES[driver]
    sim = make_sim()
    if callable(change):
        change(sim)
    elif change is not None:
        sim.model = change
    other = [LOAD_TABLE.replace("1234567", "0")]
    if driver == "hp34401a":
        more = [t.replace("units.dmm", f"units.{name}") for name, t in OTHERS.items()]
        other = [HP_TABLE, *more, GPIB_TABLE]
    other = other if change is no_number else []
    cables.plug("ttyUSB0", "1-3", sim, **(FTDI if meter else CH340))
    path = bench(tmp_path, *other)
    async with served(path) as (app, client):
        app.scan_root = cables.root
        line = UNUSUAL if change is unusual else {}
        line = HP_LINE if driver == "hp34401a" else line
        line = {"stop_bits": 2} if driver == "hp_e3631a" else line
        call = await approved(client, "1-3", driver, **line)
        assert (call["sends"], call["note"]) == (sends, note)
        # A long prompt opens at its end, so these are what the user sees first.
        assert [*call["cable"]][-1] == "name"
        assert [*IdentifyPortArgs.model_fields][-3:] == ["baud", "driver", "port"]
        asked = await ask(client, "1-3", driver, **line)
        assert asked["outcome"] == outcome
        opened = "open, raised" if note == RAISES else "open, low"
        assert cables.log == [opened, *sent, "close"]
        if outcome == "no_answer":
            advice = "again with the menu's" if meter else "set the instrument to match"
            assert advice in asked["reason"] and asked["add"] is None
            assert "close its menu" in asked["reason"]
        elif outcome == "not_usable":
            helps = "off and on" if meter else "HP-IB ADDR may be 31"
            assert helps in asked["reason"] and "type" not in asked["reason"]
            assert ("ask for support" in asked["reason"]) is meter
        elif change == "OEL8511":
            [unsupported] = asked["notes"]
            assert asked["add"] is None and "OEL8511 yet" in unsupported
        elif sim.serial == "0" and driver == "owon_oel":
            [already] = asked["notes"]
            assert asked["add"] is None and "It's `load`, which the" in already
        else:
            by = {"usb_serial": "A1B2C3D4"} if meter else {"usb_port": "1-3"}
            ids = FTDI if meter else CH340
            assert asked["add"] == {
                **{name: call[name] for name in ("driver", *LINE_FIELDS)},
                **by,
                "usb_vid": ids["vid"],
                "usb_pid": ids["pid"],
                "instrument_serial": sim.serial,
            }
            assert asked["add_also_needs"] == ["wiring", "wiring_date", *lacks.split()]
            filed = [note for note in asked["notes"] if "The bench file has" in note]
            assert filed == (FILED if driver == "hp34401a" else [])
            # Asked afresh each time, unlike a USB instrument.
            await ask(client, "1-3", driver, **line)
            assert cables.log == [opened, *sent, "close"] * 2
            if wires:  # a load's is saved in test_load_setup.py
                rest = {"wiring_date": "2026-12-20", lacks: "none" if meter else True}
                wired = dict.fromkeys(wires, "nothing")
                after = {**asked["add"], **rest, "wiring": wired}
                edited(await edit(client, "meter", after=after))
                assert (await table(client, "meter")).items() >= asked["add"].items()
        log = edited(await client.call_tool("bench_log", {"limit": 200}))["records"]
        audited = [record["command"] for record in log if record.get("unit") == "1-3"]
        assert len(audited) == cables.log.count("close") * len(sent)


SPEEDS = [9600, 19200, 4800, 2400, 1200, 600, 300]  # a DMM4020's, as they're tried


BANNER = b"Bootloader ready\r\n"


@pytest.mark.parametrize(
    ("speeds", "meter_at", "when", "what", "sent", "says"),
    [
        (SPEEDS, 9600, None, None, 1, "answered at 9600 baud"),
        (SPEEDS, 300, None, None, 7, "answered at 300 baud"),
        ([4800, 300, 9600], 300, None, None, 2, "answered at 300 baud"),
        (SPEEDS, None, None, None, 7, "1200, 600 and 300 baud"),
        # Another device that says so, and a few bytes that could be anything.
        (SPEEDS, None, "sent", b"KeyboardInterrupt\n>>> ", 1, "on this cable"),
        (SPEEDS, None, "opened", BANNER, 0, "what's on this cable"),
        (SPEEDS, 4800, "changed", BANNER, 1, "what's on this cable"),
        (SPEEDS, 4800, "sent", b"\xf8?>\r\nlogin: ", 3, "login: ' came back at 9600"),
        (SPEEDS, 19200, "changed", b"=>\r\n", 2, "=>\\\\r\\\\n' came before"),
        (SPEEDS, 4800, "changed", termios.error(5, "I/O error"), 1, "set 19200 baud"),
        (SPEEDS, 4800, "sent", "stop", 1, "Beamfind is restarting"),
        (SPEEDS, 4800, "sent", "cancel", 1, None),
    ],
)
async def test_each_speed_approved_is_tried_once_until_one_answers(
    speeds, meter_at, when, what, sent, says, tmp_path, cables, monkeypatch
):
    """On one opening of the port, and what's on record is the speed that answered."""
    monkeypatch.setattr(serial, "OPEN_CLEAR_S", 0.1)
    sim = cables.plug("ttyUSB0", "1-3", SimDMM4020(echo=True), **FTDI)
    lines = (8, "none") if speeds is SPEEDS else (7, "even")
    at = LineSettings(meter_at or 9600, *lines, 1, "none", LineFraming())
    sim.turn("line_settings", at)
    sim.mute(meter_at is None)

    def once():
        setattr(cables, f"as_its_{when}", lambda: None)
        if isinstance(what, Exception):
            raise what
        if what == "stop":
            app.draining = True
        elif what == "cancel":
            cancel_from_inside(scope)
        else:
            return what

    async with served(write_bench(tmp_path)) as (app, client):
        app.scan_root = cables.root
        line = {"baud": speeds[0], "other_speeds": speeds[1:]}
        line |= dict(zip(("data_bits", "parity"), lines, strict=True))
        assert (await approved(client, "1-3", "dmm4020", **line))["sends"] == AT_EACH
        if when is not None:
            setattr(cables, f"as_its_{when}", once)
        with anyio.CancelScope() as scope:
            asked = await ask(client, "1-3", "dmm4020", **line)
        await wait_for(lambda: not app.calls["bench_identify_port"])
        app.draining = False
        tries = [step for speed in speeds[:sent] for step in (speed, b"\x03")][1:]
        ended = [speeds[sent]] if when == "changed" and sent == 1 else []
        found = [b"*IDN?\r\n"] if says and meter_at == speeds[sent - 1] else []
        assert cables.log == ["open, raised", *tries, *ended, *found, "close"]
        log = edited(await client.call_tool("bench_log"))["records"]
        audited = [record["command"] for record in log if record.get("unit") == "1-3"]
        expected = [f"<clear byte 0x03> at {speed} baud" for speed in speeds[:sent]]
        assert audited == [*expected, *(["*IDN?"] if found else [])]
        if says is not None:
            assert says in f"{asked['reason']} {asked['notes']}"
            failed = "no_answer" if sent else "not_asked"
            assert asked["outcome"] == ("identified" if found else failed)
        if found:
            assert asked["add"]["baud"] == meter_at
            rest = {"wiring_date": "2026-12-20", "current_jack": "none"}
            wired = dict.fromkeys(("volts", "current", "connector"), "nothing")
            after = {**asked["add"], **rest, "wiring": wired}
            edited(await edit(client, "meter", after=after))


@pytest.mark.parametrize(
    ("when", "why"),
    [
        ("replugged", "no longer has device 5"),
        ("replugged before the open", "no longer has device 5"),
        ("another node", "is on "),
        ("added", "of `load`, which is in the bench file"),
        ("stopping", "Beamfind is restarting"),
        ("in use", "sent to it: the serial port is in use by another program."),
        ("no access", "run `~/.local/bin/beamfind doctor`"),
        ("cancelled", None),
        ("cancelled in the queue", None),
    ],
)
async def test_the_cable_is_looked_at_again_with_the_port_open(
    when, why, tmp_path, cables
):
    """Before the first byte, and whatever is wrong then drops the answer from before. A
    cable that changed while the record was written isn't opened at all. Nothing waits for a port meanwhile: not a stop."""
    meter = when == "replugged"  # what would get a Ctrl-C as it opens
    driver = "dmm4020" if meter else "owon_oel"
    sim, ids = (SimDMM4020(), FTDI) if meter else (SimOwonOEL(), CH340)
    cables.plug("ttyUSB0", "1-2", sim, **ids)
    stopped = []

    def meanwhile():
        stopped.append(anyio.from_thread.run(client.call_tool, "bench_safe"))
        if when.startswith("replugged"):
            cables.set_attribute("1-2", "devnum", "6")
        elif when == "another node":
            entry = cables.root / "class" / "tty" / "ttyUSB0"
            entry.rename(entry.with_name("ttyUSB1"))
        elif when == "added":
            entry = tomllib.loads(LOAD_TABLE)["units"]["load"]
            filed = UnitConfig(name="load", **entry)
            units = {**app.file_config.units, "load": filed}
            app.file_config = app.file_config.model_copy(update={"units": units})
        elif when == "stopping":
            app.draining = True
        elif when.startswith("cancelled"):
            cancel_from_inside(scope)
        elif when == "in use":
            raise OSError(errno.EAGAIN, "Could not exclusively lock port")
        else:
            raise PermissionError(errno.EACCES, "Permission denied")

    async with served(write_bench(tmp_path)) as (app, client):
        app.scan_root = cables.root
        assert (await ask(client, "1-2", driver))["outcome"] == "identified"
        assert "found" in app.setup_record.path.read_text()
        cables.log.clear()
        opened = ["open, raised" if meter else "open, low", "close"]
        if when == "replugged before the open":
            begin, opened = app.setup_record.begin, []

            def begin_then(*args, **more):
                begin(*args, **more)
                meanwhile()

            app.setup_record.begin = begin_then
        elif when == "cancelled in the queue":
            held, opened = app.device_locks.held, []

            @contextmanager
            def held_then(*args, **more):
                with held(*args, **more):
                    meanwhile()
                    yield

            app.device_locks.held = held_then
        else:
            cables.as_its_opened = meanwhile
        with anyio.CancelScope() as scope:
            asked = await ask(client, "1-2", driver)
        await wait_for(lambda: not app.calls["bench_identify_port"])
        app.draining = False
        if why is not None:
            assert asked["outcome"] == "not_asked" and why in asked["reason"]
        assert cables.log == opened
        kept = "found" in app.setup_record.path.read_text()
        assert kept is (when == "cancelled in the queue")
        assert not stopped.pop().is_error


UNO = {"vid": "2341", "pid": "0043", "serial": "A1B2C3D4"}
MANUAL = {"unconfirmed": True, "wiring": dict.fromkeys(HP_WIRES, "nothing")}
NINE, SEVEN = {"link": "gpib0,9"}, {"link": "gpib0,7"}


@pytest.mark.parametrize(
    ("driver", "make", "question", "rest", "ids", "at"),
    [
        ("hp3488a", Sim3488A, "ID?", {}, UNO, 9),
        ("hp34401a", Sim34401A, "*IDN?", MANUAL, CH340, 9),
        ("hp34401a", Sim34401A, "*IDN?", MANUAL, CH340, 8),
    ],
)
async def test_behind_an_ar488_one_question_goes_out_and_the_entry_is_taken(
    driver, make, question, rest, ids, at, tmp_path, cables, monkeypatch
):
    """``at`` is where the instrument is. The call says 9."""
    monkeypatch.setattr(ar488, "START_S", 0)
    monkeypatch.setattr(ar488, "SEND_S", 0.4)
    alone = []
    monkeypatch.setattr(fcntl, "ioctl", lambda fd, what: alone.append(what))
    board = cables.plug("ttyACM0", "1-3", SimAr488({at: make(time.monotonic)}), **ids)
    board.boot_s = 0
    async with served(write_bench(tmp_path)) as (app, client):
        app.scan_root = cables.root
        scan = edited(await client.call_tool("bench_scan"))
        ways = {(r["driver"], r["connects_by"]): r for r in scan["supported"]}
        row, [port] = ways[driver, "AR488"], scan["serial_ports"]
        call = {name: row[name] for name in ("driver", "sends", "note")}
        call |= {**LINE, "baud": 115200, "cable": port["cable"], "port": port["node"]}

        async def asked(**changes):
            result = await client.call_tool("bench_identify_port", call | changes)
            return edited(result)["asked"]

        wrong = {"baud": 9600}, {"link": "gpib0,0"}, {"sends": "*IDN?"}, {"link": None}
        for change in (*wrong, {"driver": "keithley2000"}, {"other_speeds": [9600]}):
            assert (await asked(**NINE | change))["outcome"] == "not_asked", change
        assert cables.log == []
        said = await asked(**NINE)
        assert board.heard == [(9, question.encode())]  # once, also if nothing comes
        assert cables.log[-1] == "close"
        assert alone == [termios.TIOCEXCL, termios.TIOCNXCL]
        log = edited(await client.call_tool("bench_log", {"limit": 20}))["records"]
        sent = [record["command"] for record in log if record.get("unit") == "1-3"]
        assert sent == [ar488.OPENING, question]
        if at != 9:
            assert said["outcome"] == "no_answer" and "GPIB address" in said["reason"]
            board.devices[9] = board.devices.pop(at)
            said = await asked(**NINE)
        by = {"usb_serial": "A1B2C3D4"} if ids is UNO else {"usb_port": "1-3"}
        cable = {"usb_vid": ids["vid"], "usb_pid": ids["pid"], **by}
        assert said["add"] == {"driver": driver, **cable, **NINE}
        assert said["serial"] is None  # also where the instrument gives 0 for it
        after = {**said["add"], "wiring_date": "2026-12-30", **rest}
        refused = await edit(client, "gpib", after=after | SEVEN)
        assert "only once it has said" in text(refused)
        edited(await edit(client, "gpib", after=after))
        twin = {**after, "usb_port": "1-3"}  # the same board, by its other name
        twin.pop("usb_serial", None)
        assert "one AR488" in text(await edit(client, "other", after=twin))
        refused = await edit(client, "gpib", before=NINE, after=SEVEN)
        assert "behind an AR488, remove it" in text(refused)
