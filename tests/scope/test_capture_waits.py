"""A capture's waits against ordinary timing: a replacement Average seen in its
fill, an edge just inside the timeout and a running READY carried into the new
Single (recheck-4)."""

from functools import partial

import pytest
from conftest import WALL_START
from scope import test_capture, test_capture_timelines
from scope.test_capture import RUN, TRIGGER, WAVE

from beamfind.scope.capture import CaptureSequence
from beamfind.sim.tek_mso2000 import LINE, Signal

pytestmark = pytest.mark.anyio
bench = test_capture.bench


async def capture(r, timeout, channels=("CH4",), **options):
    args = dict(channels=list(channels), timeout_s=timeout, **options)
    out = await r.client.call_tool("scope_capture", args)
    r.observer.check(args, out)
    return out


async def test_average_replacement(bench):
    # Average 4 at 1 s/div, position 0: triggered at 7.1 s, a panel Single at
    # 8 s before the count rises, READY again at 9.4 s. The first record's
    # post-trigger fill alone is 10 s, so that READY is the replacement's.
    async with bench(trigger_position=0, fill_s=1.25) as r:
        r.average(4)
        r.sim.delay_mode = False
        r.sim.time_scale = 1
        r.sim.trigger_source = "CH1"

        def panel(cmd):
            if cmd != TRIGGER:
                return
            t = r.clock.now - r.events("run")[0].t
            if t >= 8 and len(r.events("run")) == 1:
                assert r.sim.trigger_state == "TRIG"
                r.sim.press_single()
            r.sim.signals["CH1"] = LINE if 7 <= t < 7.5 or t >= 11 else Signal()

        r.tap.after = panel
        out = await capture(r, 60, ["CH1"])
        assert out.is_error and not r.store.list() and WAVE not in r.sent
        assert "panel restart" in out.content[0].text, out.content[0].text


_HISTORY = {h.id: h for h in test_capture_timelines.HISTORIES}


@pytest.mark.parametrize(
    "scale,stopped,rows,later,expected,ready",
    [
        _HISTORY["line-0.001-1"],  # SAV through stop, no later count.
        _HISTORY["line-0.001-2"],  # TRIG to ARMED through stop, no later count.
        _HISTORY["line-0.1-1"],  # TRIG at 0.452 s, then ARMED before a fresh TRIG.
        _HISTORY["line-0.1-2"],  # SAV to ARMED, first TRIG after 1.4 s.
        _HISTORY["sample-1"],  # SAV until the stop shows TRIG, then count 1.
        _HISTORY["sample-2"],  # Stopped on ARMED at 0.651 s, later count 1.
        _HISTORY["sample-3"],  # Earliest stop at 0.573 s from RUN, showing TRIG.
        _HISTORY["average4-1"],  # TRIG to ARMED to TRIG before 1.4 s, later count 4.
        _HISTORY["average16-1"],  # Later count one short of 16.
        _HISTORY["average16-2"],  # Held TRIG past 2 s, later count 16.
        _HISTORY["average16-3"],  # ARMED between TRIGs, stop before 2 s, count 16.
        _HISTORY["auto_1ms_single"],  # SAV to ARMED to running READY at 1.033 s.
        _HISTORY["auto_40ms_single"],  # AUTO persists through stop.
        _HISTORY["normal_40ms_single"],  # Stale AUTO to ARMED to READY at 1.118 s.
        _HISTORY["slow-force"],  # READY at 0.067 s, then ARMED and TRIG.
        _HISTORY["fast-force"],  # READY spans 1.4 s through the stop at 1.405 s.
        _HISTORY["followup-quiet-0.001-1"],  # ARMED straight to READY before 1.4 s.
        _HISTORY["followup-quiet-0.001-2"],  # Old count 1 through ARMED, then reset.
        _HISTORY["followup-quiet-0.1-1"],  # Old READY, ARMED, fresh READY at 1.581 s.
        _HISTORY["followup-quiet-0.1-2"],  # Reset in SAV, running READY at 1.899 s.
        _HISTORY["followup-quiet-0.2-1"],  # ARMED straight to READY after 2 s.
        _HISTORY["followup-quiet-0.2-2"],  # Reset in SAV, latest READY at 2.508 s.
        _HISTORY["followup-line-0.1-1"],  # Count rises to 1 on the TRIG stop.
        _HISTORY["followup-line-0.1-2"],  # Reset in TRIG, ARMED just past 1.4 s.
        _HISTORY["followup-line-0.1-3"],  # Old 0 to 1 to 0 before READY and TRIG.
        _HISTORY["nothing, read again after 2 s"],  # SAV at stop, count 1 twice.
        _HISTORY["HEADer OFF"],  # SAV with old count 1, then 0 at stop, later 1.
        _HISTORY["time/div doubled"],  # SAV with 0 throughout, later count 1.
        _HISTORY["forced-sample-2"],  # READY 0.140 s after force (RUN + 2.140 s).
        _HISTORY["forced-average4"],  # Count 4 at 1.802 s after force (RUN + 3.802 s).
        _HISTORY["armed-screen-force"],  # TRIG 0.128 s after force (RUN + 2.128 s).
    ],
)
def test_bench_timeline_in_average(
    monkeypatch, scale, stopped, rows, later, expected, ready
):
    # The bench histories, Average ones among them, still pass when read as an
    # Average's, with the READY rule that applies there.
    average = partial(CaptureSequence, average=True)
    monkeypatch.setattr(test_capture_timelines, "CaptureSequence", average)
    test_capture_timelines.test_bench_timeline(
        scale, stopped, rows, later, expected, ready
    )


@pytest.mark.parametrize("timeout", [10, 60])
async def test_last_edge(bench, timeout):
    # An edge 10 ms before the timeout's cutoff, with 25 ms replies: the wait
    # reads the trigger state once more past the deadline before "no trigger".
    async with bench() as r:
        r.sim.time_scale = 1
        r.sim.trigger_source = "CH1"

        def latency(cmd):
            if cmd == RUN:
                edge = r.clock.now + 6.5 + timeout - 0.01
                r.sim.signals["CH1"] = Signal("sine", 1, 1 / edge)
            if cmd.endswith("?") and r.sim.running:
                r.clock.sleep(0.025)

        r.tap.after = latency
        out = await capture(r, timeout, ["CH1"])
        t = r.sim.record.trigger_t - r.events("run")[0].t
        assert 6.5 <= t < 6.5 + timeout
        assert not out.is_error, out.content[0].text[:90]


@pytest.mark.parametrize("fill", [1.5, 1.55])
@pytest.mark.parametrize("scale", [0.001, 0.04, 0.1, 1])
async def test_line_trigger_with_no_timeout_is_captured(bench, scale, fill):
    async with bench(fill_s=fill) as r:  # LINE is the sim's default source
        r.sim.time_scale = scale
        data = await r.call(timeout_s=0)
        assert data["trigger"] == "triggered"
        r.stopped()


@pytest.mark.parametrize(
    "fill,last",
    [
        # A fast fill keeps the deadline of the margin after the pre-trigger
        # fill: READY at 1.2 s, the wait's last read at 1.7 s.
        (1.0, 1.7),
        # A slow one: READY at 1.75 s, first read at 1.8 s, and a read just
        # after it (SHOWN_READ_S).
        (1.55, 1.825),
    ],
)
async def test_a_trigger_after_the_timeout_from_ready_refuses(bench, fill, last):
    # 40 ms/div, the delay on at 0 s, timeout 0: the source starts to trigger
    # just after the wait's last read, and the call still refuses.
    async with bench(fill_s=fill) as r:
        r.quiet()
        reads = []

        def signal(cmd):
            if cmd != TRIGGER or not r.sim.running:
                return
            reads.append(r.clock.now - r.events("run")[0].t)
            if reads[-1] >= last - 1e-9:
                r.sim.signals["CH4"] = LINE

        r.tap.after = signal
        await r.call(timeout_s=0, refusal="no trigger in 0 s")
        assert reads[-1] == pytest.approx(last)
        assert not r.sim.record.complete
        r.stopped()


async def test_a_fill_never_shown_done_refuses_by_the_end(bench):
    # ARMED past the margin waits for READY, but no longer than the margin,
    # the timeout and one record, and a second: 1.5 + 0 + 0.4 + 1 s.
    async with bench(fill_s=100) as r:
        await r.call(timeout_s=0, refusal="no trigger in 0 s")
        stop = r.sim.record.end_t - r.events("run")[0].t
        assert stop == pytest.approx(2.9)
        r.stopped()


@pytest.mark.parametrize("position", [0, 50, 100])
@pytest.mark.parametrize("timeout", [0, 10, 60])
async def test_from_running_ready(bench, timeout, position):
    # A running Normal scope waiting in READY, no signal, 22 ms replies: the
    # old READY carries into the new Single and its short ARMED is missed.
    async with bench(trigger_position=position) as r:
        r.sim.time_scale = 1
        r.sim.delay_mode = False
        r.sim.trigger_mode = "NORM"
        r.quiet()
        r.sim.press_run()
        r.clock.sleep(2 + position / 10)
        assert r.sim.trigger_state == "READY"

        def delay(cmd):
            if cmd.endswith("?") and cmd not in ("SET?", WAVE):
                r.clock.sleep(0.022)

        r.tap.after = delay
        out = await capture(r, timeout, if_no_trigger="force")
        assert not out.is_error, out.content[0].text[:90]


async def test_impossible_average(bench):
    # Sixteen 10 s records can't fit in 120 s: refused before any write.
    async with bench() as r:
        r.average(16)
        r.sim.time_scale = 1
        r.sim.delay_mode = False
        r.sim.record_length = 1_000_000
        out = await capture(r, 30, ["CH1", "CH2", "CH3", "CH4"])
        assert out.is_error and WAVE not in r.sent
        assert RUN not in r.sent, out.content[0].text[:100]
        text = out.content[0].text
        assert "150 s for the 15 records after the first" in text, text
        r.unchanged()


@pytest.mark.parametrize("fill,latency", [(1.5, 0.016), (1.25, 0)])
async def test_line_trigger_held_across_reset_gets_the_post_trigger_fill(
    bench, fill, latency
):
    from scope.test_stopped_single import tool

    async with bench(fill_s=fill) as r:
        await tool(
            r,
            "scope_configure",
            trigger={"mode": "normal", "source": "line"},
            timebase={"seconds_per_div": 2, "delay_s": 10},
            run=True,
        )
        r.clock.sleep(4)
        assert r.sim.trigger_state == "TRIG"
        states = []

        def delay(cmd):
            if cmd == TRIGGER and RUN in r.sent:
                states.append(r.sim.trigger_state)
            if cmd.endswith("?") and cmd not in ("SET?", WAVE):
                r.clock.sleep(latency)

        r.tap.after = delay
        data = await r.call()
        record = r.sim.record
        assert set(states) == {"TRIG"}
        assert record.complete and record.origin == "remote"
        assert record.end_t - record.trigger_t == pytest.approx(20)
        assert data["trigger"] == "triggered" and data["waited_s"] >= 20
        assert data["trigger_wall"] >= WALL_START + record.trigger_t
        assert data["settings"]["acquisition"]["numacq"] == 1
