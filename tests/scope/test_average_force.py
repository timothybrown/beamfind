"""A force request does not establish an acquisition."""

import pytest
import test_server as srv
from scope import test_capture
from scope.test_capture import FORCE, FORCING, WAVE

pytestmark = pytest.mark.anyio
bench = test_capture.bench


@pytest.mark.parametrize("scale", [0.001, 0.04, 1.0])
async def test_average_no_signal(bench, scale):
    async with bench() as r:
        r.average(4)
        r.quiet()
        r.sim.time_scale = scale
        args = {"channels": ["CH4"], **FORCING}
        out = await r.client.call_tool("scope_capture", args)
        r.observer.check(args, out)
        outcomes = [e.detail["outcome"] for e in r.events("force")]
        assert not out.is_error, (outcomes, srv.text(out))
        assert out.structured_content["trigger"] == "forced"
        assert len(outcomes) == 4 and "ignored" not in outcomes
        assert len(r.sim.acquisitions) == 4
        assert all(a.complete and a.forced for a in r.sim.acquisitions)
        assert r.store.get(out.structured_content["capture_id"]).numacq == 4
        r.stopped()


async def test_ignored_average_force_does_not_advance_count(bench):
    async with bench(force_lag_s=0.55) as r:
        r.average(4)
        r.quiet()
        data = await r.call(**FORCING)
        assert "ignored" in [e.detail["outcome"] for e in r.events("force")]
        assert r.sent.count(FORCE) > 4
        assert len(r.sim.acquisitions) == 4
        assert r.store.get(data["capture_id"]).numacq == 4
        r.stopped()


async def test_slow_average_deadline_refused_before_writes(bench):
    async with bench() as r:
        r.average(32)
        r.quiet()
        r.sim.time_scale = 1
        message = await r.call(**FORCING, refusal="120")
        assert "32 acquisitions" in message and "s for forces" in message
        assert FORCE not in r.sent and WAVE not in r.sent
        r.unchanged()


async def test_force_without_progress_stops_with_deadline_in_reserve(bench):
    async with bench(force_lag_s=1000) as r:
        r.average()
        r.quiet()
        await r.call(**FORCING, refusal="5 s")
        assert r.sent.count(FORCE) > 4 and WAVE not in r.sent
        assert r.store.list() == []
        r.stopped()
