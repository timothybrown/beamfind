import pytest
from conftest import timed

from tests.instruments import test_supply_combined as combined
from tests.instruments import test_supply_limits_raise as raises
from tests.test_app_swap import write_bench
from tests.test_bench_tools import arm, armed, panel_on
from tests.test_server import text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench = combined.bench
session = combined.session
layout = combined.layout
rows = combined.rows

ACK = "CH1 (V1+V2, series): 45 V, above your 30 V high-voltage line"


def turn_on(volts, **extra):
    return timed(
        {
            "channels": ["V1+V2"],
            "expect": {"V1+V2": {"volts": volts, "amps": 0.5}},
            "timer_s": 60,
            **extra,
        }
    )


def assert_no_writes(wire):
    assert not [
        m
        for m in wire
        if "?" not in m and not m.startswith(("*CLS", "SYSTEM:", "INSTRUMENT:SELECT "))
    ], wire


async def test_a_crossing_turn_on_needs_the_preview_text(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await combined.enter(client, "series", turn_on(45)["expect"])
        preview = await client.call_tool(
            "supply_preview_output_on", {"channels": ["V1+V2"]}
        )
        mark = len(sim.received)
        refused = await client.call_tool("supply_output_on", turn_on(45))
        assert refused.is_error and ACK in text(refused), text(refused)
        assert_no_writes(sim.received[mark:])
        assert not app.journal.operations() and not sim.live()
        ack = preview.structured_content["high_voltage"]
        assert ack == ACK
        result = await client.call_tool(
            "supply_output_on", turn_on(45, high_voltage=ack)
        )
        assert not result.is_error, text(result)
        assert result.structured_content["live"]["V1+V2"] == "on"


async def test_text_when_nothing_crosses_is_refused(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await combined.enter(client, "series", turn_on(30)["expect"])
        mark = len(sim.received)
        result = await client.call_tool(
            "supply_output_on", turn_on(30, high_voltage=ACK)
        )
        assert (
            result.is_error
            and "no output" in text(result)
            and "high-voltage line" in text(result)
        ), text(result)
        assert_no_writes(sim.received[mark:])


async def test_a_wrong_acknowledgement_writes_nothing(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await combined.enter(client, "series", turn_on(45)["expect"])
        sim.panel_set_vlimit("CH3", 5, False)
        mark = len(sim.received)
        result = await client.call_tool(
            "supply_output_on", turn_on(45, high_voltage=ACK + " ")
        )
        assert result.is_error and ACK in text(result), text(result)
        assert_no_writes(sim.received[mark:])


async def test_the_preview_gives_set_lives_text(bench, rows):
    async with bench(path=rows) as (app, sim, _, client):
        await combined.live_series(client, volts=5, amps=0.1)
        assert not app.registry.get("supply_preview_output_on").marked
        mark = len(sim.received)
        preview = await client.call_tool(
            "supply_preview_output_on",
            {"channels": ["V1+V2"], "proposed": {"V1+V2": {"volts": 35, "amps": 0.1}}},
        )
        assert not preview.is_error, text(preview)
        assert_no_writes(sim.received[mark:])
        ack = preview.structured_content["high_voltage"]
        assert ack == "CH1 (V1+V2, series): 35 V, above your 30 V high-voltage line"
        result = await client.call_tool(
            "supply_set_live",
            {
                "channel": "V1+V2",
                "volts": 35,
                "expect_before": {"volts": 5, "amps": 0.1},
                "timer_s": 60,
                "high_voltage": ack,
            },
        )
        assert not result.is_error, text(result)
        assert sim.channels["CH1"].volts == 35


async def test_set_live_needs_the_text_when_the_state_after_crosses(bench, rows):
    async with bench(path=rows) as (_, sim, _, client):
        await combined.enter(client, "series", turn_on(45)["expect"])
        panel_on(sim, "CH1")
        change = {
            "channel": "V1+V2",
            "amps": 0.1,
            "expect_before": {"volts": 45, "amps": 0.5},
            "timer_s": 60,
        }
        mark = len(sim.received)
        refused = await client.call_tool("supply_set_live", change)
        assert refused.is_error and ACK in text(refused), text(refused)
        assert_no_writes(sim.received[mark:])
        result = await client.call_tool(
            "supply_set_live", change | {"high_voltage": ACK}
        )
        assert not result.is_error, text(result)
        assert sim.channels["CH1"].amps == 0.1


async def test_an_armed_call_never_crosses(bench, tmp_path):
    body = raises.body("2230").replace(
        '"V1+V2" = { volts = 0, amps = 0 }', '"V1+V2" = { volts = 50, amps = 1 }'
    )
    async with bench(path=write_bench(tmp_path, body)) as (_, sim, _, client):
        await combined.enter(client, "series", turn_on(45)["expect"])
        await arm(client, {"supply": {"V1+V2": {"volts": 50, "amps": 1}}})
        mark = len(sim.received)
        refused = await client.call_tool(
            "bench_armed_call", armed("supply_output_on", turn_on(45, high_voltage=ACK))
        )
        assert (
            refused.is_error
            and "arming" in text(refused)
            and "30 V high-voltage line" in text(refused)
        ), text(refused)
        assert_no_writes(sim.received[mark:])
        changed = await client.call_tool(
            "supply_configure", {"channels": turn_on(25)["expect"]}
        )
        assert not changed.is_error, text(changed)
        result = await client.call_tool(
            "bench_armed_call", armed("supply_output_on", turn_on(25))
        )
        assert not result.is_error, text(result)
        assert "CH1" in sim.live()


async def test_status_warns_above_the_line_while_off(bench, rows):
    async with bench(path=rows) as (_, _, _, client):
        await combined.enter(client, "series", turn_on(45)["expect"])
        notice = "CH1 (V1+V2, series) is set to 45 V, above your 30 V high-voltage line (output off)"
        status = await client.call_tool("supply_status", {})
        assert notice in status.structured_content["notices"]
        cached = await client.call_tool("bench_status", {})
        assert notice in cached.structured_content["units"][0]["notices"]


async def test_a_low_line_covers_a_single_channel(bench, tmp_path):
    body = raises.body("2230").replace("volts = 5.5", "volts = 6, high_voltage_v = 5")
    async with bench(path=write_bench(tmp_path, body)) as (_, _, _, client):
        points = {"CH1": {"volts": 6, "amps": 0.5}}
        changed = await client.call_tool("supply_configure", {"channels": points})
        assert not changed.is_error, text(changed)
        args = timed({"channels": ["CH1"], "expect": points, "timer_s": 60})
        ack = "CH1: 6 V, above your 5 V high-voltage line"
        refused = await client.call_tool("supply_output_on", args)
        assert refused.is_error and ack in text(refused), text(refused)
        result = await client.call_tool(
            "supply_output_on", args | {"high_voltage": ack}
        )
        assert not result.is_error, text(result)
