"""Configure a serial instrument whose cable has no USB serial number."""

from typing import ClassVar

import pytest

from beamfind import app as app_module
from beamfind import daemon, setup_tools
from beamfind.config import ChannelLimit, ConfigError, load_bench
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.transports.discovery import find_serial
from beamfind.transports.serial import LineFraming
from beamfind.workers import Health
from tests.instruments.test_base import (
    LIMITS_MODEL,
    SERIAL_UNIT,
    SERIAL_UNIT_TABLE,
    SerialMeter,
)
from tests.test_app_swap import from_file, write_bench
from tests.test_server import running, settle, text
from tests.test_setup_tools import (
    REASON,
    bench_edits,
    drop_in_meter,
    edit,
    edited,
    scan,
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


def test_a_blank_usb_serial_is_still_refused_without_usb_port(unit_config):
    for blank in ("", " "):
        with pytest.raises(ConfigError, match="usb_serial.*usb_port") as blank_serial:
            PortMeter(unit_config(**{**SERIAL_UNIT, "usb_serial": blank}))
        assert "never both" not in str(blank_serial.value)
        with pytest.raises(ConfigError, match="usb_serial"):
            Keithley2230(unit_config(usb_serial=blank))
    meter = PortMeter(unit_config(**{**SERIAL_UNIT, "usb_serial": "1234567"}))
    assert meter.unit.usb_serial == "1234567" and meter.unit.usb_port is None


def test_usb_port_is_refused_for_a_driver_that_did_not_opt_in(tmp_path):
    for driver in (
        "fluke45",
        "dmm4020",
        "fluke8808a",
        "keithley2230",
        "tek_mso2000",
        "tek_afg",
    ):
        entry = (
            f'[units.device]\ndriver = "{driver}"\n'
            'instrument_serial = "1234567"\nwiring_date = 2026-12-21\n'
        )
        path = write_bench(tmp_path, entry)
        with pytest.raises(
            ConfigError, match=r"units\.device\.usb_serial: Field required"
        ):
            load_bench(path)
        with pytest.raises(ConfigError) as missing:
            daemon.check_bench(path, drivers_dir=None)
        assert str(missing.value) == f"{path}: units.device.usb_serial: Field required"
        for serial in ("", 'usb_serial = "1234567"\n'):
            path = write_bench(tmp_path, entry + serial + f'usb_port = "{PORT}"\n')
            with pytest.raises(
                ConfigError, match=rf"{driver}.*usb_serial.*usb_port"
            ) as refused:
                daemon.check_bench(path, drivers_dir=None)
            if not serial:
                assert "units.device.usb_serial: Field required" in str(refused.value)
    with pytest.raises(ConfigError) as missing:
        load_bench(write_bench(tmp_path, '[units.device]\ndriver = "fluke45"\n'))
    for field in ("usb_serial", "instrument_serial", "wiring_date"):
        assert f"units.device.{field}: Field required" in str(missing.value)
    for invalid in ("", "../1-6.6", "1-6.6:1.0", "ttyUSB0", "1-6..6"):
        path = write_bench(
            tmp_path,
            f'[units.device]\ndriver = "serialmeter"\nusb_port = "{invalid}"\n',
        )
        with pytest.raises(ConfigError, match=r"units\.device\.usb_port: .*pattern"):
            load_bench(path)


def test_both_keys_together_are_refused(unit_config):
    for serial in ("1234567", "", " "):
        config = unit_config(**{**SERIAL_UNIT, "usb_serial": serial, "usb_port": PORT})
        with pytest.raises(ConfigError, match="usb_serial.*usb_port, never both"):
            PortMeter(config)


def install_port_driver(path):
    folder = path.parent / daemon.DRIVERS_FOLDER
    folder.mkdir()
    (folder / "serialmeter.py").write_text(
        "from tests.test_setup_by_port import PortMeter\n\n"
        "class DropIn(PortMeter):\n"
        '    model = "serialmeter"\n'
    )
    return folder


def test_a_missing_cable_identifier_names_the_drivers_options(tmp_path):
    entry = SERIAL_UNIT_TABLE.replace(
        f'usb_serial = "{SERIAL_UNIT["usb_serial"]}"\n', ""
    )
    path = write_bench(tmp_path, entry)
    folder = install_port_driver(path)
    with pytest.raises(ConfigError, match="meter.*usb_serial or usb_port") as missing:
        daemon.check_bench(path, drivers_dir=folder)
    assert str(missing.value).endswith("give usb_serial or usb_port")
    drop_in_meter(path)
    with pytest.raises(ConfigError) as refused:
        daemon.check_bench(path, drivers_dir=folder)
    assert str(refused.value) == f"{path}: units.meter.usb_serial: Field required"


def test_missing_usb_serial_keeps_its_place_among_other_errors(tmp_path):
    path = write_bench(
        tmp_path,
        '[units.first]\ndriver = "fluke45"\nusb_serial = "1234567"\n'
        '[units.second]\ndriver = "tek_afg"\n'
        '[units.third]\ndriver = "keithley2230"\n',
    )
    expected = (
        f"{path}: units.first.instrument_serial: Field required; "
        "units.first.wiring_date: Field required; "
        "units.second.usb_serial: Field required; "
        "units.second.instrument_serial: Field required; "
        "units.second.wiring_date: Field required; "
        "units.third.usb_serial: Field required; "
        "units.third.instrument_serial: Field required; "
        "units.third.wiring_date: Field required"
    )
    with pytest.raises(ConfigError) as refused:
        load_bench(path)
    assert str(refused.value) == expected
    with pytest.raises(ConfigError) as refused:
        daemon.check_bench(path, drivers_dir=None)
    assert str(refused.value) == expected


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


@pytest.fixture
def cable(tmp_path, monkeypatch):
    ttys = FakeTtys(tmp_path / "sys")
    ttys.add_cable("ttyUSB0", PORT, "0403", "6001", serial=None)
    monkeypatch.setattr(setup_tools, "DEV_ROOT", ttys.dev)
    return ttys


@pytest.mark.anyio
async def test_bench_scan_marks_a_port_without_a_serial_and_names_usb_port(
    tmp_path, cable
):
    result = await scan(write_bench(tmp_path), cable)
    [port] = result["serial_ports"]
    assert port["usb_path"] == PORT and port["usb_serial"] is None
    notes = " ".join(port["notes"])
    assert "no USB serial number" in notes
    assert "usb_port" in notes and "usb_path" in notes


@pytest.mark.anyio
async def test_scan_lists_only_loaded_drivers_that_accept_a_port(tmp_path, cable):
    path = write_bench(tmp_path)
    folder = install_port_driver(path)
    (folder / "another.py").write_text(
        "from tests.test_setup_by_port import PortMeter\n\n"
        "class Another(PortMeter):\n"
        '    model = "another"\n'
    )
    async with served(path) as (app, client):
        app.scan_root = cable.root
        [port] = edited(await client.call_tool("bench_scan"))["serial_ports"]
        notes = " ".join(port["notes"])
        assert "`another`" in notes and "`serialmeter`" in notes
        assert "fluke" not in notes.lower()
        assert "`usb_path`" in notes and "`usb_port`" in notes

        app.driver_classes = {
            name: cls
            for name, cls in app.driver_classes.items()
            if not cls.allow_usb_port
        }
        [port] = edited(await client.call_tool("bench_scan"))["serial_ports"]
        assert "No loaded driver accepts `usb_port`" in " ".join(port["notes"])


@pytest.mark.anyio
async def test_the_meter_still_takes_no_proposed_limits(tmp_path):
    async with served(write_bench(tmp_path)) as (_, client):
        result = await client.call_tool(
            "bench_file_read", {"proposed": {"driver": "fluke45", "limits": {}}}
        )
        assert result.is_error and text(result) == "The fluke45 driver takes no limits."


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
            "bench_file_edit", {**args, "instrument": "spare"}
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


@pytest.mark.anyio
async def test_a_moved_cable_is_found_and_identified_after_restart(
    tmp_path, cable, monkeypatch
):
    path = write_bench(tmp_path)
    install_port_driver(path)
    entry = SERIAL_UNIT_TABLE.replace(
        f'usb_serial = "{SERIAL_UNIT["usb_serial"]}"', 'usb_port = "1-6.5"'
    )
    spare = entry.replace("units.meter", "units.spare").replace("1-6.5", "1-6.4")
    path.write_text(path.read_text() + entry + spare)

    # Only connect the simulator if discovery finds the cable at the configured port.
    sim_opener = app_module._sim_opener

    def with_discovery(sim, cls, unit, *args, **kwargs):
        opener = sim_opener(sim, cls, unit, *args, **kwargs)
        if unit.usb_port is None:
            return opener

        def open_at_port():
            node = find_serial(
                unit.usb_vid,
                unit.usb_pid,
                usb_port=unit.usb_port,
                sysfs_root=cable.root,
                dev_root=cable.dev,
            )
            assert node.path == cable.dev / "ttyUSB0"
            return opener()

        return open_at_port

    monkeypatch.setattr(app_module, "_sim_opener", with_discovery)
    async with served(path) as (app, client):
        await settle(app)
        assert app.workers["meter"].state.health is Health.ABSENT
        app.scan_root = cable.root
        [port] = edited(await client.call_tool("bench_scan"))["serial_ports"]
        assert port["usb_path"] == PORT and port["unit"] is None
        after = {"usb_port": port["usb_path"]}
        changed = edited(
            await edit(client, "meter", before={"usb_port": "1-6.5"}, after=after)
        )
        assert changed["changes"] == ['usb_port: "1-6.5" → "1-6.6"']
        assert changed["waiting_for_restart"] == [
            f"meter changed (op {changed['op_id']})"
        ]
        duplicate = await edit(
            client, "spare", before={"usb_port": "1-6.4"}, after=after
        )
        assert duplicate.is_error and "meter already uses USB port 1-6.6" in text(
            duplicate
        )
        [op] = bench_edits(app)
        assert (op["route"], op["status"]) == ("prompt", "done")
        assert app.drivers["meter"].unit.usb_port == "1-6.5"
        assert app.workers["meter"].state.health is Health.ABSENT

    restarted = from_file(path)
    assert restarted.drivers["meter"].unit.usb_port == PORT
    async with running(restarted):
        await settle(restarted)
        state = restarted.workers["meter"].state
        assert state.health is Health.OK
        assert state.identity.serial == "1234567"
        assert [
            event.detail.get("text", event.kind)
            for event in restarted.sims["meter"].log
            if event.kind in ("line", "clear")
        ] == ["*IDN?"]
