"""Configure a serial instrument whose cable has no USB serial number."""

import pytest

from beamfind import daemon
from beamfind.config import ConfigError
from beamfind.transports.serial import LineFraming
from beamfind.workers import Health
from tests.instruments.test_base import (
    SERIAL_UNIT,
    SERIAL_UNIT_TABLE,
    SerialMeter,
)
from tests.test_app_swap import from_file, write_bench
from tests.test_server import running, settle, text
from tests.test_setup_tools import (
    METER,
    bench_edits,
    edit,
    edited,
    served,
)

PORT = "1-6.6"


class PortMeter(SerialMeter):
    """A serial driver that can use a port."""

    allow_usb_port = True
    line_framing = LineFraming(clear_byte=None)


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


@pytest.mark.parametrize(
    ("lines", "says"),
    [
        ([], "give usb_serial or usb_port"),
        (['usb_serial = " "'], "give a non-blank usb_serial or usb_port"),
        (['usb_serial = "1234567"', BY_PORT], "never both"),
        (['usb_serial = ""', BY_PORT], "never both"),
    ],
)
def test_a_driver_that_takes_a_port_needs_one_identifier(tmp_path, lines, says):
    path = write_bench(tmp_path, with_cable(*lines))
    folder = install_port_driver(path)
    with pytest.raises(ConfigError, match=rf"meter.*{says}"):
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
    path.write_text(path.read_text() + meter + spare)
    async with served(path) as (app, client):
        after = {"usb_port": PORT}
        changed = edited(
            await edit(client, "meter", before={"usb_port": "1-6.5"}, after=after)
        )
        assert changed["changes"] == ['usb_port: "1-6.5" → "1-6.6"']
        new = {k: v for k, v in METER.items() if k != "usb_serial"} | after
        for name, before, entry in (
            ("spare", {"usb_port": "1-6.4"}, after),
            ("added", None, new),
        ):
            taken = await edit(client, name, before=before, after=entry)
            assert taken.is_error, name
            assert "meter already uses USB port 1-6.6" in text(taken), name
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
