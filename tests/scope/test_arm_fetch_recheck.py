"""The re-check of Task 22's first fix round, kept as tests."""

import asyncio
import threading
from dataclasses import replace

import pytest
import test_server as srv
from scope.test_arm_fetch import MODE, arm, bench, tool
from scope.test_capture import RUN, STATE, STOP, TRIGGER
from scope.test_capture_timelines import replay

from beamfind.instruments.base import CallContext
from beamfind.sim.tek_mso2000 import LINE, Signal
from beamfind.workers import Authority

pytestmark = pytest.mark.anyio
__all__ = ["bench"]


def start(r, name, **args):
    auth = Authority(r.session.token, r.session.label, "none")
    spec = r.app.registry.get(name)
    c = CallContext(r.session, r.app, auth, None)
    return asyncio.create_task(spec.handler(c, spec.input_model(**args)))


def gate(r, command):
    entered, resume = threading.Event(), threading.Event()

    def pause():
        entered.set()
        assert resume.wait(5)

    r.after(command, pause)
    return entered, resume


@pytest.mark.parametrize("prior", [False, True])
async def test_cancel_in_drain(bench, prior):
    async with bench() as r:
        r.quiet()
        if prior:
            await tool(r, "scope_configure", run=False)
        entered, resume = gate(r, "*ESR?")
        t = start(r, "scope_arm", channels=["CH4"])
        try:
            await srv.wait_for(entered.is_set)
            assert r.driver.pending_arm and r.sim.running
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t
        finally:
            resume.set()
        await srv.settle(r.app)
        a = r.driver.pending_arm
        assert r.sim.running and r.sim.trigger_mode == "NORM"
        assert r.sim.stop_after == "SEQ"
        out = await r.client.call_tool("scope_configure", {"run": True})
        assert a and out.is_error, (a is None, out.is_error)


async def test_unread_fetch(bench):
    async with bench() as r:
        await arm(r)
        r.sim.signals["CH4"] = LINE
        r.clock.sleep(2)
        r.reply("CH4:SCAle?", b"?")
        out = await r.client.call_tool("scope_fetch", {})
        assert out.is_error and len(r.events("run")) == 1
        text = srv.text(out)
        assert "began another acquisition" not in text, text
        assert "changed" not in text and "couldn't read" in text, text


async def test_cross_stop(bench):
    async with bench(linger_s=0) as r:
        r.sim.time_scale = 0.001
        r.sim.channels["CH4"].trigger_level = 0
        await arm(r)
        r.sim.signals["CH4"] = Signal("sine", 1, 1 / (r.clock.now + 0.003))

        def finish():
            r.clock.sleep(0.014)
            r.sim.trigger_state = "READY"

        r.after(STATE, finish)
        d = await tool(r, "scope_fetch")
        t = r.clock.wall() - (r.clock.now - r.sim.record.trigger_t)
        assert d["bracket"][0] <= t <= d["bracket"][1], (d["bracket"], t)


async def test_stamp(bench):
    async with bench() as r:
        await arm(r)
        r.sim.signals["CH4"] = LINE
        r.clock.sleep(0.04)
        assert r.sim.running and r.sim.trigger_state == "TRIG"
        reply = []
        r.after(TRIGGER, lambda: reply.append(r.clock.wall()))
        r.tap.before = lambda c: (
            r.clock.sleep(0.014) if c == "TRIGger:A:MODe?" else None
        )
        d = await tool(r, "scope_fetch")
        assert d["trigger_wall"] == reply[0], d["trigger_wall"] - reply[0]


def test_early():
    s = replay(0.1, False, [(0, "SAV", 0), (0.1, "READY", 0), (0.5, "READY", 0)])
    assert s.ready_shown_at is None or s.ready_shown_at >= 0.5


async def test_unpublished(bench):
    # The mode put-back stays as it is (ruled); the refusal mustn't claim a
    # stop the run state didn't show.
    async with bench() as r:
        r.quiet()
        r.driver._services = replace(r.driver.services, holds_lease=lambda *_: False)
        r.tap.drop = lambda c: c == STOP and RUN in r.sent
        out = await r.client.call_tool("scope_arm", {"channels": ["CH4"]})
        assert out.is_error
        text = srv.text(out)
        assert r.sim.running and MODE in r.sent
        assert "was stopped" not in text and "still running" in text, text


async def test_cancel_after_an_unseen_power_cycle_ends_the_lost_arm(bench):
    async with bench() as r:
        await arm(r)
        r.sim.power_cycle()
        # The guard can't see the reconnect without traffic; it names the cancel.
        text = await tool(r, "scope_configure", run=True, refusal="pending arm")
        assert '{"run": false}' in text, text
        out = await r.client.call_tool("scope_configure", {"run": False})
        assert not out.is_error and r.driver.pending_arm is None
        said = srv.text(out) + str((out.structured_content or {}).get("notes"))
        assert "arm was lost" in said and "ended unsent" in said, said
        assert "was cancelled" not in said, said
        assert not r.sim.running
        assert not (await r.client.call_tool("scope_configure", {"run": True})).is_error
