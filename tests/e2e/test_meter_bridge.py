"""Read the simulated DMM4020 through the daemon and the real stdio bridge."""

import anyio
import pytest

from .conftest import assert_no_token, audit
from .test_restart import MODES, TEST_S, ok


@pytest.mark.anyio
@pytest.mark.parametrize("mode", MODES)
async def test_meter_status_and_read_through_the_bridge(
    tmp_path, daemon, bridges, short_socket_path, replies, mode
):
    state = tmp_path / "state"
    with anyio.fail_after(TEST_S):
        await daemon(state, tmp_path / "sim", short_socket_path, meter=True)
        async with bridges.client(mode) as client:
            status = await ok(client, "meter_status", {})
            assert status["model"] == "DMM4020" and status["serial"] == "1234567"
            assert status["profile"] == "dmm4020" and status["health"] == "ok"
            assert status["configuration"]["primary"]["function"] == "VDC"
            assert status["last_reading"] is None
            result = await ok(client, "meter_read", {})
            assert result["samples"] == 1 and not result["partial"]
            [reading] = result["readings"]
            assert reading["display"] == "primary" and reading["acquisition"] == "fresh"
            assert reading["unit"] == "VDC" and reading["validity"] == "ok"
            assert reading["value"] == 0.0
            again = await ok(client, "meter_status", {})
            assert again["last_reading"] == reading
    commands = [
        r["command"]
        for r in audit(state)
        if r["type"] == "command" and r["unit"] == "meter"
    ]
    assert commands.count("MEAS1?") == 1
    assert "REMS" not in commands
    assert_no_token(tmp_path, set(), replies)
