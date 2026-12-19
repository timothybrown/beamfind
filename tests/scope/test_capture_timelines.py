"""Replay the bench observations at their recorded times, without a USB device.

Each history gives seconds/div, whether the final poll read stopped, and
(elapsed seconds, displayed state, count) transitions. December 12 omitted
per-poll counts. Supply an early zero throughout those histories, including
at stop, then use the separate count where one was recorded. Mode settings
are independent of display history. Replay the display under Normal.
"""

from types import SimpleNamespace

import pytest
from conftest import FakeClock

from beamfind.scope.capture import CaptureSequence, settle_count


def replay(scale, stopped, rows, *, ready=False, mode="NORM"):
    clock = FakeClock(start=0)
    ctx = SimpleNamespace(
        clock=clock.monotonic,
        check_cancelled=lambda: None,
        query=lambda command: mode,
    )
    driver = SimpleNamespace(
        services=SimpleNamespace(wall=clock.wall),
        sleep=clock.sleep,
        poll_running=lambda ctx: running,
        poll_acquisition_counter=lambda ctx: count,
        poll_trigger_state=lambda ctx: state,
    )
    seq = CaptureSequence(driver, ctx, clock.monotonic(), 5 * scale + 1.5)
    if ready:
        # Follow-up force times start at the first force after confirmed READY/0.
        clock.sleep(2)
        seq.ready_wall = clock.wall()
        seq.reset_seen = True
    start = clock.monotonic()
    for i, (elapsed, word, count) in enumerate(rows):
        clock.sleep(start + elapsed - clock.monotonic())
        running = not stopped or i < len(rows) - 1
        state = {"TRIG": "triggered", "SAV": "saved"}.get(word, word.lower())
        seq.poll()
        if seq.restarted:
            break
    return seq


def history(name, scale, stopped, rows, later=None, expected=None, *, ready=False):
    return pytest.param(scale, stopped, rows, later, expected, ready, id=name)


# fmt: off
HISTORIES = [
    # 2026-12-12, trigger_timeline
    history("line-0.001-1", 0.001, True, [(0.085, "SAV", 0), (0.953, "SAV", 0)]),
    history("line-0.001-2", 0.001, True, [(0.093, "TRIG", 0), (0.416, "ARMED", 0), (0.911, "ARMED", 0)]),
    history("line-0.1-1", 0.1, True, [(0.083, "ARMED", 0), (0.452, "TRIG", 0), (0.776, "ARMED", 0), (1.753, "TRIG", 0), (2.36, "TRIG", 0)]),
    history("line-0.1-2", 0.1, True, [(0.096, "SAV", 0), (1.033, "ARMED", 0), (1.681, "TRIG", 0), (2.265, "TRIG", 0)]),
    # counting. The first stopped Average 16 still read 15.
    history("sample-1", 0.001, True, [(0.066, "SAV", 0), (0.811, "TRIG", 0)], 1, 1),
    history("sample-2", 0.001, True, [(0.068, "TRIG", 0), (0.31, "ARMED", 0), (0.651, "ARMED", 0)], 1, 1),
    history("sample-3", 0.001, True, [(0.069, "ARMED", 0), (0.247, "TRIG", 0), (0.573, "TRIG", 0)], 1, 1),
    history("average4-1", 0.001, True, [(0.077, "TRIG", 0), (0.25, "ARMED", 0), (0.902, "TRIG", 0), (1.075, "TRIG", 0)], 4, 4),
    history("average4-2", 0.001, True, [(0.08, "TRIG", 0), (0.484, "ARMED", 0), (0.799, "TRIG", 0), (1.04, "TRIG", 0)], 4, 4),
    history("average4-3", 0.001, True, [(0.09, "TRIG", 0), (0.36, "ARMED", 0), (0.686, "TRIG", 0), (0.925, "TRIG", 0)], 4, 4),
    history("average16-1", 0.001, True, [(0.087, "TRIG", 0), (0.344, "ARMED", 0), (0.665, "TRIG", 0), (1.875, "TRIG", 0)], 15, 16),
    history("average16-2", 0.001, True, [(0.082, "TRIG", 0), (2.031, "TRIG", 0)], 16, 16),
    history("average16-3", 0.001, True, [(0.072, "TRIG", 0), (0.321, "ARMED", 0), (0.957, "TRIG", 0), (1.937, "TRIG", 0)], 16, 16),
    # single_in_auto and force. Put the fast force at the final READY reading.
    history("auto_1ms_single", 0.001, False, [(0.074, "SAV", 0), (0.714, "ARMED", 0), (1.033, "READY", 0)]),
    history("auto_40ms_single", 0.04, True, [(0.075, "AUTO", 0), (1.055, "AUTO", 0)]),
    history("normal_40ms_single", 0.04, False, [(0.067, "AUTO", 0), (0.806, "ARMED", 0), (1.118, "READY", 0)]),
    history("slow-force", 0.2, True, [(0.067, "READY", 0), (0.949, "ARMED", 0), (1.918, "TRIG", 0), (3.188, "TRIG", 0)]),
    history("fast-force", 0.001, True, [(0.061, "SAV", 0), (0.929, "ARMED", 0), (1.267, "READY", 0), (1.312, "READY", 0), (1.405, "READY", 0)]),
    # 2026-12-13, trigger_states
    history("followup-quiet-0.001-1", 0.001, False, [(0.084, "ARMED", 0), (1.301, "READY", 0)]),
    history("followup-quiet-0.001-2", 0.001, False, [(0.08, "TRIG", 1), (0.34, "ARMED", 1), (0.411, "ARMED", 0), (1.301, "READY", 0)]),
    history("followup-quiet-0.1-1", 0.1, False, [(0.085, "READY", 0), (0.231, "ARMED", 0), (1.581, "READY", 0)]),
    history("followup-quiet-0.1-2", 0.1, False, [(0.079, "SAV", 1), (0.35, "SAV", 0), (1.249, "ARMED", 0), (1.899, "READY", 0)]),
    history("followup-quiet-0.2-1", 0.2, False, [(0.093, "ARMED", 0), (2.399, "READY", 0)]),
    history("followup-quiet-0.2-2", 0.2, False, [(0.088, "SAV", 1), (0.378, "SAV", 0), (1.194, "ARMED", 0), (2.508, "READY", 0)]),
    history("followup-line-0.1-1", 0.1, True, [(0.102, "SAV", 0), (1.277, "ARMED", 0), (1.931, "TRIG", 0), (2.487, "TRIG", 1)]),
    history("followup-line-0.1-2", 0.1, True, [(0.11, "TRIG", 1), (0.465, "TRIG", 0), (1.416, "ARMED", 0), (1.745, "TRIG", 0), (2.348, "TRIG", 0)]),
    history("followup-line-0.1-3", 0.1, True, [(0.115, "SAV", 0), (0.179, "SAV", 1), (0.458, "SAV", 0), (1.391, "ARMED", 0), (1.72, "READY", 0), (2.048, "TRIG", 0), (2.376, "SAV", 0)]),
    # counter_rules, before the named operation, then the force trials
    history("nothing, read again after 2 s", 0.001, True, [(0.092, "SAV", 0), (1.485, "SAV", 1)], 1, 1),
    history("a fetch of CH1", 0.001, True, [(0.108, "SAV", 1), (0.172, "SAV", 0), (0.792, "SAV", 0)], 1, 1),
    history("the DATa settings written", 0.001, True, [(0.098, "SAV", 1), (0.17, "SAV", 0), (0.794, "SAV", 0)], 1, 1),
    history("HEADer OFF", 0.001, True, [(0.11, "SAV", 1), (0.181, "SAV", 0), (0.786, "SAV", 0)], 1, 1),
    history("trigger mode set to Auto", 0.001, True, [(0.098, "SAV", 1), (0.173, "SAV", 0), (0.806, "SAV", 0)], 1, 1),
    history("trigger slope set to falling", 0.001, True, [(0.098, "SAV", 0), (1.237, "SAV", 0)], 1, 1),
    history("CH2 turned on", 0.001, True, [(0.109, "SAV", 0), (1.23, "SAV", 0)], 1, 1),
    history("CH1 V/div doubled", 0.001, True, [(0.102, "SAV", 0), (1.016, "SAV", 0)], 1, 1),
    history("time/div doubled", 0.001, True, [(0.097, "SAV", 0), (1.342, "SAV", 0)], 1, 1),
    history("forced-sample-1", 0.001, True, [(0.058, "READY", 0), (0.145, "READY", 0)], 1, 1, ready=True),
    history("forced-sample-2", 0.001, True, [(0.06, "READY", 0), (0.14, "READY", 0)], 1, 1, ready=True),
    history("forced-average4", 0.001, True, [(0.415, "TRIG", 1), (0.88, "TRIG", 2), (1.346, "TRIG", 3), (1.802, "TRIG", 4)], 4, 4, ready=True),
    # screenshot, armed. The pre-force reading had READY/0. No later counts.
    history("armed-screen-force", 0.001, True, [(0.043, "READY", 0), (0.128, "TRIG", 0)], ready=True),
]
# fmt: on


@pytest.mark.parametrize("scale,stopped,rows,later,expected,ready", HISTORIES)
def test_bench_timeline(scale, stopped, rows, later, expected, ready):
    seq = replay(scale, stopped, rows, ready=ready)
    assert seq.reset_seen and not seq.restarted
    assert seq.running is not stopped
    assert seq.count == rows[-1][2]
    if not stopped:
        assert seq.ready_wall is not None
        assert seq.triggered_at is None
    if later is not None:
        seq.driver.poll_acquisition_counter = lambda ctx: later
        settled = settle_count(seq, expected=expected, limit_s=0)
        assert settled == (expected if later == expected else None)


@pytest.mark.parametrize("scale,t", [(0.1, 0.45), (0.001, 0.8), (1, 3)])
def test_provisional_trigger_cannot_establish_a_restart(scale, t):
    seq = replay(scale, False, [(0, "ARMED", 0), (t, "TRIG", 0), (t + 0.1, "ARMED", 0)])
    assert not seq.restarted and seq.trigger_wall is None


@pytest.mark.parametrize("state", ["ARMED", "AUTO"])
def test_later_rearm_after_visible_trigger(state):
    seq = replay(0.1, False, [(0, "ARMED", 0), (1.5, "TRIG", 0), (1.6, state, 0)])
    assert seq.restarted


def test_live_mode_is_independent_of_stale_display():
    seq = replay(
        0.001, False, [(0, "ARMED", 0), (0.2, "TRIG", 0), (0.3, "TRIG", 0)], mode="AUTO"
    )
    assert seq.restarted


def test_count_before_a_record_can_fill_is_provisional():
    seq = replay(1, False, [(0, "SAV", 0), (1.5, "ARMED", 1), (1.6, "ARMED", 0)])
    assert not seq.restarted


def test_count_after_a_record_can_fill_survives_stale_trigger_state():
    seq = replay(0.001, False, [(0, "SAV", 0), (1.6, "SAV", 1), (1.7, "SAV", 0)])
    assert seq.restarted


@pytest.mark.parametrize("state", ["SAV", "ARMED", "TRIG"])
def test_overlapping_old_state_and_count(state):
    seq = replay(0.001, False, [(0, "SAV", 0), (0.4, state, 1), (0.5, "SAV", 0)])
    assert not seq.restarted


def test_count_time_is_independent_of_trigger_reply():
    seq = replay(0.001, False, [(0, "SAV", 0)])
    seq.driver.poll_acquisition_counter = lambda ctx: 1
    seq.driver.sleep(0.4)

    def delayed_state(ctx):
        seq.driver.sleep(1.2)
        return "saved"

    seq.driver.poll_trigger_state = delayed_state
    seq.poll()
    seq.driver.poll_acquisition_counter = lambda ctx: 0
    seq.poll()
    assert not seq.restarted


def test_ready_before_the_pretrigger_fill_is_still_the_old_display():
    seq = replay(0.1, False, [(0, "ARMED", 0), (0.2, "READY", 0), (0.3, "ARMED", 0)])
    assert not seq.restarted and seq.ready_wall is None


def test_rearm_after_counted_ready_refuses_inside_the_display_window():
    seq = replay(0.1, False, [(0, "ARMED", 0), (0.6, "READY", 0), (0.7, "ARMED", 0)])
    assert seq.ready_wall is not None and seq.restarted


def test_rearm_after_trigger_following_ready_refuses_inside_the_display_window():
    seq = replay(
        0.1,
        False,
        [(0, "ARMED", 0), (0.6, "READY", 0), (0.7, "TRIG", 0), (0.8, "AUTO", 0)],
    )
    assert seq.triggered_at == 0.7 and seq.restarted


def test_held_trigger_is_dated_only_after_reset_staleness_and_fill():
    # The first TRIG is old. With 2 s before the trigger even a settled
    # display at 1.6 s is too early. A later ARMED must still refuse.
    seq = replay(
        0.4,
        False,
        [
            (0, "TRIG", 1),
            (0.4, "TRIG", 0),
            (1.6, "TRIG", 0),
            (2.1, "TRIG", 0),
            (2.2, "ARMED", 0),
        ],
    )
    assert seq.triggered_at == 2.1 and seq.restarted
