"""Add a generator through the service's bench-file writer."""

import pytest

from beamfind.config import load_bench
from beamfind.daemon import build_app
from beamfind.sim.tek_afg import SimTekAFG
from tests.conftest import FakeClock
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, text
from tests.test_setup_tools import REASON, edit, edited


@pytest.mark.anyio
async def test_bench_file_edit_adds_a_generator_with_its_first_limits(tmp_path):
    path = write_bench(tmp_path, "[units]\n")
    after = {
        "driver": "tek_afg",
        "usb_serial": "1234567",
        "instrument_serial": "1234567",
        "wiring_date": "2026-12-20",
        "wiring": {"CH1": "scope CH1", "TRIGGER_OUT": "scope CH3"},
    }
    limits = {"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}}
    clock = FakeClock()
    app = build_app(
        path,
        simulate=True,
        drivers_dir=path.parent / "drivers",
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        missing = await edit(client, "afg", after=after)
        assert missing.is_error and "limits" in text(missing)
        line = "CH1 \u22120.5 V to +1 V at High Z"
        unshown = await edit(client, "afg", after=after | {"limits": limits})
        assert unshown.is_error and line in text(unshown)
        assert "afg" not in load_bench(path).units
        arguments = {
            "instrument": "afg",
            "reason": REASON,
            "after": after | {"limits": limits},
            "shown": [line],
        }
        result = edited(await client.call_tool("bench_file_edit", arguments))
        assert result["action"] == "add"
        assert load_bench(path).units["afg"].limits == limits
        assert "afg" not in app.workers
        assert "mcp__beamfind__afg_configure" in result["allow_rules"]
        assert "mcp__beamfind__afg_output_on" not in result["allow_rules"]

    restarted = build_app(
        path,
        simulate=True,
        sims={"afg": SimTekAFG(clock=clock.monotonic)},
        drivers_dir=path.parent / "drivers",
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
    )
    session = new_session()
    async with (
        running(restarted, session),
        connected(restarted, "legacy", session) as client,
    ):
        status = await client.call_tool("afg_status")
        assert not status.is_error, text(status)
        assert (
            status.structured_content["channels"]["CH1"]["limits"]
            == "CH1 −0.5 V to +1 V at High Z"
        )
        configured = await client.call_tool("afg_configure", {"amplitude": 0.5})
        assert not configured.is_error, text(configured)
        channel = configured.structured_content["after"]
        assert channel["nominal_peaks"] == {
            "low": -0.25,
            "high": 0.25,
        }
        assert channel["peaks"] == {"low": -0.250525, "high": 0.250525}
