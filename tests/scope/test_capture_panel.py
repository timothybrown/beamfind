"""A panel restart or trigger-mode change while the capture waits (Design 5.3)."""

from functools import partial

import pytest
from scope import test_capture
from scope import test_capture_timelines as timelines
from scope.test_capture import TRIGGER, WAVE, Signal

from beamfind.scope.capture import CaptureSequence
from beamfind.sim.tek_mso2000 import LINE

pytestmark = pytest.mark.anyio
bench = test_capture.bench
MODE = "TRIGger:A:MODe?"


@pytest.mark.parametrize("position", [0, 50])
async def test_a_single_pressed_after_the_trigger_is_refused(bench, position):
    # At position 0 the new Single has no pre-trigger fill to show as ARMED: its
    # READY is the first sign of it once the old TRIG is no longer shown.
    async with bench(trigger_position=position, fill_s=1.25) as r:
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
            r.sim.signals["CH1"] = LINE if 7 <= t < 7.5 or t >= 10.5 else Signal()

        r.tap.after = panel
        args = {"channels": ["CH1"], "timeout_s": 10}
        out = await r.client.call_tool("scope_capture", args)
        r.observer.check(args, out)
        assert out.is_error and not r.store.list() and WAVE not in r.sent


@pytest.mark.parametrize(
    "action,scale,place",
    [
        ("single", 0.001, "p0"),  # Rearm with no pre-trigger record.
        ("auto", 0.001, "p20"),  # Mode change early in a short record.
        ("single", 0.04, "p50"),  # Rearm at the centre with delay off.
        ("auto", 0.04, "d0"),  # Mode change at the centre with delay on.
        ("single", 0.1, "d3"),  # Rearm with positive delay.
        ("auto", 0.1, "p80"),  # Mode change with most of the record before trigger.
        ("single", 1, "p100"),  # Rearm after the full 10 s pre-trigger fill.
        ("auto", 1, "d-3"),  # Negative delay puts READY past the 5 s panel wait.
    ],
)
async def test_a_panel_restart_while_ready_is_refused(bench, action, scale, place):
    async with bench(stale_s=0.5) as r:
        r.sim.time_scale = scale
        r.sim.delay_mode = place[0] == "d"
        if r.sim.delay_mode:
            r.sim.delay_time = int(place[1:]) * scale
        else:
            r.sim.trigger_position = int(place[1:])
        r.quiet()

        def panel(cmd):
            if cmd != TRIGGER:
                return
            t = r.clock.now - r.events("run")[0].t
            state = r.sim.trigger_state
            if len(r.events("run")) == 1 and state == "READY" and t >= 5:
                if action == "single":
                    r.sim.press_single()
                    r.sim.signals["CH4"] = LINE
                else:
                    r.sim.turn("TRIGger:A:MODe", "AUTO")
            elif state == "AUTO" and r.sim.trigger_mode == "AUTO":
                # Back to Normal, and a trigger to complete the panel's Single.
                r.sim.turn("TRIGger:A:MODe", "NORM")
                r.sim.signals["CH4"] = LINE

        r.tap.after = panel
        args = {"channels": ["CH4"], "timeout_s": 10}
        out = await r.client.call_tool("scope_capture", args)
        assert len(r.events("run")) >= 2
        r.observer.check(args, out)
        assert out.is_error and not r.store.list() and WAVE not in r.sent


async def test_an_unknown_mode_while_ready_quarantines(bench):
    async with bench() as r:
        r.quiet()
        r.reply(
            MODE, b"?", when=lambda: r.sim.running and r.sim.trigger_state == "READY"
        )
        message = await r.call(refusal="couldn't read the trigger mode")
        assert "panel" not in message and WAVE not in r.sent
        wire = [
            e.detail["text"] for e in r.events("command") if e.detail["connection"] == 0
        ]
        assert wire[-1] == MODE
        assert r.events("reauthorize")


TRIGGERED_THEN_READY = [(0, "ARMED", 0), (0.6, "READY", 0), (0.7, "TRIG", 0)]


@pytest.mark.parametrize(
    ("average", "t", "restarted"),
    [(False, 0.9, True), (True, 0.9, True), (True, 1.7, False)],
)
def test_ready_after_the_trigger_is_a_restart_unless_an_average_could_have_ended(
    monkeypatch, average, t, restarted
):
    # An Average shows TRIG from its first trigger to its end. Triggered after
    # 0.6 s, two 1 s records can't end before 1.6 s (recheck-4).
    monkeypatch.setattr(
        timelines, "CaptureSequence", partial(CaptureSequence, average=average)
    )
    seq = timelines.replay(0.1, False, [*TRIGGERED_THEN_READY, (t, "READY", 0)])
    assert seq.triggered_at == 0.7
    assert seq.restarted is restarted


def test_ready_once_stopped_is_not_a_restart():
    # A stopped Single's trigger state means nothing (Design 5.3).
    seq = timelines.replay(0.1, True, [*TRIGGERED_THEN_READY, (0.9, "READY", 0)])
    assert seq.triggered_at == 0.7 and not seq.restarted and not seq.running


@pytest.mark.parametrize(("t", "restarted"), [(1.3, False), (1.5, True)])
def test_auto_counts_once_the_display_window_has_passed(t, restarted):
    seq = timelines.replay(0.1, False, [(0, "ARMED", 0), (t, "AUTO", 0)])
    assert seq.restarted is restarted


def test_first_fresh_ready_bounds_the_average_after_its_trigger(monkeypatch):
    monkeypatch.setattr(
        timelines, "CaptureSequence", partial(CaptureSequence, average=True)
    )
    seq = timelines.replay(
        0.1,
        False,
        [(0, "SAV", 0), (0.6, "READY", 0), (0.7, "TRIG", 0), (1.55, "READY", 0)],
    )
    assert seq.ready_at == 0.6 and seq.triggered_at == 0.7
    assert seq.restarted
