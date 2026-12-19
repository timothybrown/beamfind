"""Average progress through refills and real panel restarts."""

import pytest
from scope import test_capture
from scope.test_capture import COUNT, FORCING, TRIGGER, WAVE, Signal

pytestmark = pytest.mark.anyio
bench = test_capture.bench


def average(r, scale, count, forced=False):
    r.average(count)
    r.sim.time_scale = scale
    if forced:
        r.quiet()
    else:
        r.sim.trigger_source = "CH1"
        r.sim.channels["CH1"].on = True
        r.sim.signals["CH1"] = Signal("sine", 1, 1e6)


def show_refills(r):
    # Sample a TRIG first, then ARMED during the following refills. At
    # fast timebases even the entire post-trigger fill can fit between polls.
    seen = []

    def rewrite(cmd):
        if cmd != TRIGGER or not r.sim.running:
            return
        run = r.sim._acquiring
        if run.done and run.phase == "ARMED":
            state = "ARMED" if seen else "TRIG"
            seen.append((run.done, state))
            return lambda _: state.encode() + b"\n"

    r.tap.rewrite = rewrite
    return seen


@pytest.mark.parametrize("scale,count", [(4e-7, 16), (0.001, 4), (0.04, 4), (1, 4)])
async def test_triggered_average_refills(bench, scale, count):
    async with bench() as r:
        average(r, scale, count)
        seen = show_refills(r)
        data = await r.call()
        assert any(state == "ARMED" for _, state in seen), seen
        assert data["trigger"] == "triggered"
        assert r.store.get(data["capture_id"]).numacq == count


async def test_count_five(bench):
    async with bench() as r:
        average(r, 4e-7, 16)
        seen = []

        def reply(cmd):
            if cmd == TRIGGER and r.sim.running and r.sim.numacq:
                state = "ARMED" if r.sim.numacq == 5 else "TRIG"
                seen.append((r.sim.numacq, state))
                return lambda _: state.encode() + b"\n"

        r.tap.rewrite = reply
        data = await r.call()
        assert seen[0][1] == "TRIG" and (5, "ARMED") in seen
        assert data["trigger"] == "triggered"


@pytest.mark.parametrize("scale", [0.04, 1])
async def test_forced_average_refills(bench, scale):
    async with bench() as r:
        average(r, scale, 4, forced=True)
        seen = show_refills(r)
        data = await r.call(**FORCING)
        assert (1, "ARMED") in seen
        assert data["trigger"] == "forced"
        assert len(r.events("force")) == 4


@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("at", [2, 4])
async def test_panel_single_during_or_at_end_of_average(bench, forced, at):
    async with bench() as r:
        average(r, 0.04, 4, forced)
        seen = show_refills(r)
        r.after(COUNT, r.sim.press_single, when=lambda: r.sim.numacq == at)
        await r.call(refusal="can't tell", **(FORCING if forced else {}))
        assert (1, "ARMED") in seen and r.events("run")[-1].detail["origin"] == "panel"
        assert WAVE not in r.sent and not r.store.list()


async def test_panel_single_at_first_fast_count(bench):
    async with bench(fill_s=1.45) as r:
        average(r, 4e-7, 2)
        r.after(COUNT, r.sim.press_single, when=lambda: r.sim.numacq == 1)
        await r.call(refusal="panel restart")
        assert r.events("run")[-1].detail["origin"] == "panel"
        assert WAVE not in r.sent


@pytest.mark.parametrize("setting,value", [("ACQ:MOD", "SAM"), ("ACQ:NUMAV", "8")])
async def test_setting_restarts_average_between_forces(bench, setting, value):
    async with bench() as r:
        average(r, 0.04, 4, forced=True)
        show_refills(r)
        r.after(
            TRIGGER,
            lambda: r.sim.turn(setting, value),
            when=lambda: r.sim.numacq > 0 and r.sim._acquiring.phase == "READY",
        )
        await r.call(refusal="panel restart", **FORCING)
        assert r.events("run")[-1].detail["origin"] == "panel"
        assert WAVE not in r.sent


async def test_falling_positive_count_is_a_restart(bench):
    async with bench() as r:
        average(r, 4e-7, 16)
        r.reply(COUNT, b"2", when=lambda: r.sim.numacq == 5)
        await r.call(refusal="panel restart")
        assert WAVE not in r.sent


@pytest.mark.parametrize("forced", [False, True])
async def test_first_refill_between_count_and_trigger_reads(bench, forced):
    async with bench(fill_s=1.405, force_lag_s=0.205) as r:
        average(r, 0.04, 4, forced)
        delayed = []

        def straddle(cmd):
            run = r.sim._acquiring
            if (
                cmd == COUNT
                and run
                and run.phase == "TRIG"
                and not run.done
                and 0 < run.phase_end - r.clock.now < 0.01
            ):
                delayed.append(len(r.sent) - 1)
                r.clock.sleep(0.075 if forced else 0.01)
                assert (r.sim.trigger_state, r.sim.numacq) == ("ARMED", 1)

        r.tap.after = straddle
        data = await r.call(**(FORCING if forced else {}))
        [i] = delayed
        assert r.sent[i : i + 3] == [COUNT, TRIGGER, COUNT]
        assert data["trigger"] == ("forced" if forced else "triggered")
        assert r.store.get(data["capture_id"]).numacq == 4


async def test_armed_with_confirmed_zero_after_trigger_refuses(bench):
    async with bench() as r:
        average(r, 0.1, 4)
        r.after(
            TRIGGER,
            lambda: r.reply(TRIGGER, b"ARMED"),
            when=lambda: r.sim.trigger_state == "TRIG",
        )
        await r.call(refusal="panel restart")
        i = len(r.sent) - 1 - r.sent[::-1].index(TRIGGER)
        assert r.sent[i + 1] == COUNT
        assert WAVE not in r.sent


@pytest.mark.parametrize("timeout", [0, 0.025, 0.25])
@pytest.mark.parametrize("delay", [0.001, 0.01, 0.05])
async def test_average_progress_at_ready_without_a_trigger_poll(bench, delay, timeout):
    async with bench(fill_s=1.42) as r:
        average(r, 4e-7, 16)
        r.sim.delay_time = delay
        seen = []

        def note(cmd):
            if cmd == TRIGGER and r.sim.running:
                seen.append((r.sim.trigger_state, r.sim.numacq))

        r.tap.after = note
        data = await r.call(timeout_s=timeout)
        assert ("ARMED", 0) in seen and ("READY", 1) in seen
        assert data["trigger"] == "triggered"
        assert r.store.get(data["capture_id"]).numacq == 16
