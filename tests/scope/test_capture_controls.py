"""Successful calls and refusals across the acquisition and deadline ranges."""

import pytest
from scope import test_capture
from scope.test_capture import FORCE, WAVE
from scope.test_stopped_single import tool

from beamfind.sim.tek_mso2000 import LINE

pytestmark = pytest.mark.anyio
bench = test_capture.bench


@pytest.mark.parametrize("channels", [["CH1"], ["CH1", "CH2", "CH3", "CH4"]])
@pytest.mark.parametrize("source", ["CH1", "LINE"])
@pytest.mark.parametrize("scale", [0.001, 0.04, 0.1, 1])
@pytest.mark.parametrize("count", [1, 4, 16])
async def test_capture_control(bench, channels, source, scale, count):
    async with bench(fill_s=1.45) as r:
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
