"""Check the simulated AFG2021 through the daemon and the real stdio bridge."""

import anyio
import pytest

from tests.test_benchfile import EXAMPLE, write_bench

from .conftest import assert_no_token, audit
from .test_restart import MODES, TEST_S, ok


@pytest.mark.anyio
@pytest.mark.parametrize("mode", MODES)
async def test_generator_status_and_turn_off_through_the_bridge(
    tmp_path, daemon, bridges, short_socket_path, replies, mode
):
    state = tmp_path / "state"
    write_bench(tmp_path, EXAMPLE.read_text())
    with anyio.fail_after(TEST_S):
        await daemon(state, tmp_path / "sim", short_socket_path, keep_bench=True)
        async with bridges.client(mode) as client:
            status = await ok(client, "afg_status", {})
            assert status["model"] == "AFG2021" and status["firmware"] == "1.1.9"
            assert status["channels"]["CH1"]["output"] == "off"
            trigger = status["fixed_outputs"]["TRIGGER_OUT"]
            assert "Trigger Out" in trigger and "3.5 V" in trigger
            stopped = await ok(client, "afg_output_off", {})
            assert stopped["outputs"] == {"CH1": "off"}
            assert stopped["cannot_switch"] == [trigger]
    # CH1 started off. Check that the stop still sent OFF and read it back.
    records = [r for r in audit(state) if r["type"] == "command" and r["unit"] == "afg"]
    stop = next(i for i, r in enumerate(records) if r["command"] == "OUTPut1 OFF")
    verification = records[stop + 1]
    assert verification["command"] == "OUTPut1?"
    assert verification["reply"].strip() == "0"
    assert verification["errors"] == []
    assert_no_token(tmp_path, set(), replies)
