"""Acquisition evidence across polls, repeated captures and panel actions."""

from itertools import groupby

import pytest
import test_server as srv
from scope import test_capture
from scope.test_capture import COUNT, FORCE, RUN, TRIGGER, WAVE

from beamfind.sim.tek_mso2000 import LINE

pytestmark = pytest.mark.anyio
bench = test_capture.bench
MODE = "TRIGger:A:MODe?"


@pytest.mark.parametrize("channels", [["CH4"], ["CH1", "CH2", "CH3", "CH4"]])
@pytest.mark.parametrize("average", [False, True])
@pytest.mark.parametrize("source", ["LINE", "CH4"])
@pytest.mark.parametrize("timeout", [0, 10, 60])
async def test_repeated_signals(bench, channels, average, source, timeout):
    async with bench(fill_s=1.45) as r:
        if average:
            r.average()
        r.sim.time_scale = 0.001
        r.sim.trigger_source = source
        r.sim.signals["CH4"] = LINE
        ids = []
        for _ in range(2):
            data = await r.call(channels=channels, timeout_s=timeout)
            assert data["trigger"] == "triggered"
            assert FORCE not in r.sent and r.sim.record.complete
            assert list(data["summaries"]) == channels
            ids.append(data["capture_id"])
            r.stopped()
        assert ids[0] != ids[1]


@pytest.mark.parametrize("action", ["single", "auto", "mode"])
async def test_visible_restart(bench, action):
    async with bench(fill_s=1.45) as r:
        r.sim.time_scale = 1
        seen = []

        def observe(cmd):
            if cmd != TRIGGER:
                return
            t = r.clock.now - r.events("run")[0].t
            state = r.sim.trigger_state
            if not seen or seen[-1] != state:
                seen.append(state)
            if len(r.events("run")) == 1 and t >= 8:
                if action == "single":
                    r.sim.press_single()
                else:
                    r.sim.turn("TRIGger:A:MODe", "AUTO")
            elif action == "auto" and state == "AUTO" and r.sim.trigger_mode == "AUTO":
                r.sim.turn("TRIGger:A:MODe", "NORM")
            elif action == "mode" and r.sim.trigger_mode == "AUTO" and t >= 8.3:
                # Only the mode query can expose this excursion during stale TRIG.
                r.sim.turn("TRIGger:A:MODe", "NORM")

        r.tap.after = observe
        args = {"channels": ["CH4"], "timeout_s": 30}
        out = await r.client.call_tool("scope_capture", args)
        r.observer.check(args, out)
        assert out.is_error and not r.store.list(), seen
        assert seen[:3] == ["SAV", "ARMED", "TRIG"]
        assert WAVE not in r.sent and FORCE not in r.sent
        assert "panel" in srv.text(out)
        r.stopped()


@pytest.mark.parametrize("state", ["ARMED", "AUTO"])
async def test_rearm_with_normal_mode_after_trigger(bench, state):
    async with bench(fill_s=1.45) as r:
        r.sim.time_scale = 1
        r.after(
            TRIGGER,
            lambda: r.reply(TRIGGER, state.encode()),
            when=lambda: r.sim.trigger_state == "TRIG",
        )
        await r.call(refusal="panel")
        assert WAVE not in r.sent
        r.stopped()


async def test_unknown_mode_during_fill_refuses_without_claiming_auto(bench):
    async with bench(fill_s=1.45) as r:
        r.sim.time_scale = 1
        r.reply(MODE, b"?", when=lambda: RUN in r.sent and r.sim.running)
        message = await r.call(refusal="couldn't read the trigger mode")
        assert "panel" not in message and WAVE not in r.sent
        assert not r.events("reauthorize")
        r.stopped()


async def test_live_before_capture(bench):
    async with bench() as r:
        args = {"run": True}
        out = await r.client.call_tool("scope_configure", args)
        r.observer.check(args, out, "scope_configure")
        assert not out.is_error and r.sim.running
        r.clock.sleep(1.2)
        assert r.sim.record.complete and r.sim.numacq == 0
        seen = []
        r.tap.after = lambda cmd: seen.append(r.sim.numacq) if cmd == COUNT else None
        args = {"channels": ["CH4"]}
        out = await r.client.call_tool("scope_capture", args)
        r.observer.check(args, out)
        assert not out.is_error, (seen, srv.text(out))
        assert [n for n, _ in groupby(seen)] == [0, 1, 0, 1]
        assert r.sim.record.complete and r.sim.record.origin == "remote"


async def test_followup_line_timeline(bench):
    # Third line0.1s/div run, 2026-12-13 13:30Z. Replay count and state
    # transitions at the recorded times, sampled at the worker's poll rate.
    async with bench() as r:
        r.sim.time_scale = 0.1
        seen = []

        def replay(cmd):
            if cmd not in (COUNT, TRIGGER) or RUN not in r.sent:
                return
            elapsed = r.clock.now - r.events("run")[-1].t
            if elapsed < 1.391:
                value = str(int(0.179 <= elapsed < 0.458)) if cmd == COUNT else "SAV"
                seen.append((cmd, value))
                return lambda _: (value + "\n").encode()

        r.tap.rewrite = replay
        data = await r.call()
        assert [n for n, _ in groupby(v for c, v in seen if c == COUNT)] == [
            "0",
            "1",
            "0",
        ]
        assert data["trigger"] == "triggered"
        r.stopped()


async def test_own_count_then_zero_refuses_even_without_armed(bench):
    async with bench(count_lag_s=0.01) as r:
        r.average(16)
        r.after(COUNT, lambda: r.reply(COUNT, b"0"), when=lambda: r.sim.numacq > 0)
        await r.call(refusal="can't tell this record is new")
        assert WAVE not in r.sent and FORCE not in r.sent
        assert r.sim.running is False
