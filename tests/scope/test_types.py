"""What the scope class shares and what each type adds, on families that nobody has."""

from dataclasses import replace

import pytest
import test_server as srv
from scope.bench import read, scope_bench  # noqa: F401 - the bench fixture
from scope.made_up import Clamp, Confirmed, Manual, Plain

from beamfind.effects import Effect
from beamfind.instruments.base import tool_effects
from beamfind.sim.tek_mso2000 import Signal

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


async def test_a_recording_goes_by_what_its_family_says(bench):
    async with bench(family=Clamp) as (client, sim, _, app, _):
        sim.signals["CH1"] = Signal("sine", 1, 3000)
        out = await client.call_tool("scope_capture", {"channels": ["CH1"]})
        assert not out.is_error, srv.text(out)
        taken = out.structured_content
        kept = taken["settings"]["channels"]["CH1"]
        assert (kept["rails"], kept["unit"], kept["inverted"]) == ([-20, 30], "A", True)
        codes = app.capture_store.load(taken["capture_id"], "CH1")
        clipped = int(((codes <= -20) | (codes >= 30)).sum())
        assert 0 < clipped == taken["summaries"]["CH1"]["clipped"]
        # At 10 s/div its twelve divisions last 120 s, half of them after the trigger.
        slow = {"timebase": {"seconds_per_div": 10.0, "delay_s": 0.0}}
        await client.call_tool("scope_configure", slow)
        out = await client.call_tool("scope_capture", {"channels": ["CH1"]})
        assert "61.5 s pre-trigger + 60 s fill" in srv.text(out)


@pytest.mark.parametrize("family", [Manual, Confirmed])
async def test_what_goes_out_after_a_lost_reply_on_a_model_from_its_manual(
    bench, tmp_path, family
):
    """One that nobody has confirmed is opened again by the next call. A confirmed one
    waits for a replug, and with a new firmware it's asked only who it is."""
    accepted = family is Manual
    async with bench(family=family.catalog_in(tmp_path), line=accepted) as (
        client,
        sim,
        tap,
        app,
        _,
    ):
        await read(client)
        state = app.workers["scope"].state
        sim.on_unanswered_read = lambda: None  # its link stays up
        tap.drop = lambda message: message == "TRIGger:STATE?"
        assert (await client.call_tool("scope_status", {})).is_error
        assert tap.received[-1] == "TRIGger:STATE?"
        assert state.health == ("absent" if accepted else "quarantined")
        tap.drop, mark = None, len(tap.received)
        if accepted:
            assert (await read(client))["health"] == "ok"
            assert tap.received[mark : mark + 2] == ["*IDN?", "HEADer OFF"]
            return
        sim.firmware = "v1.60"
        sim.gone = True
        sim.gone = False
        out = await client.call_tool("scope_status", {})
        assert out.is_error and "`unconfirmed = true`" in srv.text(out)
        assert set(tap.received[mark:]) == {"*IDN?"}
