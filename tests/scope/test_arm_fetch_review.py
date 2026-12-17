"""The first review's findings on scope_arm and scope_fetch, kept as tests."""

import pytest
import test_server as srv
from scope.test_arm_fetch import arm, bench, tool
from scope.test_capture import RUN, STATE, STOP, TRIGGER

from beamfind.sim.tek_mso2000 import LINE, Signal

pytestmark = pytest.mark.anyio
__all__ = ["bench"]


@pytest.mark.parametrize("fault", ["ignored", "unknown"])
async def test_a1(bench, fault):
    async with bench() as r:
        await arm(r)
        r.mark = len(r.tap.received)
        if fault == "ignored":
            r.tap.drop = lambda c: c == STOP and r.sent.count(STOP) == 1
        else:
            r.reply(STATE, b"?", when=lambda: STOP in r.sent)
        out = await r.client.call_tool("scope_configure", {"run": False})
        if not out.is_error:
            d = out.structured_content
            assert d["run"]["accepted"] is False and not r.sim.running, (
                d,
                r.sim.running,
            )


@pytest.mark.parametrize("phase", ["arm", "fetch"])
async def test_a2(bench, phase):
    async with bench() as r:
        r.quiet()
        if phase == "fetch":
            await arm(r)
        r.reply(TRIGGER, b"?" * 256, when=lambda: r.sim.connection == 0)
        args = {"channels": ["CH4"]} if phase == "arm" else {}
        assert (await r.client.call_tool("scope_" + phase, args)).is_error
        old = [
            e.detail["text"] for e in r.events("command") if e.detail["connection"] == 0
        ]
        assert old[-1] == TRIGGER and len(r.events("reauthorize")) == 1


@pytest.mark.parametrize("loss", ["unplug", "quarantine"])
async def test_a3(bench, loss):
    async with bench() as r:
        await arm(r)
        old = r.worker.state.generation
        if loss == "unplug":
            r.sim.gone = True
        else:
            r.reply("*ESR?", b"?", when=lambda: r.sim.connection == 0)
        await r.client.call_tool("scope_status", {})
        r.sim.gone = False
        assert not (await r.client.call_tool("scope_status", {})).is_error
        assert r.worker.state.generation > old
        out = await r.client.call_tool("scope_configure", {"run": True})
        assert not out.is_error, (srv.text(out), r.sim.running, r.sim.trigger_mode)


@pytest.mark.parametrize("event", ["expiry", "drain", "timing"])
async def test_a4(bench, event):
    async with bench() as r:
        r.quiet()
        if event == "expiry":
            await tool(r, "scope_configure", run=False)
            r.clock.sleep(179)
        elif event == "drain":
            r.reply("*ESR?", b"?", when=lambda: r.sim.connection == 0)
        else:
            r.after("*ESR?", lambda: r.clock.sleep(0.05))
        out = await r.client.call_tool("scope_arm", {"channels": ["CH4"]})
        if not out.is_error:
            a = r.driver.pending_arm
            assert a is not None and a.generation == r.worker.state.generation
            assert a.lease_epoch == r.app.leases.lease_epoch("scope")
            assert out.structured_content["armed_wall"] == r.clock.wall()


async def test_a5(bench):
    async with bench() as r:
        await arm(r)
        r.clock.sleep(5)
        r.sim.turn("HORizontal:SCAle", "0.1")
        r.clock.sleep(3)
        r.sim.signals["CH4"] = LINE
        r.clock.sleep(2)
        assert len(r.events("run")) == 2 and r.sim.record.origin == "panel"
        out = await r.client.call_tool("scope_fetch", {})
        assert out.is_error, out.structured_content["trigger"]


@pytest.mark.parametrize("when", ["done", "in_poll"])
async def test_a6(bench, when):
    async with bench() as r:
        await arm(r)
        w = r.driver.pending_arm.watch

        def edge():
            r.sim.signals["CH4"] = LINE
            r.clock.sleep(0.03)

        if when == "done":
            # The fetch sees the Single done: the watch held still, so no due
            # poll sees it first.
            r.worker.cancel_background("arm-watch:scope")
            edge()
            r.clock.sleep(1)
        else:
            r.after(TRIGGER, edge)
        d = await tool(r, "scope_fetch")
        if when == "done":
            assert d["trigger_wall"] is None and w.first_triggered_wall is None
            assert w.done_wall is not None
            assert d["bracket"] == [w.last_ready_wall, w.done_wall]
        t = r.clock.wall() - (r.clock.now - r.sim.record.trigger_t)
        assert d["bracket"][0] <= t <= d["bracket"][1]


async def test_a7(bench):
    async with bench() as r:
        r.sim.time_scale = 0.001
        r.sim.trigger_source = "CH1"
        r.sim.trigger_mode = "NORM"
        await tool(r, "scope_configure", run=True)
        r.clock.sleep(2)
        assert r.sim.trigger_state == "READY"
        seen = []

        def delay(c):
            if len(r.events("run")) < 2:
                return
            if c == RUN:
                r.sim.signals["CH1"] = Signal("sine", 1, 1 / (r.clock.now + 12))
            if c == TRIGGER:
                seen.append((r.clock.now - r.events("run")[1].t, r.sim.trigger_state))
            if c.endswith("?") and r.sim.running:
                r.clock.sleep(0.021)

        r.tap.after = delay
        out = await r.client.call_tool(
            "scope_capture", {"channels": ["CH1"], "timeout_s": 10}
        )
        assert all(s == "READY" for t, s in seen if t < 4)
        assert not out.is_error, (srv.text(out), seen[-1])


async def test_a8(bench):
    async with bench(fill_s=1.45) as r:
        r.sim.trigger_source = "CH1"

        def edge():
            r.sim.signals["CH1"] = Signal("sine", 1, 1 / (r.clock.now + 1.75))

        r.after(RUN, edge)
        out = await r.client.call_tool(
            "scope_capture", {"channels": ["CH1"], "timeout_s": 0}
        )
        assert out.is_error, r.sim.record.trigger_t - r.events("run")[0].t


async def test_a9(bench):
    async with bench() as r:
        r.sim.channels["CH4"].trigger_level = 0
        await arm(r)
        start = r.clock.now
        r.after("HEADer OFF", lambda: r.clock.sleep(0.5))
        r.sim.signals["CH4"] = Signal("sine", 1, 1 / (start + 1.3))
        out = await r.client.call_tool("scope_fetch", {"timeout_s": 1})
        assert out.is_error, r.sim.record.trigger_t - start


@pytest.mark.parametrize("source", ["LINE", "CH1"])
async def test_a10(bench, source):
    async with bench() as r:
        r.sim.trigger_source = source
        r.sim.signals["CH1"] = Signal("sine", 1, 1000)
        r.after("*ESR?", lambda: r.clock.sleep(0.03))
        out = await r.client.call_tool("scope_arm", {"channels": ["CH1"]})
        assert out.is_error, (out.structured_content, r.sim.trigger_state)


async def test_a11(bench):
    async with bench() as r:
        r.quiet()
        r.sim.time_scale = 20
        r.sim.delay_time = -50
        out = await r.client.call_tool("scope_arm", {"channels": ["CH4"]})
        assert out.is_error
        assert RUN not in r.sent, srv.text(out)


async def test_a13_over_the_limit_keeps_the_arm_and_says_how_to_end_it(bench):
    # By ruling, a fetch refused for its size sends nothing and keeps the arm.
    async with bench() as r:
        r.sim.time_scale = 5
        r.sim.delay_time = 25
        await arm(r)
        text = await tool(r, "scope_fetch", timeout_s=60, refusal="120 s")
        assert r.sent == []
        assert "the arm is still pending" in text
        assert "shorter timeout" in text and '{"run": false}' in text
        assert r.driver.pending_arm is not None and r.sim.running
        r.sim.signals["CH4"] = LINE
        r.clock.sleep(30)
        data = await tool(r, "scope_fetch", timeout_s=1)
        assert data["trigger"] == "triggered"
        assert r.driver.pending_arm is None and not r.sim.running
