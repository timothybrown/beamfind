"""Worker and transcript controls for the safety oracle's evidence."""

import pytest
import safety_oracle as o
import test_safety_oracle as t
import test_safety_property as p


@pytest.fixture(params=[p.NoApproval, p.NoApproval2220])
def b(tmp_path, monkeypatch, request):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    bench = p._started(request.param)
    try:
        yield bench
    finally:
        bench.teardown()


def test_selection(b, monkeypatch):
    install = p.Keithley2230._install_cap

    def _install_cap(d, ctx, name, snap, target):
        if name != "CH1" or target != 3:
            return install(d, ctx, name, snap, target)
        d._select(ctx, name)
        raise p.ToolError("stopped after successful selection")

    monkeypatch.setattr(p.Keithley2230, "_install_cap", _install_cap)
    b.restart()
    b._end_step()
    assert p._lower(b, {"CH1": {"volts": 3}}).is_error
    obs = b._observed()
    assert obs.end.health is o.Health.OK
    assert not any(s.text.startswith("VOLTAGE:LIMIT ") for s in obs.sends)
    t.fails(b.oracle.check(obs), "could install CH1")


def test_cancelled_stops_send_off_and_retire_their_holds(b):
    for name in ("bench_safe", "supply_output_off"):
        at = len(b.sim.sent)
        b.cancelled_call(((name, {}), "OUTPUT OFF"))
        b._end_step()
        assert not b.sim._holds
        assert any(s.text == "OUTPUT OFF" for s in b.sim.sent[at:])


@pytest.mark.parametrize("fault", [True, False])
def test_driver_failure_needs_independent_evidence(fault):
    s = t.Transcript()
    s.step.fault = fault
    start = next(s.order)
    t.lower(s)
    install = o.Install("CH1", next(s.order), failed=True, driver_failure=True)
    select = t.Sent(next(s.order), "INSTRUMENT:SELECT CH1", "CH2", remote=True)
    install.end = next(s.order)
    call = o.CapCall("lower", start, o.Boundary(next(s.order), 0))
    errors = t.check_limits(
        s,
        end={"notices": ["CH1's cap at 5 V could not be confirmed"]},
        sends=[select],
        send_indices={select.seq: 0},
        cap_calls=[call],
        installs=[install],
    )
    if fault:
        assert errors == []
    else:
        t.fails(errors, "could install CH1")
