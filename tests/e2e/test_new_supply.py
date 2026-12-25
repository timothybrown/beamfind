"""A new user's Rigol DP832, from an empty bench file to a turn-off, over the real
bridge. The service runs in this process, so that its USB is a simulated one."""

import anyio
import pytest

from beamfind import daemon
from beamfind.sim.rigol_dp800 import SimRigolDP800
from tests.test_bench_identify import Bus
from tests.test_benchfile import write_bench
from tests.test_daemon import serving

from .test_restart import MODERN, TEST_S, ok, text

pytestmark = pytest.mark.anyio

ENTRY = {
    "wiring": {"CH1": "nothing"},
    "wiring_date": "2026-12-24",
    "limits": {ch: {"volts": 5, "amps": "none"} for ch in ("CH1", "CH2", "CH3")},
}


async def test_a_dp832_from_an_empty_bench_file(
    tmp_path, monkeypatch, bridges, short_socket_path
):
    bus = Bus(tmp_path, monkeypatch)
    sim = SimRigolDP800("DP832", serial="2345678")
    sim.reply_delay_s = 0  # the port of a new instrument waits for none
    bus.plug(0, "2-1", sim, vid="1ab1", pid="0e11", serial="A1", product="DP832")
    path = write_bench(tmp_path, "[units]\n")

    def service(**sims):
        drivers = tmp_path / "drivers"
        app = daemon.build_app(path, drivers_dir=drivers, simulate=True, sims=sims)
        app.scan_root = bus.root
        return serving(app, short_socket_path)

    with anyio.fail_after(TEST_S):
        async with bridges.client(MODERN) as client:
            async with service():
                [found] = (await ok(client, "bench_scan", {}))["devices"]
                named = {name: found[name] for name in ("usb_path", "devnum")}
                asked = await ok(client, "bench_identify", {"devices": [named]})
                [supply] = asked["devices"]
                assert (supply["model"], supply["serial"]) == ("DP832", "2345678")
                assert supply["channels"] == ["CH1", "CH2", "CH3"]
                assert {*ENTRY, "unconfirmed"} == {*supply["add_also_needs"]}
                name, entry = supply["suggested_name"], supply["add"] | ENTRY
                add = {"instrument": name, "reason": "It's new", "after": entry}
                refused = await client.call_tool("bench_file_edit", add)
                assert refused.is_error
                assert "Ask the user whether they accept that" in text(refused)
                entry["unconfirmed"] = True
                added = await ok(client, "bench_file_edit", add)
                assert f"`/mcp__beamfind__bench_test {name}`" in str(added["notes"])
            assert [event.detail for event in sim.log] == ["*IDN?", "remote"]

            async with service(**{name: sim}):
                status = await ok(client, f"{name}_status", {})
                assert status["model"] == "DP832"
                assert {o["output"] for o in status["outputs"].values()} == {"off"}
                on = {"channels": ["CH1"]}
                preview = await ok(client, f"{name}_preview_output_on", on)
                expect = {"CH1": {"volts": 0, "amps": 3}}
                assert preview["arguments"]["expect"] == expect
                sim.panel_output_key("CH1")
                stopped = await ok(client, f"{name}_output_off", {})
                assert stopped["outputs"] == dict.fromkeys(("CH1", "CH2", "CH3"), "off")
                assert not sim.channel("CH1").output
