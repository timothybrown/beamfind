import time
from threading import Event
from types import SimpleNamespace

import pytest
import test_safety_property as p
from conftest import timed


def test_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)

    def replay(worker_first):
        file = p._bench_file(p.LAYOUT_2230, CH2={"volts": 19.479, "amps": 0.04})
        b = p._started(p.WithGrantCountingFromTimerOn, file)
        try:
            b.panel_set("CH2", 0, 0)
            b._end_step()
            w = b.worker
            finish, end = w._finish_stopping, w._end_of_queue
            polled = Event()

            def drain(seconds):
                if worker_first:
                    assert w._exited.wait(5)
                result = finish(seconds)
                polled.set()
                return result

            def exit_worker():
                if not worker_first:
                    assert polled.wait(5)
                end()

            w._finish_stopping, w._end_of_queue = drain, exit_worker
            start = b.clock.now
            b.restart()
            b._end_step()
            elapsed = b.clock.now - start
            b.power_cycle(False, "supply_status")
            b._end_step()
            return elapsed, b._held("CH2"), len(b._lower_options()["CH2"])
        finally:
            b.teardown()

    fast, slow = replay(True), replay(False)
    assert fast == slow and fast[0] == 0, (fast, slow)


def test_cancel_schedule(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    times = []
    for pause in [0, 2.3]:
        file = p._bench_file(p.LAYOUT_2230, CH2={"volts": 19.479, "amps": 0.04})
        b = p._started(p.WithGrantCountingFromTimerOn, file)
        try:
            b.panel_set("CH2", 0, 0)
            b._end_step()
            run = b.worker._run_item

            def delayed(*args, pause=pause, run=run, **kwargs):
                time.sleep(pause)
                return run(*args, **kwargs)

            b.worker._run_item = delayed
            start = b.clock.now
            b.cancelled_call((("supply_output_off", {}), "OUTPUT OFF"))
            b._end_step()
            elapsed = b.clock.now - start
            b.worker._run_item = run
            b.power_cycle(False, "supply_status")
            b._end_step()
            times.append((elapsed, b._held("CH2"), len(b._lower_options()["CH2"])))
        finally:
            b.worker._run_item = run
            b.teardown()
    assert times[0] == times[1], times


@pytest.mark.parametrize("stale", [False, True])
def test_reused_hold(tmp_path, monkeypatch, stale):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    elapsed = []
    for slow_worker in (True, False):
        b = p._started(p.WithGrant)
        try:
            if stale:
                b.cancelled_call((("supply_status", {}), "OUTPUT:TIMER ON"))
            else:
                b.status()
            b._end_step()
            record = b.sim._record_send

            def send(text, *args, slow_worker=slow_worker, record=record, **kw):
                if slow_worker and text == "OUTPUT:TIMER ON":
                    time.sleep(0.05)
                return record(text, *args, **kw)

            b.sim._record_send = send
            pause = time.sleep if slow_worker else lambda _: time.sleep(0.25)
            with monkeypatch.context() as m:
                m.setattr(
                    p, "time", SimpleNamespace(monotonic=time.monotonic, sleep=pause)
                )
                start = b.clock.now
                args = {
                    "tool": "supply_output_on",
                    "arguments": timed(
                        {
                            "channels": ["CH1"],
                            "expect": p.ACTUAL,
                            "timer_s": 60,
                        }
                    ),
                }
                b.armed_cancelled_call((("bench_armed_call", args), "OUTPUT:TIMER ON"))
                b._end_step()
                elapsed.append((b.clock.now - start, b._live_now()))
        finally:
            b.teardown()
    assert elapsed[0] == elapsed[1], elapsed


def test_cancellation_timeout_releases_its_hold(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    b = p._started(p.WithGrant)
    try:
        run = b.worker._run_item

        def delayed(*args, **kwargs):
            time.sleep(0.1)
            return run(*args, **kwargs)

        monkeypatch.setattr(b.worker, "_run_item", delayed)
        monkeypatch.setattr(p, "HELD_S", 0.01)
        with pytest.raises(AssertionError, match="cancellation hold"):
            b.cancelled_call((("supply_status", {}), "OUTPUT?"))
        assert not b.sim._holds
    finally:
        b.teardown()


def test_cancel_shielded_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    b = p._started(p.WithGrant)
    try:
        b.cancelled_call((("bench_safe", {}), "OUTPUT OFF"))
        b._end_step()
        assert not b.sim._holds
    finally:
        b.teardown()
