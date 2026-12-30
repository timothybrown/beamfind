"""Configure a serial instrument whose cable has no USB serial number."""

from typing import ClassVar

import pytest

from beamfind import daemon, setup_tools
from beamfind.config import ChannelLimit, ConfigError
from beamfind.transports.serial import LineFraming
from beamfind.workers import Health
from tests.instruments.test_base import (
    LIMITS_MODEL,
    SERIAL_UNIT,
    SERIAL_UNIT_TABLE,
    SerialMeter,
)
from tests.test_app_swap import from_file, write_bench
from tests.test_identify_port import HP_TABLE
from tests.test_server import running, settle, text
from tests.test_setup_tools import (
    REASON,
    bench_edits,
    edit,
    edited,
    served,
    table,
)
from tests.transports.test_discovery import FakeTtys

PORT = "1-6.6"


class PortMeter(SerialMeter):
    """A serial driver that can use a port and has limits to preview."""

    allow_usb_port = True
    line_framing = LineFraming(
        clear_byte=None, flow_controls=frozenset({"none", "xonxoff"})
    )
    serial_preview_settings: ClassVar = {
        "usb_vid": "0403",
        "usb_pid": "6001",
        "baud": 9600,
        "data_bits": 7,
        "parity": "even",
        "stop_bits": 2,
        "flow_control": "xonxoff",
    }
    limits_model = LIMITS_MODEL

    def resolve(self, channel, policy):
        return ChannelLimit(**policy)

    def check_policy(self, channel, policy):
        return None

    def limit_lines(self, *, policies=None, ranges=None):
        # The preview needs the same kind of connection as the addition.
        assert self.unit.usb_port and not self.unit.usb_serial
        for field, value in self.serial_preview_settings.items():
            assert getattr(self.unit, field) == value
        return [
            f"{name} {row['volts']:g} V, {row['amps']:g} A"
            for name, row in policies.items()
        ]


def install_port_driver(path):
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir()
    (folder / "serialmeter.py").write_text(
        "from tests.test_setup_by_port import PortMeter\n\n"
        "class DropIn(PortMeter):\n"
        '    model = "serialmeter"\n'
    )
    return folder


def with_cable(*lines: str) -> str:
    """The serial meter's table, with ``lines`` in place of its usb_serial."""
    serial = f'usb_serial = "{SERIAL_UNIT["usb_serial"]}"\n'
    return SERIAL_UNIT_TABLE.replace(serial, "".join(f"{line}\n" for line in lines))


BY_PORT = f'usb_port = "{PORT}"'


def twice(table: str, name: str, old: str, new: str) -> str:
    """``table`` with 0 for its serial number, and again on another cable."""
    table = table.replace("1234567", "0")
    return table + table.replace(f"units.{name}", "units.spare").replace(old, new)


BOARD = """
[units.meter]
driver = "hp3488a"
usb_vid = "2341"
usb_pid = "0043"
usb_serial = "A1"
link = "gpib0,9"
wiring_date = 2026-12-30
"""
ON_BOARD = BOARD.replace("units.meter", "units.spare")
USBGPIB = """
[units.meter]
driver = "hp3488a"
usb_serial = "GPIB_09_0123456789ABCDEF0123"
link = "gpib0,9"
wiring_date = 2026-12-30
"""
HP_BY_SERIAL = HP_TABLE.replace('usb_port = "1-2"', 'usb_serial = "A1"')


@pytest.mark.parametrize(
    ("lines", "says"),
    [
        # What has limits goes by its serial number. A meter's cable is the same one,
        # whatever spaces stand around its number.
        (twice(with_cable(BY_PORT), "meter", PORT, "1-7"), "the same instrument"),
        (twice(HP_BY_SERIAL, "dmm", '"A1"', '"A1 "'), "the same instrument"),
        ([], "give usb_serial or usb_port"),
        (['usb_serial = " "'], "give a non-blank usb_serial or usb_port"),
        (['usb_serial = "1234567"', BY_PORT], "never both"),
        (['usb_serial = ""', BY_PORT], "never both"),
        # An AR488's board, which any driver behind it can find by its port.
        (BOARD.replace('usb_serial = "A1"\n', ""), "either a non-blank usb_serial or"),
        (
            BOARD.replace('"A1"\n', '"A1"\nusb_port = "1-2"\n'),
            "give either a non-blank",
        ),
        (BOARD.replace("gpib0,9", "gpib0,0"), "an address from 1 to 30, not 'gpib0,0'"),
        (BOARD + ON_BOARD.replace("0,9", "0,8"), "are on one AR488"),
        (BOARD.replace('link = "gpib0,9"\n', ""), "link, such as gpib0,9"),
        # A UsbGpib's own number has the address, and is the chip's only with AutoID off.
        (USBGPIB.replace("gpib0,9", "gpib0,8"), "is at gpib0,9, and link says gpib0,8"),
        (USBGPIB.replace("GPIB_09_0123456789ABCDEF0123", "HP3488A"), "its AutoID off"),
        (USBGPIB.replace("CDEF0123", ""), "its AutoID off"),  # shortened
        (USBGPIB + USBGPIB.replace("units.meter", "units.spare"), "are on one UsbGpib"),
    ],
)
def test_a_driver_that_takes_a_port_needs_one_identifier(tmp_path, lines, says):
    table = lines if isinstance(lines, str) else with_cable(*lines)
    path = write_bench(tmp_path, table)
    folder = install_port_driver(path)
    with pytest.raises(ConfigError, match=rf"(meter|spare).*{says}"):
        daemon.check_bench(path, drivers_dir=folder)


@pytest.mark.parametrize("driver", ["fluke45", "keithley2230"])
def test_any_other_driver_needs_the_serial_number(tmp_path, driver):
    entry = (
        f'[units.device]\ndriver = "{driver}"\n'
        'instrument_serial = "1234567"\nwiring_date = 2026-12-21\n'
    )
    with pytest.raises(ConfigError, match=r"units\.device\.usb_serial: Field required"):
        daemon.check_bench(write_bench(tmp_path, entry), drivers_dir=None)
    both = f'{entry}usb_serial = "1234567"\n{BY_PORT}\n'
    with pytest.raises(ConfigError, match=rf"{driver}.*usb_serial.*usb_port"):
        daemon.check_bench(write_bench(tmp_path, both), drivers_dir=None)
    blank = f'{entry}usb_serial = " "\n'
    with pytest.raises(ConfigError, match=r"usb_serial.*can't be blank"):
        daemon.check_bench(write_bench(tmp_path, blank), drivers_dir=None)


def test_a_driver_that_clears_on_open_cannot_opt_in_to_a_port(tmp_path):
    entry = SERIAL_UNIT_TABLE.replace(
        f'usb_serial = "{SERIAL_UNIT["usb_serial"]}"', f'usb_port = "{PORT}"'
    )
    path = write_bench(tmp_path, entry)
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir()
    # SerialMeter keeps the default Ctrl-C and fails if anything tries to open it.
    (folder / "serialmeter.py").write_text(
        "from tests.instruments.test_base import SerialMeter\n\n"
        "class ClearingMeter(SerialMeter):\n"
        '    model = "serialmeter"\n'
        "    allow_usb_port = True\n"
    )
    with pytest.raises(ConfigError, match=r"ClearingMeter.*clear_byte=None.*\*IDN\?"):
        daemon.check_bench(path, drivers_dir=folder)


@pytest.mark.anyio
async def test_an_edit_moves_an_instrument_to_another_port(tmp_path):
    """The port is written, unless another instrument has it. After a restart the
    service sends the port *IDN? and nothing else, and refuses another model there,
    even one with the same serial number."""
    path = write_bench(tmp_path)
    install_port_driver(path)
    meter = with_cable('usb_port = "1-6.5"')
    spare = with_cable('usb_port = "1-6.4"').replace("units.meter", "units.spare")
    spare = spare.replace("1234567", "7654321")
    path.write_text(path.read_text() + meter + spare)
    async with served(path) as (app, client):
        after = {"usb_port": PORT}
        changed = edited(
            await edit(client, "meter", before={"usb_port": "1-6.5"}, after=after)
        )
        assert changed["changes"] == ['usb_port: "1-6.5" → "1-6.6"']
        taken = await edit(client, "spare", before={"usb_port": "1-6.4"}, after=after)
        assert taken.is_error
        assert "meter already uses USB port 1-6.6" in text(taken)
        [op] = bench_edits(app)
        assert (op["route"], op["status"]) == ("prompt", "done")
        assert app.drivers["meter"].unit.usb_port == "1-6.5"  # until the restart

    right, wrong = from_file(path), from_file(path)
    wrong.sims["meter"].emulation_switch()
    for name, app, expected in (
        ("right", right, Health.OK),
        ("wrong", wrong, Health.ABSENT),
    ):
        assert app.drivers["meter"].unit.usb_port == PORT
        async with running(app):
            await settle(app)
            assert app.workers["meter"].state.health is expected, name
            assert [
                event.detail.get("text", event.kind)
                for event in app.sims["meter"].log
                if event.kind in ("line", "clear")
            ] == ["*IDN?"], name


@pytest.fixture
def cable(tmp_path, monkeypatch):
    ttys = FakeTtys(tmp_path / "sys")
    ttys.add_cable("ttyUSB0", PORT, "0403", "6001", serial=None)
    monkeypatch.setattr(setup_tools, "DEV_ROOT", ttys.dev)
    return ttys


@pytest.mark.anyio
async def test_add_unit_writes_usb_port_and_the_file_reloads(tmp_path, cable):
    path = write_bench(tmp_path)
    install_port_driver(path)
    async with served(path) as (app, client):
        app.scan_root = cable.root
        [port] = edited(await client.call_tool("bench_scan"))["serial_ports"]
        proposed = {"driver": "serialmeter", "limits": {"IN": {"volts": 5, "amps": 1}}}
        preview = edited(
            await client.call_tool("bench_file_read", {"proposed": proposed})
        )
        assert preview["shown"] == ["IN 5 V, 1 A"]
        after = {
            **proposed,
            "usb_port": port["usb_path"],
            "usb_vid": port["vid"],
            "usb_pid": port["pid"],
            "instrument_serial": "1234567",
            "baud": 9600,
            "data_bits": 7,
            "parity": "even",
            "stop_bits": 2,
            "flow_control": "xonxoff",
            "wiring_date": "2026-12-21",
            "wiring": SERIAL_UNIT["wiring"],
        }
        args = {
            "instrument": "meter",
            "after": after,
            "shown": preview["shown"],
            "reason": REASON,
        }
        for bad in (
            after | {"usb_serial": "1234567"},
            {k: v for k, v in after.items() if k != "usb_port"},
        ):
            refused = await client.call_tool("bench_file_edit", {**args, "after": bad})
            assert (
                refused.is_error
                and "usb_serial" in text(refused)
                and "usb_port" in text(refused)
            )
        added = edited(await client.call_tool("bench_file_edit", args))
        assert 'usb_port: (absent) → "1-6.6"' in added["changes"]
        assert "didn't check this entry" in added["notes"][0]  # it declares no sequence
        shown = await table(client, "meter")
        assert shown["usb_port"] == PORT and "usb_serial" not in shown
        cable.add_cable("ttyUSB1", "1-6.5", "0403", "6001", serial=None)
        port, other = edited(await client.call_tool("bench_scan"))["serial_ports"]
        assert port["unit"] == "meter" and other["unit"] is None
        notes = " ".join(port["notes"])
        assert "no USB serial number" in notes and "for meter" in notes
        assert "ask" not in notes.lower()
        assert "ask" in " ".join(other["notes"]).lower()
        cable.set_attribute(PORT, "serial", "1234567")
        port, other = edited(await client.call_tool("bench_scan"))["serial_ports"]
        assert port["unit"] == "meter" and port["usb_serial"] == "1234567"
        notes = " ".join(port["notes"])
        assert "for meter" in notes and "ask" not in notes.lower()

        duplicate = await client.call_tool(
            "bench_file_edit",
            {
                **args,
                "instrument": "spare",
                "after": after | {"instrument_serial": "7654321"},
            },
        )
        assert duplicate.is_error and "meter already uses USB port 1-6.6" in text(
            duplicate
        )
        replaced = await edit(
            client, "meter", before={"usb_pid": "6001"}, after={"usb_pid": "6002"}
        )
        assert replaced.is_error and "remove it and add it again" in text(replaced)
        incomplete = await edit(
            client, "meter", before={k: v for k, v in shown.items() if k != "usb_port"}
        )
        assert incomplete.is_error and "usb_port is missing" in text(incomplete)
        [op] = bench_edits(app)
        assert (op["route"], op["status"]) == ("prompt", "done")

    restarted = from_file(path)
    meter = restarted.drivers["meter"]
    assert meter.unit.usb_port == PORT
    with pytest.raises(ConfigError, match="can't change usb_port"):
        meter.replace_unit(meter.unit.model_copy(update={"usb_port": "1-6.5"}))
    # A different maker and model on the same port must fail identification.
    wrong = from_file(path)
    wrong.sims["meter"].emulation_switch()
    for app, expected in ((restarted, Health.OK), (wrong, Health.ABSENT)):
        async with running(app):
            await settle(app)
            assert app.workers["meter"].state.health is expected
            assert [
                event.detail.get("text", event.kind)
                for event in app.sims["meter"].log
                if event.kind in ("line", "clear")
            ] == ["*IDN?"]
