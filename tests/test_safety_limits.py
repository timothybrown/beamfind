"""Safety regressions spanning the transcript oracle and the real worker."""

import pytest
import test_safety_property as p


@pytest.fixture(params=[p.WithGrant, p.WithGrant2220])
def bench(tmp_path, monkeypatch, request):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    b = p._started(request.param)
    try:
        yield b
    finally:
        b.teardown()


def test_drain(bench, monkeypatch):
    b = bench
    w = b.worker
    old = w.drain
    calls = []

    def drain():
        old()
        calls.append(w.draining)

    monkeypatch.setattr(w, "drain", drain)
    b.restart()
    b._end_step()
    assert calls and all(calls) and w._exited.is_set() and w._stopped
