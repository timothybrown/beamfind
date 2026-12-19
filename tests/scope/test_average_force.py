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


async def test_last_attempt_spacing(bench):
    async with bench() as r:
        r.average(4)
        r.quiet()
        r.sim.time_scale = 1
        attempts = []

        def ignore_last(cmd):
            if cmd == FORCE:
                attempts.append(r.clock.now)
                return len(attempts) == 4

        r.tap.drop = ignore_last
        data = await r.call(**FORCING)
        assert data["trigger"] == "forced" and len(r.sim.acquisitions) == 4
        assert attempts[-1] - attempts[-2] >= 10.35 - 1e-6, attempts


async def test_last_count_across_poll(bench):
    from scope.test_capture import RUN, STATE

    async with bench(count_lag_s=0) as r:
        r.average(16)
        end_polls = []

        def latency(cmd):
            if cmd != STATE or RUN not in r.sent:
                return
            elapsed = r.clock.now - r.events("run")[0].t
            if 2.754 < elapsed < 2.756:
                end_polls.append((r.sim.running, r.sim.numacq))
                if len(end_polls) == 2:
                    r.clock.sleep(0.03)
                    end_polls.append((r.sim.running, r.sim.numacq))

        r.tap.after = latency
        args = {"channels": ["CH4"], "timeout_s": 1.25, "if_no_trigger": "force"}
        out = await r.client.call_tool("scope_capture", args)
        r.observer.check(args, out)
        assert end_polls == [(True, 15), (True, 15), (False, 16)]
        assert r.sim.record.complete and FORCE not in r.sent
        assert not out.is_error, out.content


@pytest.mark.parametrize("offset", [-0.001, 0, 0.001])
async def test_force_budget_boundary(bench, offset):
    # Four channels, 125000 two-byte points at 505000 bytes/s each.
    async with bench() as r:
        r.average()
        r.sim.time_scale = 1
        r.quiet()
        options = {
            "channels": ["CH1", "CH2", "CH3", "CH4"],
            "timeout_s": 56.50940594059406 + offset,
            "if_no_trigger": "force",
        }
        if offset > 0:
            message = await r.call(**options, refusal="120 s limit")
            r.unchanged()
            quoted = float(message.split("capture needs ")[1].split()[0])
            assert quoted > 120
            assert quoted == pytest.approx(120.001)
        else:
            assert (await r.call(**options))["trigger"] == "forced"


async def test_slow_retry_keeps_worker_ceiling_and_transfer_reserve(bench):
    async with bench() as r:
        r.average(4)
        r.quiet()
        r.sim.time_scale = 1
        attempts = []
        start = r.clock.now

        def drop_fourth(cmd):
            if cmd == FORCE:
                attempts.append(r.clock.now)
                if len(attempts) == 5:
                    # Average no longer waits for the count. Delay the retry
                    # itself to leave less than the transfer reserve.
                    r.clock.sleep(0.7)
                return len(attempts) == 4

        r.tap.drop = drop_fourth
        # 60 s waiting plus five attempts with a delayed retry.
        await r.call(timeout_s=60, if_no_trigger="force", refusal="time left to fetch")
        assert len(attempts) == 5 and attempts[-1] - attempts[-2] >= 10.35 - 1e-6
        assert r.clock.now - start <= 120
        assert r.sim.record.complete and WAVE not in r.sent
        r.stopped()


@pytest.mark.parametrize("count,latency", [(32, 0.022), (16, 0.028)])
async def test_first_lease_forced_average_keeps_time_for_all_four_channels(
    bench, count, latency
):
    async with bench() as r:
        r.average(count)
        r.quiet()
        r.sim.trigger_mode = "NORM"
        r.sim.press_run()
        r.clock.sleep(5)
        assert r.sim.trigger_state == "READY"

        def delay(cmd):
            if cmd.endswith("?") and cmd not in ("SET?", WAVE):
                r.clock.sleep(latency)

        r.tap.after = delay
        channels = ["CH1", "CH2", "CH3", "CH4"]
        data = await r.call(channels=channels, **FORCING)
        assert r.sent.count("SET?") == 1
        assert len(r.events("force")) == count
        assert data["trigger"] == "forced"
        assert data["settings"]["acquisition"]["numacq"] == count
        assert r.sent.count(WAVE) == 4 and list(data["summaries"]) == channels


@pytest.mark.parametrize("count,delay", [(128, 0.4), (256, 0.001)])
async def test_delayed_forces_fit_the_worker_budget(bench, count, delay):
    async with bench() as r:
        r.average(count)
        r.quiet()
        r.sim.time_scale = 4e-7
        r.sim.delay_time = delay
        started = r.clock.now
        data = await r.call(**FORCING)
        assert r.clock.now - started < 120
        assert len(r.events("force")) == count
        assert data["trigger"] == "forced"
        assert r.store.get(data["capture_id"]).numacq == count


async def test_delayed_forces_over_budget_refuse_before_writes(bench):
    async with bench() as r:
        r.average(128)
        r.quiet()
        r.sim.time_scale = 4e-7
        r.sim.delay_time = 0.5
        message = await r.call(**FORCING, refusal="120 s limit")
        # 127 more records, each 0.500002 s plus 0.35 s between forces.
        assert "107.95 s for forces" in message
        r.unchanged()


@pytest.mark.parametrize(
    "delay,latency", [(0.123, 0.022), (0.099, 0.020), (0.075, 0.018), (0.039, 0.015)]
)
async def test_delayed_forces_allow_for_poll_latency(bench, delay, latency):
    async with bench() as r:
        r.average(128)
        r.quiet()
        r.sim.time_scale = 4e-7
        r.sim.delay_time = delay

        def slow_query(cmd):
            if cmd.endswith("?") and cmd not in ("SET?", WAVE):
                r.clock.sleep(latency)

        r.tap.after = slow_query
        start = r.clock.now
        data = await r.call(**FORCING)
        assert r.clock.now - start < 120
        assert data["trigger"] == "forced"
        assert r.sent.count(WAVE) == 1
        forces = r.events("force")
        assert len(forces) == 128
        spacing = max(0.4, delay + 2e-6 + 0.35)
        assert forces[-1].t - forces[0].t == pytest.approx(127 * spacing)
