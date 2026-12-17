"""Captures with the trigger anywhere the scope allows in the record.

With the delay off, HORizontal:POSition (Prog 2-169) puts the trigger anywhere in
the record, and it isn't read. With the delay on, HORizontal:DELay:TIMe (Prog
2-168) puts the record's centre that long after the trigger. The bench has shown
only the delay on at 0 s, the trigger mid-record. The sim's trigger_position and
delay model the rest (SIM_ASSUMPTIONS, Acquisition timing)."""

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
    async with bench(fill_s=1.45, **options) as r:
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


async def test_the_budget_allows_the_longest_fill_with_the_delay_off(bench):
    # With the delay off the trigger can be at either end of the record: 10 s of
    # pre-trigger fill and 10 s of post-trigger fill at 1 s a division, each
    # waited for in full (Prog 2-169).
    async with bench() as r:
        r.average(4)
        r.sim.time_scale = 1
        r.sim.delay_mode = False
        text = await r.call(**{**FORCING, "timeout_s": 60}, refusal="120 s limit")
        assert "capture needs 129.04 s" in text
        assert "60 s timeout + 11.5 s pre-trigger + 10 s fill" in text
        r.unchanged()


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
    # 10 s after it.
    async with bench() as r:
        r.average(4)
        r.sim.time_scale = 1
        r.reply(DELAY_MODE, b"??")
        text = await r.call(**{**FORCING, "timeout_s": 60}, refusal="120 s limit")
        assert "60 s timeout + 11.5 s pre-trigger + 10 s fill" in text
        r.unchanged()


@pytest.mark.parametrize("scale,stopped,rows,later,expected,ready", timelines.HISTORIES)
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
