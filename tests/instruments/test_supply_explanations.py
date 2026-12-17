"""Standing explanations from selected readings, on both supply layouts."""

import pytest

from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_cap_targets import targets
from tests.instruments.test_supply_limits_lower import ON, supply_notices
from tests.test_server import text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench, layout, session = lowers.bench, lowers.layout, lowers.session
CH, STATUS, OFF = "CH1", "supply_status", "supply_output_off"
VALUE, STATE = "VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"


async def query(client, command):
    result = await client.call_tool(
        "command_query", {"unit": "supply", "command": command}
    )
    assert not result.is_error, text(result)
    return float(result.structured_content["reply"])


async def status(client):
    result = await client.call_tool(STATUS, {})
    assert not result.is_error, text(result)
    data = result.structured_content
    assert data["notices"] == await supply_notices(client)
    return data["notices"]


@pytest.mark.parametrize("value", [3, 2])
async def test_direct_control(bench, value):
    """A single benign reply neither opens nor pays off a target."""
    async with bench(audit=True, volts=3) as (_, sim, _, client):
        sim.panel_select(CH)
        sim.panel_set_vlimit(CH, value, True)
        assert await query(client, VALUE) == value
        assert not targets(await supply_notices(client))
        sim.panel_set_vlimit(CH, 4, True)
        assert targets(await status(client)) == ["3 V"]
        sim.panel_set_vlimit(CH, value, True)
        for command in (STATE, VALUE):
            assert await query(client, command) == (1 if command == STATE else value)
            assert targets(await supply_notices(client)) == ["3 V"]
        assert not targets(await status(client))


@pytest.mark.parametrize("ignore", [True, False])
async def test_release_control(bench, ignore):
    async with bench(audit=True, volts=3) as (app, sim, _, client):
        sim.panel_set_vlimit(CH, 6, True)
        if ignore:
            sim.ignore_next("VOLTAGE:LIMIT 3")
        start = len(sim.sent)
        result = (
            await client.call_tool("supply_output_on", ON)
            if ignore
            else await sim.approved_on(client, ON)
        )
        wire = [
            m.text
            for m in sim.sent[start:]
            if m.channel == CH and m.text.startswith("VOLTAGE:LIMIT")
        ]
        pair = [VALUE, STATE]
        assert wire[:4] == [*pair, "VOLTAGE:LIMIT 3", VALUE]
        if ignore:
            assert (
                result.is_error and not sim.master and "OUTPUT ON" not in sim.received
            )
            assert wire == [*pair, "VOLTAGE:LIMIT 3", VALUE]
            assert not app.journal.operations()
            assert targets(await supply_notices(client)) == ["3 V"]
        else:
            assert not result.is_error and sim.live() == {CH}
            assert wire[4:10] == ["VOLTAGE:LIMIT:STATE ON", STATE, *pair, *pair]
            assert not targets(await supply_notices(client))
            assert app.journal.operations()[0]["route"] == "prompt"
        stop = len(sim.sent)
        assert not (await client.call_tool("bench_safe", {})).is_error
        assert not sim.master and not sim.live()
        assert not any(m.text.startswith("VOLTAGE:LIMIT") for m in sim.sent[stop:])
