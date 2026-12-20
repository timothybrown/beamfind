"""Captures with the trigger anywhere the scope allows in the record.

With the delay off, HORizontal:POSition (Prog 2-169) puts the trigger anywhere in
the record, and it isn't read. With the delay on, HORizontal:DELay:TIMe (Prog
2-168) puts the record's centre that long after the trigger. The bench has shown
the delay on at 0 and 5 s at 1 s/div (2026-12-19). The sim's trigger_position
models the delay-off case (SIM_ASSUMPTIONS, Acquisition timing)."""

import pytest
from conftest import FakeClock
from scope import test_capture
from scope import test_capture_timelines as timelines
from scope.test_capture import FORCING, TRIGGER, WAVE

from beamfind.scope.capture import CaptureSequence
from beamfind.sim.tek_mso2000 import SimMSO2000

pytestmark = pytest.mark.anyio
bench = test_capture.bench

DELAY = "HORizontal:DELay:TIMe?"
DELAY_MODE = "HORizontal:DELay:MODe?"

# At 1 s a division: (trigger position with the delay off, or None for the delay
# on; the delay; seconds of the record before the trigger).
PLACES = {
    "position 0": (0, 0.0, 0),
    "position 20": (20, 0.0, 2),
    "position 50": (50, 0.0, 5),
    "position 80": (80, 0.0, 8),
    "position 100": (100, 0.0, 10),
    "delay 3 s": (None, 3.0, 2),
    "delay -3 s": (None, -3.0, 8),
}


def place(r, name):
    position, delay, _ = PLACES[name]
    r.sim.time_scale = 1
    r.sim.delay_mode = position is None
    r.sim.delay_time = delay


@pytest.mark.parametrize("name", PLACES)
def test_the_sim_puts_the_trigger_where_the_settings_say(name):
    position, delay, pre = PLACES[name]
    clock = FakeClock()
    sim = SimMSO2000(
        clock=clock.monotonic,
        stale_s=0,
        trigger_position=50 if position is None else position,
    )
    sim.time_scale = 1
    sim.delay_mode = position is None
    sim.delay_time = delay
    sim.trigger_mode = "NORM"
    start = clock.monotonic()
    sim.press_single()
    clock.sleep(pre + sim.fill_s - 0.01)
    assert sim.trigger_state == "ARMED"
    clock.sleep(12)
    record = sim.record
    assert record.complete and not record.untriggered
    assert record.trigger_t - start == pytest.approx(pre + sim.fill_s, abs=1 / 60)
    assert record.end_t - record.trigger_t == pytest.approx(10 - pre)
    assert record.delay == pytest.approx(5 - pre)  # the centre, from the trigger


def test_the_sim_takes_only_a_position_the_scope_has():
    for position in (-1, 101):
        with pytest.raises(ValueError, match="0 to 100"):
            SimMSO2000(trigger_position=position)


@pytest.mark.parametrize("name", [name for name in PLACES if name != "position 100"])
async def test_a_single_restarted_after_its_trigger_is_refused(bench, name):
    # A panel Single pressed while the record fills after its trigger restarts it:
    # this capture's record is gone, wherever its trigger was (at position 100
    # nothing fills after it).
    position, _, pre = PLACES[name]
    options = {} if position is None else {"trigger_position": position}
    async with bench(stale_s=0.5, fill_s=1.45, **options) as r:
        place(r, name)
        pressed = []

        def panel(cmd):
            if cmd != TRIGGER or pressed:
                return
            elapsed = r.clock.now - r.events("run")[0].t
            if elapsed >= pre + 2:
                assert r.sim.trigger_state == "TRIG"
                pressed.append(elapsed)
                r.sim.press_single()

        r.tap.after = panel
        args = {"channels": ["CH4"], "timeout_s": 30}
        out = await r.client.call_tool("scope_capture", args)
        r.observer.check(args, out)
        assert pressed and len(r.events("run")) == 2
        assert out.is_error and WAVE not in r.sent and not r.store.list()


@pytest.mark.parametrize("name", PLACES)
async def test_a_line_triggered_capture_succeeds_wherever_the_trigger_is(bench, name):
    position, _, _ = PLACES[name]
    options = {} if position is None else {"trigger_position": position}
    async with bench(**options) as r:
        place(r, name)
        data = await r.call(timeout_s=0)
        assert data["trigger"] == "triggered" and r.sim.record.complete
        assert not r.sim.record.untriggered


@pytest.mark.parametrize("name", PLACES)
async def test_a_forced_average_succeeds_wherever_the_trigger_is(bench, name):
    position, _, _ = PLACES[name]
    options = {} if position is None else {"trigger_position": position}
    async with bench(**options) as r:
        r.average(4)
        place(r, name)
        r.sim.time_scale = 0.1
        r.quiet()
        data = await r.call(**FORCING)
        assert data["trigger"] == "forced" and r.sim.record.complete


ALL = ["CH1", "CH2", "CH3", "CH4"]
TOGETHER = "11.5 s pre-trigger and fill together (10 s for the record"


async def test_the_budget_counts_one_record_with_the_delay_off(bench):
    # With the delay off the trigger can be anywhere in the record (Prog 2-169),
    # but what fills before it and after it together make one record: 10 s at
    # 1 s a division. One channel fits (below); four don't.
    async with bench() as r:
        r.average(4)
        r.sim.time_scale = 1
        r.sim.delay_mode = False
        options = {**FORCING, "timeout_s": 60, "channels": ALL}
        text = await r.call(**options, refusal="120 s limit")
        assert "capture needs 123.49 s" in text
        assert f"60 s timeout + {TOGETHER}" in text
        r.unchanged()


@pytest.mark.parametrize("name", [*PLACES, "delay 0 s", "delay unread"])
async def test_a_forced_average_after_a_minute_fits_wherever_the_trigger_is(
    bench, name
):
    # 5 s + 60 s + 1.5 s + 10 s + 3 × 0.495 s + 10 s + 3 × 10.35 s = 119.035 s.
    position = PLACES.get(name, (None,))[0]
    options = {} if position is None else {"trigger_position": position}
    async with bench(**options) as r:
        r.average(4)
        if name in PLACES:
            place(r, name)
        r.sim.time_scale = 1
        if name == "delay unread":
            r.reply(DELAY_MODE, b"??")
        r.quiet()
        start = r.clock.now
        data = await r.call(timeout_s=60, if_no_trigger="force")
        assert data["trigger"] == "forced" and r.sim.record.complete
        assert r.store.get(data["capture_id"]).numacq == 4
        assert r.clock.now - start <= 119.035


@pytest.mark.parametrize(
    "name,arrives",
    [
        ("position 100", 0),  # Signal present from the start, no post-trigger fill.
        ("delay 3 s", 3),  # Signal just before READY at 3.5 s.
        ("position 20", 6),  # Trigger after READY with 8 s still to fill.
        ("position 50", 9),  # Middle of the record, just before 10 s.
        ("position 0", 11),  # Inside the timeout with all 10 s still to fill.
        ("position 0", 13),  # Too late at the same position.
        ("delay 0 s", 16),  # Within 10 s of READY at the centre.
        ("delay -3 s", 19),  # Within 10 s of READY at 9.5 s.
        ("position 100", 21),  # Past 20 s but within 10 s of the latest READY.
        ("position 80", 25),  # Beyond the wait with the delay off.
        ("delay 3 s", 35),  # No signal during the wait with the delay on.
    ],
)
async def test_a_trigger_within_the_timeout_of_ready_is_waited_for(
    bench, name, arrives
):
    # A trigger the timeout or less after the scope is ready completes wherever
    # it is in the record. None, or a later one, ends the call within its budget:
    # 5 s + 10 s + 1.5 s + 10 s + 3 × 0.275 s + 10 s.
    position, _, pre = PLACES.get(name, (None, 0.0, 5))
    options = {} if position is None else {"trigger_position": position}
    async with bench(**options) as r:
        if name in PLACES:
            place(r, name)
        r.sim.time_scale = 1
        r.quiet()
        polls = []

        def signal(cmd):
            if cmd != TRIGGER:
                return
            polls.append(r.clock.now - r.events("run")[0].t)
            if polls[-1] >= arrives:
                r.sim.signals["CH4"] = test_capture.LINE

        r.tap.after = signal
        start = r.clock.now
        args = {"channels": ["CH4"], "timeout_s": 10}
        out = await r.client.call_tool("scope_capture", args)
        r.observer.check(args, out)
        assert r.clock.now - start <= 36.5 + 3 * 125000 / 454000
        # No wait goes past the margin, the timeout and one record, and a second.
        assert max(polls) <= 1.5 + 10 + 10 + 1 + 0.2
        if arrives <= pre + r.sim.fill_s + 10 - 0.3:
            assert not out.is_error and r.sim.record.complete
        elif out.is_error:
            assert "no trigger in 10 s" in str(out.content) or (
                "didn't complete in time" in str(out.content)
            )


@pytest.mark.parametrize("arrives", [9, 21])
async def test_a_held_ready_leaves_the_wait_within_one_record(bench, arrives):
    # READY from the first poll never changes, so it counts only after 2 s and
    # the longest pre-trigger time. Until then nothing says the fill is done, so
    # a trigger is waited for until 21.5 s. One then can need up to 10 s more,
    # and the budget has one record, not two: the wait ends by 22.5 s.
    async with bench(trigger_position=0) as r:
        r.sim.delay_mode = False
        r.sim.time_scale = 1
        r.quiet()
        polls = []

        def held(cmd):
            if cmd == TRIGGER and r.sim.running and r.sim.trigger_state != "TRIG":
                return lambda _: b"READY\n"

        def signal(cmd):
            if cmd != TRIGGER:
                return
            polls.append(r.clock.now - r.events("run")[0].t)
            if polls[-1] >= arrives:
                r.sim.signals["CH4"] = test_capture.LINE

        r.tap.rewrite = held
        r.tap.after = signal
        if arrives < 10:
            assert (await r.call(timeout_s=10))["trigger"] == "triggered"
        else:
            await r.call(timeout_s=10, refusal="didn't complete in time")
            assert WAVE not in r.sent
        assert max(polls) <= 1.5 + 10 + 10 + 1 + 0.2


async def test_the_budget_follows_the_delay_as_read(bench):
    # 5 s - 3 s of the record before the trigger and 5 s + 3 s after it.
    async with bench() as r:
        r.average(16)
        r.sim.time_scale = 1
        r.sim.delay_time = 3.0
        text = await r.call(**FORCING, refusal="120 s limit")
        assert "0 s timeout + 3.5 s pre-trigger + 8 s fill" in text
        r.unchanged()


@pytest.mark.parametrize("mode", [b"1", b"??"])
async def test_an_unreadable_delay_refuses_without_changes(bench, mode):
    # The delay on or maybe on, and its time unknown: the trigger's place isn't.
    async with bench() as r:
        r.tap.rewrite = lambda cmd: (
            (lambda _: b"??\n" if cmd == DELAY else mode + b"\n")
            if cmd in (DELAY, DELAY_MODE)
            else None
        )
        await r.call(refusal="couldn't read the horizontal delay")
        r.unchanged()


async def test_an_unreadable_delay_is_ignored_with_the_delay_off(bench):
    async with bench() as r:
        r.sim.delay_mode = False
        r.reply(DELAY, b"??")
        assert (await r.call())["trigger"] == "triggered"


async def test_an_unreadable_delay_mode_allows_both(bench):
    # On at 0 s or off at any position: 10 s before the trigger at most and
    # 10 s after it, one 10 s record together.
    async with bench() as r:
        r.average(4)
        r.sim.time_scale = 1
        r.reply(DELAY_MODE, b"??")
        options = {**FORCING, "timeout_s": 60, "channels": ALL}
        text = await r.call(**options, refusal="120 s limit")
        assert f"60 s timeout + {TOGETHER}" in text
        r.unchanged()


_HISTORY = {h.id: h for h in timelines.HISTORIES}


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
def test_bench_timeline_with_the_trigger_anywhere(
    monkeypatch, scale, stopped, rows, later, expected, ready
):
    # The bench's histories read as they would with the delay off: no pre-trigger
    # fill can be relied on, and a record takes 10 divisions.
    def anywhere(driver, ctx, started, _):
        return CaptureSequence(
            driver,
            ctx,
            started,
            10 * scale + 1.5,
            earliest_s=0.0,
            shortest_record_s=10 * scale,
        )

    monkeypatch.setattr(timelines, "CaptureSequence", anywhere)
    timelines.test_bench_timeline(scale, stopped, rows, later, expected, ready)
