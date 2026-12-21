"""Direct writes and the settings they can actually supersede."""

import pytest

from tests.instruments import test_supply_limits_lower as lowers
from tests.instruments.test_supply_explanations import CH, OFF_ADVICE, status
from tests.instruments.test_supply_limits_lower import supply_notices
from tests.test_server import text

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("output_audit")]
bench, session = lowers.bench, lowers.session
VOLTS_ADVICE = (
    "CH1's setpoint, 6 V, is above its limit, 5 V: supply_output_on refuses CH1"
    " until it is lowered (supply_configure)"
)


@pytest.fixture(params=["2230"])
def layout(request):
    return request.param


@pytest.mark.parametrize(
    "command,volts,amps",
    [
        ("CURRENT:STEP 0.5", 6, 1.2),
        ("VOLTAGE:STEP 0.5", 6, 1.2),
        ("CURRENT 0.5", 6, 0.5),
        ("VOLTAGE 2", 2, 1.2),
        ("APPLY CH1,2,0.5", 2, 0.5),
    ],
)
async def test_unread_direct_settings(bench, monkeypatch, command, volts, amps):
    async with bench(audit=True, managed=False) as (_, sim, _, client):
        sim.panel_select("CH2" if command.startswith("APPLY") else CH)
        sim.panel_set(CH, volts=6, amps=1.2)
        lines = await status(client)
        assert VOLTS_ADVICE in lines and OFF_ADVICE in lines
        handle = sim.handle

        def inject(message):
            handle(message)
            if sim.received[-1] == command:
                sim.garble_next("VOLTAGE?")
                sim.garble_next("CURRENT?")

        monkeypatch.setattr(sim, "handle", inject)
        result = await client.call_tool(
            "command_set", {"instrument": "supply", "command": command}
        )
        assert not result.is_error, text(result)
        data = result.structured_content
        before = data["before"]["channels"][CH]
        after = data["after"]["channels"][CH]
        assert (before["volts_set"], before["amps_set"]) == (6, 1.2)
        assert (after["volts_set"], after["amps_set"]) == (None, None)
        channel = sim.channels[CH]
        assert (channel.volts, channel.amps) == (volts, amps)
        if ":STEP" in command:
            assert (
                channel.volts_step if command.startswith("VOLT") else channel.amps_step
            ) == 0.5
        for lines in (await supply_notices(client), await status(client)):
            assert (VOLTS_ADVICE in lines) == (volts == 6), lines
            assert (OFF_ADVICE in lines) == (amps == 1.2), lines


@pytest.mark.parametrize(
    "wire",
    [
        "CURRENT:TRIGGERED",
        "VOLTAGE:LEVEL:TRIGGERED",
        "VOLTAGE:TRIGGERED",
        "VOLTAGE:LIMIT",
    ],
)
async def test_unavailable_settings_do_not_supersede_warnings(bench, wire):
    async with bench(audit=True, managed=False) as (_, sim, _, client):
        sim.panel_set(CH, volts=6, amps=1.2)
        lines = await status(client)
        assert VOLTS_ADVICE in lines and OFF_ADVICE in lines
        mark = len(sim.sent)
        result = await client.call_tool(
            "command_live", {"instrument": "supply", "command": wire + " 0.5"}
        )
        assert result.is_error
        assert not sim.sent[mark:]
        assert await supply_notices(client) == lines
