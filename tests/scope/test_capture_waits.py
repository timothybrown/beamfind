"""A capture's waits against ordinary timing: an edge just inside the timeout and
a running READY carried into the new Single (recheck-4)."""

import pytest
from scope import test_capture
from scope.test_capture import RUN, WAVE

from beamfind.sim.tek_mso2000 import Signal

pytestmark = pytest.mark.anyio
bench = test_capture.bench


async def capture(r, timeout, channels=("CH4",), **options):
    args = dict(channels=list(channels), timeout_s=timeout, **options)
    out = await r.client.call_tool("scope_capture", args)
    r.observer.check(args, out)
    return out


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
