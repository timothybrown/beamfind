"""Successful calls and refusals across the acquisition and deadline ranges."""

import pytest
from scope import test_capture
from scope.test_capture import FORCE, WAVE
from scope.test_stopped_single import tool

from beamfind.sim.tek_mso2000 import LINE

pytestmark = pytest.mark.anyio
bench = test_capture.bench


@pytest.mark.parametrize(
    "channels,source,scale,count",
    [
        (["CH1"], "LINE", 0.001, 1),  # Fast Sample stops on the trigger poll.
        (["CH1", "CH2", "CH3", "CH4"], "CH1", 1, 1),  # Slow Sample, zero timeout.
        (["CH1"], "CH1", 0.001, 4),  # Fast Average skips READY between polls.
        (["CH1", "CH2", "CH3", "CH4"], "LINE", 0.04, 4),  # READY, 10 s timeout.
        (["CH1", "CH2", "CH3", "CH4"], "CH1", 0.1, 16),  # Sixteen records fit.
        (["CH1"], "LINE", 1, 4),  # Four records and one transfer fit after 60 s.
        (["CH1", "CH2", "CH3", "CH4"], "LINE", 1, 4),  # Four transfers exceed 120 s.
        (["CH1", "CH2", "CH3", "CH4"], "CH1", 1, 4),  # Same refusal while running.
        (["CH1"], "CH1", 1, 16),  # Records alone exceed 120 s while running.
        (["CH1", "CH2", "CH3", "CH4"], "LINE", 1, 16),  # Longest stopped request.
    ],
)
async def test_capture_control(bench, channels, source, scale, count):
    async with bench() as r:
        if count != 1:
            r.average(count)
        r.sim.trigger_source = source
        r.sim.signals["CH1"] = LINE
        r.sim.time_scale = scale
        if source == "CH1":
            await tool(r, "scope_configure", run=True)
            assert r.sim.running
        else:
            assert not r.sim.running
        if scale == 1 and (count == 16 or count == 4 and len(channels) == 4):
            # Even continuous triggers need 160 seconds for 16 full records,
            # and four records after a minute leave too little time to fetch
            # four channels: both refused before arming (recheck-4).
            await r.call(channels=channels, timeout_s=60, refusal="120 s limit")
            assert WAVE not in r.sent
            assert [cmd for cmd in r.sent if "?" not in cmd] == ["HEADer OFF"]
            assert r.sim.running is (source == "CH1")
            return
        else:
            wait = 0 if count == 1 else 60 if scale == 1 or count == 16 else 10
            data = await r.call(channels=channels, timeout_s=wait)
            assert list(data["summaries"]) == channels
            assert data["trigger"] == "triggered"
            assert data["settings"]["acquisition"]["numacq"] == count
            assert r.sim.record.complete
        assert FORCE not in r.sent
        r.stopped()


@pytest.mark.parametrize("count", [4, 16])
@pytest.mark.parametrize("scale", [0.001, 0.04, 0.1, 1])
async def test_quiet_average_control(bench, count, scale):
    async with bench() as r:
        r.average(count)
        r.sim.time_scale = scale
        r.quiet()
        if count == 16 and scale == 1:
            await r.call(**test_capture.FORCING, refusal="120 s limit")
            r.unchanged()
        else:
            assert (await r.call(**test_capture.FORCING))["trigger"] == "forced"
            assert len(r.sim.acquisitions) == count
            r.stopped()


@pytest.mark.parametrize(
    "scale,count,timeout",
    [
        (1, 4, None),
        (0.1, 16, None),
        (0.1, 64, None),
        (0.001, 512, None),
        (0.01, 16, None),
        (0.1, 16, 30),
        (0.04, 16, 0),
        (0.1, 4, 0),
        (1, 4, 0),
    ],
)
async def test_natural_average_can_outlast_the_trigger_timeout(
    bench, scale, count, timeout
):
    async with bench() as r:
        await tool(
            r,
            "scope_configure",
            acquisition={"mode": "average", "averages": count},
            timebase={"seconds_per_div": scale},
            trigger={"source": "line"},
        )
        options = {} if timeout is None else {"timeout_s": timeout}
        data = await r.call(**options)
        assert data["trigger"] == "triggered" and FORCE not in r.sent
        assert data["settings"]["acquisition"]["numacq"] == count
        assert len(r.sim.acquisitions) == count and r.sim.record.complete
        if timeout == 30:
            assert data["waited_s"] < 25
        r.stopped()


@pytest.mark.parametrize("count", [16, 32, 64])
async def test_short_timeout_average_budgets_each_rearm(bench, count, monkeypatch):
    async with bench() as r:
        r.average(count)
        r.sim.trigger_mode = "NORM"
        deadlines = []
        start = r.clock.now
        stop = r.driver.stop

        def stopping(ctx):
            deadlines.append(ctx.deadline - start)
            return stop(ctx)

        monkeypatch.setattr(r.driver, "stop", stopping)
        data = await r.call(timeout_s=0.25)
        run = r.events("run")[-1].t
        assert r.sim.acquisitions[0].trigger_t - run <= 1.505 + 0.25
        assert data["settings"]["acquisition"]["numacq"] == count
        # One 10 ms record per acquisition, including the first, plus the
        # simulator's unsettled rearm allowance between acquisitions.
        assert deadlines[0] == pytest.approx(
            5
            + 1.5
            + 0.25
            + count * 0.01
            + (count - 1) * r.sim.rearm_s
            + 3 * 250000 / 505000
            + 10
        )
