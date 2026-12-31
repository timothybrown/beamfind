"""A load found by USB port, from the scan to the running tools."""

from functools import partial

import pytest

from beamfind.config import LINE_FIELDS
from beamfind.daemon import idle_answer
from beamfind.sim.owon_oel import SimOwonOEL
from beamfind.transports.discovery import UsbDevice, find_serial
from tests.test_app_swap import write_bench
from tests.test_first_contact import lose_reply
from tests.test_identify_port import CH340, FTDI, LOAD_TABLE, Cables, ask, bench
from tests.test_server import settle, text
from tests.test_setup_tools import REASON, edit, edited, served, table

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
    cables = Cables(tmp_path, monkeypatch)
    cables.plug("ttyUSB0", "1-2", SimOwonOEL(), **CH340)
    path = write_bench(tmp_path)
    async with served(path) as (app, client):
        app.scan_root = cables.root
        [port] = edited(await client.call_tool("bench_scan"))["serial_ports"]
        assert port["usb_serial"] is None and port["usb_path"] == "1-2"
        assert "owon_oel" in " ".join(port["notes"])
        assert "OWON OEL loads usually have these USB IDs" in port["notes"][-1]
        asked = await ask(client, "1-2", "owon_oel")
        load = asked["add"] | {name: LOAD[name] for name in asked["add_also_needs"]}
        proposed = {k: load[k] for k in ("driver", "limits")}
        preview = edited(
            await client.call_tool("bench_file_read", {"proposed": proposed})
        )
        assert preview["shown"] == [
            "INPUT up to 30 V, 2 A and the model's rating in watts"
        ]
        added = edited(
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
        assert added["allow_rules"][1] == "mcp__beamfind__load_input_off"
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
    """And so does a move to another port: through this driver and these line settings,
    since the cable was plugged in. A later try that failed takes it away. Neither
    edit opens the port."""
    cables = Cables(tmp_path, monkeypatch)
    for name, port in (("ttyUSB0", "1-2"), ("ttyUSB1", "1-3")):
        cables.plug(name, port, SimOwonOEL(), **CH340)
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

        def said(port="1-2", devnum=5, model="OEL1520", serial="1234567", **more):
            cable = UsbDevice(port, "1a86", "7523", "", devnum)
            reply = f"OWON,{model},{serial},FV:V1.5.0"
            found = {"driver": "owon_oel", "line": line, "reply": reply, "at": 0.0}
            found |= more
            record.begin(cable, lambda: None, again=True)  # whatever was there
            record.settle(cable, record.entry(cable, "found", **found))

        call = (
            f"bench_identify_port with port {cables.dev}/ttyUSB0, driver owon_oel, baud"
            " 115200, data_bits 8, parity none, stop_bits 1, flow_control none"
        )
        for other, why in (
            ({"port": "1-3"}, "Nothing has"),
            ({"devnum": 4}, "Nothing has"),
            ({"driver": "fluke45"}, "Nothing has"),
            *(({"line": line | {name: 9}}, "Nothing has") for name in LINE_FIELDS),
            ({"serial": "7654321"}, "expected '1234567', found '7654321'"),
            ({"model": "OEL8511"}, "doesn't support the OEL8511 yet"),
        ):
            said(**other)
            result = await client.call_tool("bench_file_edit", add)
            assert result.is_error and why in text(result), other
            # The one step that puts it right, unless nothing can.
            assert (call in text(result)) is ("model" not in other), other
        sim = cables.behind[f"{cables.dev}/ttyUSB0"]
        for model, outcome in (("OEL9999", "not_usable"), ("OEL1520", "no_answer")):
            said()
            sim.model = model
            if outcome == "no_answer":
                lose_reply(sim)
            assert (await ask(client, "1-2", "owon_oel"))["outcome"] == outcome
            result = await client.call_tool("bench_file_edit", add)
            assert result.is_error and "no answer that Beamfind can use" in text(result)
        assert path.read_bytes() == original
        assert (await ask(client, "1-2", "owon_oel"))["outcome"] == "identified"
        opened = len(cables.log)
        edited(await client.call_tool("bench_file_edit", add))
        said(port="1-3", devnum=4)
        move = {"before": {"usb_port": "1-2"}, "after": {"usb_port": "1-3"}}
        result = await edit(client, "load", **move)
        assert result.is_error and "bench_identify_port" in text(result)
        said(port="1-3")
        edited(await edit(client, "load", **move))
        said(port="1-3", devnum=4)
        same = {"usb_port": "1-3"}  # named, but not moved
        dates = [same | {"wiring_date": f"2026-12-{day}"} for day in (21, 22)]
        edited(await edit(client, "load", before=dates[0], after=dates[1]))
        assert len(cables.log) == opened
        moved_back = await ask(client, "1-2", "owon_oel")
        assert moved_back["add"] is None and "It's `load`" in str(moved_back["notes"])
        assert "change that entry's usb_port." in str(moved_back["notes"])


@pytest.mark.anyio
async def test_a_load_moves_to_a_cable_on_its_rear_port(tmp_path, monkeypatch):
    """Any cable, known by its own number. The entry's cable can't be changed, so setup
    says to remove the entry first. One restart applies both edits."""
    cables = Cables(tmp_path, monkeypatch)
    cables.plug("ttyUSB0", "1-3", SimOwonOEL(), **FTDI)
    path = bench(tmp_path, LOAD_TABLE)
    async with served(path) as (app, client):
        app.scan_root = cables.root
        await settle(app)
        asked = await ask(client, "1-3", "owon_oel")
        [note] = asked["notes"]
        assert asked["add"] is None
        assert note.endswith("remove that entry and add it again.")
        # Its old port is empty, so nothing can read it off any more.
        looked = {"usb_port": "1-2", "sysfs_root": cables.root, "dev_root": cables.dev}
        look = partial(find_serial, "1a86", "7523", **looked)
        monkeypatch.setattr(app.workers["load"], "_open_transport", look)
        app.sims["load"].gone = True
        assert (await client.call_tool("load_status")).is_error
        why = app.workers["load"].state.health_reason
        assert "probably switched off or not connected" in why
        read = edited(await client.call_tool("bench_file_read"))
        whole, words = read["units"]["load"], read["unread"]["load"]
        gone = {"without_reading_outputs": words}
        edited(await edit(client, "load", before=whole, **gone))
        load = (await ask(client, "1-3", "owon_oel"))["add"]
        assert load["usb_serial"] == FTDI["serial"] and "usb_port" not in load
        after = load | {name: whole[name] for name in ("limits", "wiring")}
        after["wiring_date"] = "2026-12-30"
        shown = ["INPUT up to 30 V, 2 A and the model's rating in watts"]
        edited(await edit(client, "load", after=after, shown=shown))
        # Never used yet, so it goes unasked, though the old one still can't be read.
        edited(await edit(client, "load", before=await table(client, "load")))
        edited(await edit(client, "load", after=after, shown=shown))
        assert (await idle_answer(app, drain=False))["idle"]
    async with served(path) as (app, client):
        await settle(app)
        assert app.workers["load"].state.identity.row.idn_model == "OEL1520"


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
