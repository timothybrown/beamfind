"""A capture's waits against ordinary timing: a replacement Average seen in its
fill, an edge just inside the timeout and a running READY carried into the new
Single (recheck-4)."""

from functools import partial

import pytest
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


@pytest.mark.parametrize(
    "scale,stopped,rows,later,expected,ready", test_capture_timelines.HISTORIES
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
