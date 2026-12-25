"""What the scope class shares and what each type adds, on families that nobody has."""

from dataclasses import replace

import pytest
import test_server as srv
from scope.bench import read, scope_bench  # noqa: F401 - the bench fixture
from scope.made_up import Plain

from beamfind.effects import Effect
from beamfind.instruments.base import tool_effects

pytestmark = pytest.mark.anyio


async def test_a_scope_that_doesnt_count_has_the_shared_tools(bench):
    """With no counter hook, it sets up, reads and shows the scope, and a write asks
    first whether the scope is still Beamfind's to change."""
    assert tool_effects(Plain) == {
        "configure": Effect.CONFIGURE,
        "screenshot": Effect.CONFIGURE,
        "status": Effect.PASSIVE,
    }
    async with bench(family=Plain) as (client, sim, tap, app, _):
        on = {"channels": {"CH2": {"enabled": True}}}
        out = await client.call_tool("scope_configure", on | {"run": True})
        assert out.structured_content["run"] == {"requested": True, "accepted": True}
        out = await client.call_tool("scope_configure", {"run": False})
        assert out.structured_content["run"] == {"requested": False, "accepted": False}
        assert not sim.running
        assert (await read(client))["channels"]["CH2"]["enabled"] is True
        out = await client.call_tool("scope_screenshot", {})
        assert [c.type for c in out.content].count("image") == 1
        assert "SET?" not in tap.received
        # The user takes it back once the call's sequence has begun.
        driver = app.drivers["scope"]
        driver._services = replace(driver.services, taken_back=lambda unit: True)
        off = {"channels": {"CH2": {"enabled": False}}}
        out = await client.call_tool("scope_configure", off)
        assert out.is_error and "bench_reclaim" in srv.text(out)
        assert sim.channels["CH2"].on
