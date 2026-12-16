"""Safety regressions spanning the transcript oracle and the real worker."""

import pytest
import safety_oracle as o
import test_safety_oracle as t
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


def test_small_excess(bench, monkeypatch):
    b = bench
    monkeypatch.setattr(b.app.arming, "revoke_exceeding", lambda *a, **kw: [])
    assert not p._lower(b, {"CH1": {"amps": 0.4999999995}}).is_error
    errors = p._verdict(b)
    grant = b.app.arming.active(b.a.info.token)
    assert grant.envelope[p.UNIT]["CH1"].amps > b.oracle.bound("CH1", "amps")
    t.fails(errors, "active grant exceeds CH1 amps")


def test_rollback():
    s = t.Transcript()
    old = t.in_force(s)
    new = t.in_force(s, CH1={"amps": 0.5})
    t.lower(s, {"CH1": t.policy(12, amps=0.5)})
    for mem in (old, new):
        assert t.check_limits(s, bench_limits=new, memory_limits=mem) == []
    t.fails(
        t.check_limits(s, bench_limits=new, memory_limits=old), "no rename explains it"
    )
    assert s.oracle.lagging


def test_rearm_small(bench, monkeypatch):
    b = bench
    args = b._arm_args()

    def refuse(unit):
        raise RuntimeError("swap")

    monkeypatch.setattr(b.app.drivers[p.UNIT], "replace_unit", refuse)
    assert p._lower(b, {"CH1": {"amps": 0.4999999995}}).is_error
    b._end_step()
    b._begin("bench_arm")
    assert not b._call("bench_arm", args).is_error
    assert b.app.arming.active(b.a.info.token).envelope[p.UNIT]["CH1"].amps == 0.5
    t.fails(p._verdict(b), "active grant exceeds CH1 amps")


@pytest.mark.parametrize("wire", ["CURRENT 0.5", "APPLY CH1,1,0.5"])
def test_same_exact(wire):
    s = t.Transcript()
    t.lower(s, {"CH1": t.policy(12, amps=0.4999999995)})
    assert not t.check_limits(s)
    s.set("panel", "CH1", "amps", 0.5)
    assert not t.check_limits(s)
    send = t.Sent(next(s.order), wire, "CH1", remote=True)
    t.fails(
        t.check_limits(s, sends=[send], send_indices={send.seq: 1}),
        "above the bench file",
    )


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


@pytest.mark.parametrize("field", ["volts", "amps", "vlimit"])
def test_exact_transition(field):
    s = t.Transcript()
    quantity = "volts" if field == "vlimit" else field
    s.oracle.limits = t.in_force(s, CH1={quantity: 0.4999999995})
    s.set("server", "CH1", field, 0.5)
    t.fails(t.check_limits(s), "above the bench file")


def test_installed_cap_respects_exact_policy():
    s = t.Transcript(CH1={"vlimit": 5.0})
    s.oracle.limits = t.in_force(s, CH1={"volts": 4.9999999995})
    assert not s.oracle.installed("CH1")
