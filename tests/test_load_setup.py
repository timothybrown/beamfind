"""A load found by USB port, from the scan to the running tools."""

import pytest

from beamfind import setup_record, setup_tools
from beamfind.config import LINE_FIELDS
from beamfind.transports import serial as serial_transport
from beamfind.transports.discovery import UsbDevice
from tests.test_app_swap import write_bench
from tests.test_server import settle, text
from tests.test_setup_tools import REASON, edit, edited, served, table
from tests.transports.test_discovery import FakeTtys

LOAD = {  # but for its cable
    "driver": "owon_oel",
    "instrument_serial": "1234567",
    "baud": 115200,
    "data_bits": 8,
    "parity": "none",
    "stop_bits": 1,
    "flow_control": "none",
    "wiring_date": "2026-12-21",
    "limits": {"INPUT": {"volts": 30, "amps": 2, "watts": "none"}},
    "wiring": {"INPUT": "supply CH1"},
}


@pytest.mark.anyio
async def test_scan_edit_and_reload_add_a_load_found_by_port(tmp_path, monkeypatch):
    cables = FakeTtys(tmp_path / "sys")
    cables.add_cable("ttyUSB0", "1-2", "1a86", "7523", serial=None)
    monkeypatch.setattr(setup_tools, "DEV_ROOT", cables.dev)
    path = write_bench(tmp_path)
    async with served(path) as (app, client):
        app.scan_root = cables.root
        [port] = edited(await client.call_tool("bench_scan"))["serial_ports"]
        assert port["usb_serial"] is None and port["usb_path"] == "1-2"
        assert "owon_oel" in " ".join(port["notes"])
        assert "OWON OEL loads usually have these USB IDs" in port["notes"][-1]
        cable = {"usb_port": "usb_path", "usb_vid": "vid", "usb_pid": "pid"}
        load = LOAD | {field: port[name] for field, name in cable.items()}
        proposed = {k: load[k] for k in ("driver", "limits")}
        preview = edited(
            await client.call_tool("bench_file_read", {"proposed": proposed})
        )
        assert preview["shown"] == [
            "INPUT up to 30 V, 2 A and the model's rating in watts"
        ]
        edited(
            await client.call_tool(
                "bench_file_edit",
                {
                    "instrument": "load",
                    "after": load,
                    "shown": preview["shown"],
                    "reason": REASON,
                },
            )
        )
        cables.set_attribute("1-2", "serial", "7654321")  # its port still names it
        cables.add_cable("ttyUSB1", "1-3", "1a86", "7523", serial=None)
        ports = edited(await client.call_tool("bench_scan"))["serial_ports"]
        assert [port["unit"] for port in ports] == ["load", None]
    async with served(path) as (app, client):
        await settle(app)
        assert app.drivers["load"].unit.usb_port == "1-2"
        assert app.workers["load"].state.identity.row.idn_model == "OEL1520"
        whole = await table(client, "load")
        assert whole["limits"] == load["limits"]
        app.sims["load"].panel_on_off()
        refused = await edit(client, "load", before=whole)
        assert refused.is_error and "INPUT reads on" in text(refused)
        assert "load_input_off" in text(refused) and "load_output_off" not in text(
            refused
        )
        edited(await client.call_tool("load_input_off"))
        edited(await edit(client, "load", before=whole))


@pytest.mark.anyio
async def test_a_port_add_needs_what_its_port_said(tmp_path, monkeypatch):
    """And so does a move to another port, once setup can ask a port: through this driver
    and these line settings, since the cable was plugged in. Neither opens the port."""
    monkeypatch.setattr(setup_tools, "PORT_RECORDS", True)
    boot = tmp_path / "boot"
    boot.write_text("this start of the computer")
    monkeypatch.setattr(setup_record, "BOOT_ID", boot)

    def refused(*args, **kwargs):
        raise AssertionError("an edit opened a serial port")

    monkeypatch.setattr(serial_transport, "open_serial_port", refused)
    cables = FakeTtys(tmp_path / "sys")
    for name, port in (("ttyUSB0", "1-2"), ("ttyUSB1", "1-3")):
        cables.add_cable(name, port, "1a86", "7523", serial=None)
        cables.set_attribute(port, "devnum", "5")
        (cables.bus_devices / port).symlink_to(cables._usb_dir(port))
    path = write_bench(tmp_path)
    original = path.read_bytes()
    line = {name: LOAD[name] for name in LINE_FIELDS}
    usb = {"usb_port": "1-2", "usb_vid": "1a86", "usb_pid": "7523"}
    add = {
        "instrument": "load",
        "after": LOAD | usb,
        "shown": ["INPUT up to 30 V, 2 A and the model's rating in watts"],
        "reason": REASON,
    }
    async with served(path) as (app, client):
        app.scan_root = cables.root
        record = app.setup_record

        def said(port="1-2", devnum=5, serial="1234567", driver="owon_oel", line=line):
            cable = UsbDevice(port, "1a86", "7523", "", devnum)
            reply = f"OWON,OEL1520,{serial},FV:V1.5.0"
            found = {"driver": driver, "reply": reply, "at": 0.0, "line": line}
            record.begin(cable, lambda: None)
            record.settle(cable, record.entry(cable, "found", **found))

        for other, why in (
            ({"port": "1-3"}, "bench_identify_port"),
            ({"devnum": 4}, "bench_identify_port"),
            ({"driver": "fluke45"}, "bench_identify_port"),
            ({"line": line | {"baud": 9600}}, "bench_identify_port"),
            ({"serial": "7654321"}, "expected '1234567', found '7654321'"),
        ):
            said(**other)
            result = await client.call_tool("bench_file_edit", add)
            assert result.is_error and why in text(result), other
        assert path.read_bytes() == original
        said()
        edited(await client.call_tool("bench_file_edit", add))
        said(port="1-3", devnum=4)
        move = {"before": {"usb_port": "1-2"}, "after": {"usb_port": "1-3"}}
        result = await edit(client, "load", **move)
        assert result.is_error and "bench_identify_port" in text(result)
        said(port="1-3")
        edited(await edit(client, "load", **move))


@pytest.mark.anyio
async def test_command_query_in_local_is_refused_naming_load_status(tmp_path):
    from tests.instruments.test_owon_oel import ADAPTER
    from tests.load.conformance import load_rig

    async with load_rig(ADAPTER, tmp_path) as r:

        async def query(command):
            return await r.tool("command_query", instrument="load", command=command)

        for command in ("FUNC?", "INP?"):
            r.mark()
            refused = await query(command)
            assert refused.is_error and "load_status" in text(refused)
            assert r.sent == [command] and r.worker.takeovers() == 0
        r.sim.gone = True
        assert (await query("FUNC?")).is_error
        r.sim.gone = False
        r.mark()
        assert (await query("FUNC?")).is_error
        assert r.sent == ["*IDN?", "FUNC?"]
        identity = await query("*IDN?")
        assert not identity.is_error and "OEL1520" in text(identity)
        await r.hold()
        r.mark()
        # A verified query can answer with no data even in remote.
        r.tap.answers["FUNC?"] = [b"\n"]
        result = await query("FUNC?")
        assert not result.is_error and result.structured_content["reply"] == ""
        assert r.sent == ["INP?", "FUNC?"] and r.worker.takeovers() == 0
        assert r.sim.remote and r.live == "off"
        r.tap.answers.clear()
        r.tap.answers["INP?"] = [b"OFF\nON\n"]
        uncertain = await query("FUNC?")
        assert uncertain.is_error and "load_status" in text(uncertain)
        assert r.live == "unknown" and r.worker.takeovers() == 0
        r.tap.answers.clear()
        r.sim.panel_shift_on_off()
        r.mark()
        refused = await query("FUNC?")
        assert (
            refused.is_error
            and "use bench_reclaim, which the user approves" in text(refused)
        )
        assert r.sent == ["INP?"] and r.worker.takeovers() == 1
        assert any("bench_safe and load_input_off" in n for n in r.state.notices)
