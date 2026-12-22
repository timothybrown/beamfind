"""The whole example bench through the service process and the real stdio bridge."""

import anyio
import pytest

from tests.test_benchfile import EXAMPLE, write_bench

from .conftest import assert_no_token, audit
from .test_restart import MODERN, TEST_S, ok

STATUS = {
    "supply_status": "2230-30-1",
    "scope_status": "MSO2024B",
    "meter_status": "DMM4020",
    "afg_status": "AFG2021",
    "load_status": "OEL1520",
}


def commands(state, unit: str) -> list[dict]:
    """The audited commands sent to ``unit``, oldest first."""
    return [r for r in audit(state) if r["type"] == "command" and r["unit"] == unit]


@pytest.mark.anyio
async def test_the_example_bench_through_the_bridge(
    tmp_path, daemon, bridges, short_socket_path, replies
):
    """Every instrument answers. Both outputs start off, and a turn-off still sends
    its command and then reads the output back. A meter reading is a fresh one."""
    state = tmp_path / "state"
    write_bench(tmp_path, EXAMPLE.read_text())
    with anyio.fail_after(TEST_S):
        await daemon(state, tmp_path / "sim", short_socket_path, keep_bench=True)
        async with bridges.client(MODERN) as client:
            status = {name: await ok(client, name, {}) for name in STATUS}
            assert {name: s["model"] for name, s in status.items()} == STATUS
            assert status["afg_status"]["channels"]["CH1"]["output"] == "off"
            assert status["load_status"]["input"] == "off"

            [trigger] = status["afg_status"]["fixed_outputs"].values()
            assert "Trigger Out" in trigger and "3.5 V" in trigger
            stopped = await ok(client, "afg_output_off", {})
            assert stopped["outputs"] == {"CH1": "off"}
            assert stopped["cannot_switch"] == [trigger]
            stopped = await ok(client, "load_input_off", {})
            assert stopped["outputs"] == {"INPUT": "off"}

            [reading] = (await ok(client, "meter_read", {}))["readings"]
            assert reading["acquisition"] == "fresh" and reading["validity"] == "ok"
            assert (reading["value"], reading["unit"]) == (0.0, "VDC")

    for unit, off, asked, reply in (
        ("afg", "OUTPut1 OFF", "OUTPut1?", "0"),
        ("load", "INP 0", "INP?", "OFF"),
    ):
        sent = commands(state, unit)
        stop = next(i for i, r in enumerate(sent) if r["command"] == off)
        read_back = sent[stop + 1]
        assert (read_back["command"], read_back["reply"].strip()) == (asked, reply)
    assert [r["command"] for r in commands(state, "meter")].count("MEAS1?") == 1
    assert_no_token(tmp_path, set(), replies)
