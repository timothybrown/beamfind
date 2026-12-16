from threading import Event

import test_safety_property as p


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
