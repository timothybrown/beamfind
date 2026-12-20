"""Acquisition evidence across polls, repeated captures and panel actions."""

from contextlib import asynccontextmanager
from itertools import groupby

import pytest
import test_server as srv
from scope import test_capture
from scope.test_capture import COUNT, FORCE, RUN, TRIGGER, WAVE

from beamfind.sim.tek_mso2000 import LINE

pytestmark = pytest.mark.anyio
bench = test_capture.bench
MODE = "TRIGger:A:MODe?"


@pytest.mark.parametrize(
    "channels,average,source,timeout",
    [
        (["CH4"], False, "LINE", 0),  # Sample sees READY at the zero timeout.
        (["CH1", "CH2", "CH3", "CH4"], True, "CH4", 0),  # Average past timeout.
        (["CH1", "CH2", "CH3", "CH4"], False, "CH4", 10),  # Full Sample fetch.
        (["CH4"], True, "LINE", 60),  # Repeated Average at the maximum timeout.
    ],
)
async def test_repeated_signals(bench, channels, average, source, timeout):
    async with bench() as r:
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


@pytest.mark.parametrize("phase", ["running", "triggered"])
@pytest.mark.parametrize("reply", [b"?", b"\x00"])
async def test_unknown_mode_during_fill_refuses_without_claiming_auto(
    bench, reply, phase
):
    # Garbled at the first running mode read, or only once TRIG shows while
    # the record fills.
    async with bench(fill_s=1.45) as r:
        r.sim.time_scale = 1
        r.reply(
            MODE,
            reply,
            when=lambda: (
                RUN in r.sent
                and r.sim.running
                and (phase == "running" or r.sim.trigger_state == "TRIG")
            ),
        )
        message = await r.call(refusal="couldn't read the trigger mode")
        assert "panel" not in message and WAVE not in r.sent
        wire = [
            e.detail["text"] for e in r.events("command") if e.detail["connection"] == 0
        ]
        assert wire[-1] == MODE
        assert r.events("reauthorize")


@pytest.mark.parametrize("phase, at", [("running", "SAV"), ("triggered", "TRIG")])
async def test_post_trigger_guard(bench, phase, at):
    # Each phase garbles the mode read it means to: the running one at the
    # first poll, the triggered one only once TRIG shows (recheck-4 T21-F6).
    seen = []

    @asynccontextmanager
    async def witness(**kw):
        async with bench(**kw) as r:

            def watch(cmd):
                if cmd == MODE and r.sim.running:
                    seen.append(r.sim.trigger_state)

            r.tap.after = watch
            yield r

    await test_unknown_mode_during_fill_refuses_without_claiming_auto(
        witness, b"?", phase
    )
    assert seen[-1] == at, seen
    if phase == "triggered":
        assert "TRIG" in seen and seen[0] != "TRIG", seen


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


async def test_first_fresh_trigger_and_count_in_same_poll(bench):
    # Even for a fast Single, progress and its first count can be sampled
    # together. A later zero must invalidate this attempt.
    from beamfind.scope.capture import CaptureSequence, wait_done
    from beamfind.workers import Authority

    async with bench() as r:
        r.sim.trigger_mode = "NORM"
        history = iter([(0, "SAV"), (1, "TRIG"), (0, "TRIG")])
        count, state = next(history)

        def replies(cmd):
            nonlocal count, state
            if cmd == TRIGGER:
                value = state
                count, state = next(history, (0, "TRIG"))
            elif cmd == COUNT:
                value = str(count)
            elif cmd == test_capture.STATE:
                value = "1"
            else:
                return
            return lambda _: (value + "\n").encode()

        r.tap.rewrite = replies

        def poll(ctx):
            seq = CaptureSequence(r.driver, ctx, ctx.clock())
            return wait_done(seq, deadline=ctx.clock() + 0.3, ready=None)

        result = await r.worker.submit(
            poll,
            label="test",
            authority=Authority(r.session.token, r.session.label, "none"),
            writes=False,
            deadline_s=2,
        )
        assert [row[2:] for row in result.timeline] == [
            ("0", "saved"),
            ("1", "triggered"),
            ("0", "triggered"),
        ]
        assert result.reset_seen and result.restarted and not result.done


@pytest.mark.parametrize("state", ["ARMED", "AUTO"])
async def test_rearm_evidence_on_completion_poll(bench, state):
    # Completion and trigger state are independent replies in one poll.
    async with bench(fill_s=1.45) as r:
        r.sim.time_scale = 1
        r.reply(
            TRIGGER, state.encode(), when=lambda: RUN in r.sent and not r.sim.running
        )
        await r.call(refusal="panel")
        assert WAVE not in r.sent
        r.stopped()


@pytest.mark.parametrize("early", [True, False])
async def test_old_count(bench, early):
    from scope.test_stopped_single import tool

    async with bench(stale_s=0.3 if early else 1.4) as r:
        await tool(r, "scope_configure", run=True)
        r.clock.sleep(1.2)
        assert r.sim.record.complete and r.sim.numacq == 0
        seen = []

        def watch(cmd):
            if cmd == TRIGGER and RUN in r.sent:
                t = r.clock.now - r.events("run")[-1].t
                seen.append((round(t, 2), r.sim.numacq, r.sim.trigger_state))
                if not early and 0.39 < t < 0.41:
                    r.clock.sleep(0.11)

        r.tap.after = watch
        args = {"channels": ["CH4"]}
        out = await r.client.call_tool("scope_capture", args)
        r.observer.check(args, out)
        assert not out.is_error, seen


async def test_ordinary_line_history(bench):
    async with bench() as r:
        r.sim.time_scale = 0.1

        def replay(cmd):
            if cmd == TRIGGER and RUN in r.sent:
                t = r.clock.now - r.events("run")[-1].t
                if t < 1.753:
                    return lambda _: b"TRIG\n" if 0.452 <= t < 0.776 else b"ARMED\n"

        r.tap.rewrite = replay
        assert (await r.call())["trigger"] == "triggered"
