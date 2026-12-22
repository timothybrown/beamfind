"""A load found by USB port, from the scan to the running tools."""

import pytest

from beamfind import setup_tools
from tests.test_app_swap import write_bench
from tests.test_server import settle, text
from tests.test_setup_tools import REASON, edit, edited, served, table
from tests.transports.test_discovery import FakeTtys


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
        load = {
            "driver": "owon_oel",
            "usb_port": port["usb_path"],
            "usb_vid": port["vid"],
            "usb_pid": port["pid"],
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
