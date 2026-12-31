"""The scope's tools over MCP (Task 29): the arm/fetch pair across calls with the
supply's turn-on between them, the on-screen record, lease end with an arm
pending, a hang and the re-authorization that ends it, the screenshot's image,
the capture tools, and the tool list. Each runs in-process on one fake clock,
with the simulated Tek, and the scope oracle checks every scope call."""

import base64
import re

import pytest
import test_server as srv
from conftest import WALL_START, timed
from scope import test_capture
from scope.test_arm_fetch import LEASE_ENDED, MODE, disarmed, tool
from scope.test_capture import STOP, WAVE
from scope.test_on_screen import REUSED, panel_single, screen
from scope.test_watch import KEY, STOPPED_NOTICE, armed, caught_up, hms, poll
from scope.test_watch import triggered as seen_triggered

from beamfind.sim.tek_mso2000 import LINE, PRE_DIVS
from beamfind.workers import Health

pytestmark = pytest.mark.anyio
bench = test_capture.bench

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
CH1 = {"channels": {"CH1": {"volts": 2.5, "amps": 0.05, "enabled": True}}}
# The verdict on a trigger before the stimulus (Design 5.4): when the trigger came,
# how long before the stimulus, and that the record doesn't show it.
TIMELINE = re.compile(
    r"triggered between (\d\d:\d\d:\d\d\.\d\d) and (\d\d:\d\d:\d\d\.\d\d),"
    r" (\d+\.\d) s before supply_output_on at (\d\d:\d\d:\d\d\.\d\d); this record"
    r" doesn't show it; the scope is stopped; arm again"
)
# The tools Plan 1 marks, and the setup assistant's; Plan 2 adds none (nothing on a
# scope energizes).
PLAN_1_MARKED = {
    "bench_arm",
    "bench_file_edit",
    "bench_identify_network",
    "bench_identify_port",
    "bench_reclaim",
    "command_live",
    "supply_limits_raise",
    "supply_output_on",
    "supply_set_live",
    "supply_setup_save",
}
PLAN_2_PREFIXES = ("scope_", "capture_")


async def supply_call(r, name, arguments=None):
    """A call on the supply, then the watch polls the supply's sends moved the
    clock past."""
    result = await r.client.call_tool(name, arguments or {})
    assert not result.is_error, srv.text(result)
    await caught_up(r)
    return result.structured_content


async def turn_on(r):
    """Preview, then supply_output_on on the prompt route (the harness's call
    stands for the user's approval in Claude Code's prompt): the stimulus, and the
    wall times just before and after the call."""
    plan = await supply_call(r, "supply_preview_output_on", {"channels": ["CH1"]})
    assert plan["blocked"] == [] and plan["will_go_live"] == ["CH1"]
    before = r.clock.wall()
    on = await supply_call(
        r,
        "supply_output_on",
        timed(
            {
                "channels": plan["will_go_live"],
                "expect": plan["expect"],
                "timer_s": plan["timer_s"],
            }
        ),
    )
    after = r.clock.wall()
    assert on["approved_via"] == "prompt"
    assert r.app.sims["supply"].live() == {"CH1"}
    return before, after


async def window(r, key, **span):
    result = await r.client.call_tool(
        "capture_window", {"capture_id": key, "channel": "CH4", **span}
    )
    assert not result.is_error, srv.text(result)
    return result.structured_content


def trigger_wall(r):
    """When the sim's last record triggered, on the wall clock."""
    return WALL_START + r.sim.record.trigger_t


async def test_arm_supply_on_fetch(bench):
    async with bench(supply=True) as r:
        armed_at = (await armed(r))["armed_wall"]
        await poll(r, 2)
        await supply_call(r, "supply_configure", CH1)
        before, after = await turn_on(r)
        # A poll that still reads READY, after the turn-on; then the trigger.
        await poll(r)
        assert r.sim.trigger_state == "READY"
        await seen_triggered(r)
        # Switched off again before the fetch, as one does to protect a board.
        await supply_call(r, "supply_output_off")
        assert r.app.sims["supply"].live() == set()
        data = await tool(r, "scope_fetch")
        assert data["trigger"] == "triggered"
        assert "supply_output_off at" in " ".join(data["notes"])
        assert r.store.get(data["capture_id"]).label == "triggered"
        unit, s, label = data["stimulus"]
        assert (unit, label) == ("supply", "supply_output_on")
        assert armed_at < before <= s <= after
        lower, upper = data["bracket"]
        # The bracket comes after the stimulus, and holds the sim's trigger.
        assert s <= lower <= trigger_wall(r) <= upper
        assert r.sim.record.complete and not r.sim.record.untriggered
        assert data["summaries"]["CH4"]["points"] == r.sim.record.length
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"


async def test_stray_trigger_before_supply_on_refused(bench):
    async with bench(supply=True) as r:
        # Before the arm: sent after it, the configure would be a stimulus too.
        await supply_call(r, "supply_configure", CH1)
        await armed(r)
        await poll(r)
        # A stray trigger between the arm and the turn-on.
        await seen_triggered(r)
        stray = trigger_wall(r)
        await poll(r, 4)
        before, after = await turn_on(r)
        text = await tool(r, "scope_fetch", refusal="this record doesn't show it")
        match = TIMELINE.search(text)
        assert match, text
        lower, upper, gap, stimulus = match.groups()
        # The window holds the stray trigger, and the stimulus is the turn-on.
        assert lower <= hms(stray) <= upper
        assert hms(before) <= stimulus <= hms(after)
        assert float(gap) > 0
        disarmed(r)
        await supply_call(r, "supply_output_off")


async def test_on_screen_after_panel_single(bench):
    async with bench() as r:
        r.sim.signals["CH4"] = LINE
        record = panel_single(r)
        assert record.origin == "panel"
        runs = len(r.events("run"))
        data = await screen(r, timeout_s=None, if_no_trigger=None)
        # The panel's record, taken as it was: labelled reused, nothing re-armed.
        assert data["trigger"] == "reused"
        assert REUSED in data["notes"]
        assert r.sim.record is record and len(r.events("run")) == runs
        assert data["summaries"]["CH4"]["points"] == record.length
        key = data["capture_id"]
        codes = r.sim._record_codes(record, "CH4")
        assert r.store.load(key, "CH4").tobytes() == codes
        assert [w.detail["source"] for w in r.events("waveform")] == ["CH4"]


async def test_lease_end_with_pending_arm(bench):
    async with bench() as r:
        await armed(r)
        await poll(r)
        assert r.sim.running and r.sim.trigger_state == "READY"
        await poll(r, step=200, kind="lease_end", restore_trigger_mode="auto")
        assert not r.app.leases.holds_lease("scope", r.session.token)
        # The Single was still waiting: the clean-up's STOP cut it short.
        [stop] = r.events("stop")
        assert stop.detail["origin"] == "remote"
        assert not r.sim.record.complete and r.sim.record.trigger_t is None
        # STOP, then the trigger mode put back, and no record read.
        assert [c for c in r.sent if "?" not in c][-2:] == [STOP, MODE]
        assert WAVE not in r.sent and not r.events("waveform")
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"
        assert not r.worker.background_scheduled(KEY)
        notes = " ".join((await tool(r, "scope_status"))["notes"])
        assert LEASE_ENDED in notes and STOPPED_NOTICE in notes
        assert r.store.list() == []


async def test_quarantine_reauthorize_reenumerate(bench):
    async with bench() as r:
        assert (await tool(r, "scope_status"))["running"] is False
        before = r.worker.state.generation
        hung_on = r.sim.connection
        # A query the scope never answers: the read finds nothing coming, and the
        # link hangs, as the bench saw (Design 9).
        r.tap.drop = lambda text: text == "ACQuire:STATE?"
        refused = await r.client.call_tool("scope_status", {})
        r.tap.drop = None
        r.observer.check({}, refused, "scope_status")
        assert refused.is_error and not refused.structured_content
        # The call says what was in flight, and that re-authorizing the device
        # brought the scope back.
        text = srv.text(refused)
        assert "command in flight: ACQuire:STATE?" in text, text
        assert "re-authorized its USB device at 1-1" in text, text
        assert "back in service" in text, text
        [hang] = r.events("hang")
        assert hang.detail == {"cause": "unanswered read", "connection": hung_on}
        # The worker re-authorized the device once, which ended the hang.
        [reauthorization] = r.events("reauthorize")
        assert reauthorization.detail["was_hung"] is True
        assert reauthorization.detail["hung"] is False
        assert reauthorization.detail["connection"] == hung_on + 1
        assert r.worker.state.generation == before + 1
        # The new connection opened with the identity check.
        probe = [
            e.detail["text"]
            for e in r.events("command")
            if e.detail["connection"] == hung_on + 1
        ]
        assert probe[:3] == ["*IDN?", "HEADer OFF", "LOCk?"]
        # The next call runs on it, on the new generation. (The observer models
        # the calls up to a quarantine and its probe, not a call after it, so
        # this one isn't checked by the oracle.)
        seen = len(r.events("command"))
        status = await tool(r, "scope_status", client=r.client)
        assert status["running"] is False
        after = r.events("command")[seen:]
        assert [e.detail["text"] for e in after] == r.sent
        assert {e.detail["connection"] for e in after} == {hung_on + 1}
        assert r.worker.state.generation == before + 1
        assert r.worker.state.health is Health.OK
        assert len(r.events("reauthorize")) == 1


async def test_screenshot_image_content(bench):
    async with bench() as r:
        result = await r.client.call_tool("scope_screenshot", {})
        r.observer.check({}, result, "scope_screenshot")
        assert not result.is_error, srv.text(result)
        image = result.content[1]
        assert image.type == "image" and image.mime_type == "image/png"
        png = base64.b64decode(image.data, validate=True)
        assert png.startswith(PNG_SIGNATURE)
        assert png == r.sim._draw_screen()
        assert result.structured_content["bytes"] == len(png)


async def test_capture_tools_over_mcp(bench):
    async with bench() as r:
        r.sim.signals["CH4"] = LINE
        data = await r.call()
        key = data["capture_id"]
        codes = r.sim._record_codes(r.sim.record, "CH4")
        listed = await r.client.call_tool("capture_list", {})
        assert not listed.is_error, srv.text(listed)
        [entry] = listed.structured_content["captures"]
        assert entry["id"] == key
        assert entry["label"] == "triggered"
        assert entry["channels"] == {"CH4": len(codes)}
        info = await r.client.call_tool("capture_info", {"capture_id": key})
        assert not info.is_error, srv.text(info)
        info = info.structured_content
        assert info["id"] == key and info["unit"] == "scope"
        assert info["label"] == "triggered"
        assert info["session_public_id"] == r.session.public_id
        assert info["channels"]["CH4"]["summary"] == data["summaries"]["CH4"]
        assert info["channels"]["CH4"]["summary"]["points"] == len(codes)
        # The sim's codes in volts, as the record was acquired: 25 levels a
        # division, from the channel's position, at its scale and offset.
        record = r.sim.record
        state = record.settings["CH4"]
        levels = [int.from_bytes([c], signed=True) for c in codes]

        def volts(level):
            return (level / 25 - state.position) * state.scale + state.offset

        whole = await window(r, key, start_s=-1, stop_s=1, max_points=200)
        assert whole["mode"] == "buckets" and whole["points"] == len(codes)
        assert min(whole["buckets"]["min"]) == pytest.approx(volts(min(levels)))
        assert max(whole["buckets"]["max"]) == pytest.approx(volts(max(levels)))
        # Ten raw points from the trigger on: the sim's, point for point. The
        # trigger is PRE_DIVS divisions after the record's first point.
        dt = 10 * record.time_scale / record.length
        at = round((PRE_DIVS * record.time_scale - record.delay) / dt)
        raw = await window(r, key, start_s=0, stop_s=9.5 * dt)
        assert raw["mode"] == "raw"
        assert raw["times_s"] == pytest.approx([k * dt for k in range(10)])
        assert raw["volts"] == pytest.approx([volts(v) for v in levels[at : at + 10]])


@pytest.mark.parametrize("mode", srv.MODES)
async def test_tool_list_upfront_and_unmarked(bench, mode):
    async with (
        bench(supply=True) as r,
        srv.connected(r.app, mode, r.session) as client,
    ):
        tools = {t.name: t for t in (await client.list_tools()).tools}
    plan_2 = {name for name in tools if name.startswith(PLAN_2_PREFIXES)}
    assert {"scope_capture", "scope_arm", "scope_fetch", "scope_screenshot"} <= plan_2
    assert {"capture_list", "capture_info", "capture_window"} <= plan_2
    upfront = {n for n, t in tools.items() if (t.meta or {}).get(srv.ALWAYS)}
    assert upfront == {"scope_capture", "bench_status", "command_search"}
    marked = {n for n, t in tools.items() if (t.meta or {}).get(srv.REQUIRES)}
    assert marked == PLAN_1_MARKED
    assert tools["bench_file_read"].annotations.read_only_hint is True
    assert tools["bench_scan"].annotations.read_only_hint is True
    for name in plan_2:
        assert srv.REQUIRES not in (tools[name].meta or {}), name
