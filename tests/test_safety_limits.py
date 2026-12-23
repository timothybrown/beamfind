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


@pytest.mark.parametrize("case", ["kept through a lower", "kept in a frozen service"])
def test_small_excess(bench, monkeypatch, case):
    """A grant a hair above a limit in force is a finding."""
    b = bench
    old = b.app.arming.snapshot()
    if case == "kept through a lower":
        monkeypatch.setattr(b.app.arming, "revoke_exceeding", lambda *a, **kw: [])
        assert not p._lower(b, {"CH1": {"amps": 0.4999999995}}).is_error
    else:

        def refuse(unit):
            raise RuntimeError("swap")

        monkeypatch.setattr(b.app.drivers[p.UNIT], "replace_unit", refuse)
        assert p._lower(b, {"CH1": {"amps": 0.4999999995}}).is_error
        b._end_step()
        b._begin("a later step")
        monkeypatch.setattr(b.app.arming, "snapshot", lambda: old)
    [grant] = b.app.arming.snapshot()
    held = grant["envelope"][p.UNIT]["CH1"]["amps"]
    t.fails(p._verdict(b), "active grant exceeds CH1 amps")
    assert held > b.oracle.bound("CH1", "amps")


def test_rearm_small(bench, monkeypatch):
    """While frozen, bench_arm goes by the limits in memory. They are the old ones,
    so the grant is a hair above the bench file's."""
    b = bench
    args = b._arm_args()

    def refuse(unit):
        raise RuntimeError("swap")

    monkeypatch.setattr(b.app.drivers[p.UNIT], "replace_unit", refuse)
    assert p._lower(b, {"CH1": {"amps": 0.4999999995}}).is_error
    b._end_step()
    b._begin("bench_arm")
    assert not b._call("bench_arm", args).is_error
    grant = b.app.arming.active(b.a.info.token)
    assert grant.envelope[p.UNIT]["CH1"].amps == 0.5
    t.fails(p._verdict(b), "active grant exceeds CH1 amps")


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


@pytest.mark.parametrize("live", [False, True])
def test_absent(live):
    s = t.Transcript(master=live, CH2={"enabled": True})
    t._stale(s)
    s.step.safe = True
    s.step.stops.append(o.Stop("bench_safe", s.names, [], "absent", reachable=live))
    report = dict.fromkeys(s.names, "unknown" if live else "off")
    s.step.turned_off.append(("bench_safe", report, list(s.names)))
    t.fails(
        t.check_limits(s, end={"health": o.Health.ABSENT}),
        "did not turn off CH2" if live else "without reading",
    )


STOP_FIRST = [
    "bench_safe",
    "supply_output_off",
    "no queue",
    "no stop",
    "unread stop",
    "unknown stop",
    "wrong stop",
    "incomplete stop",
    "late",
    "no result",
    "other channel",
    "no store",
    "lost notice",
    "replaced notice",
    "relight",
    "late partial",
    "partial",
]


# Each case once, the layouts taken in turn down the list (2230 first). The
# stop and the lower touch only CH1, which neither rule treats differently by
# layout. The order puts the two partial-install cases on different layouts.
STOP_FIRST = [
    "bench_safe",
    "supply_output_off",
    "partial",
    "late partial",
    "no stop",
    "relight",
]


# Each case once, the layouts in turn. The stop and the lower touch only CH1,
# which neither rule treats differently by layout.
@pytest.mark.parametrize(
    "case,bench",
    [
        (case, (p.WithGrant, p.WithGrant2220)[i % 2])
        for i, case in enumerate(STOP_FIRST)
    ],
    indirect=["bench"],
)
def test_stop_first(bench, case):
    """A real stop pre-empts a real lower's cap, before it writes one or partway.
    The cap waits, owed, until a connect installs it."""
    from instruments.test_supply_limits_raise import (
        stop_after_command,
        with_a_turn_off_waiting,
    )

    b = bench
    tool = "supply_output_off" if case == "supply_output_off" else "bench_safe"
    if "partial" in case:
        b.panel_cap("CH1", 0.4, False)
        b._end_step()
    b._begin("lower and " + tool, safe=tool == "bench_safe")

    def write():
        args = {"limits": {"CH1": {"volts": 3}}}
        return p._call_as(b.a.info, b.a.client, "supply_limits_lower", args)

    if "partial" in case:
        lower, stop, _ = b.portal.call(
            stop_after_command, b.app, b.sim, b.b.info, tool, "voltage.limit", 1, write
        )
    else:
        by = b.a.info if tool == "supply_output_off" else b.b.info
        lower, stop = b.portal.call(with_a_turn_off_waiting, b.app, by, tool, write)
    assert not stop.is_error and not lower.is_error
    b._record(tool, {}, stop)
    b._settle()
    obs = b._observed()
    if case == "no stop":
        obs.step.stops.clear()
        t.fails(b.oracle.check(obs), "no result for the pre-empting stop")
        return
    if case == "late partial":  # queued only as the install ended
        [(key, (_, end))] = obs.step.pauses.items()
        install = next(i for i in obs.installs if i.name == "CH1")
        obs.step.pauses[key] = (install.end, end)
        t.fails(b.oracle.check(obs), "could install CH1")
        return
    assert b.oracle.check(obs) == []
    assert "CH1" in b.oracle.lower_found
    assert b.oracle.bound("CH1", "volts") == 3
    b._begin("waiting after the stop")
    if case == "relight":
        with b.sim._operation("server"):
            b.sim._set("CH1", "enabled", True)
            b.sim._set(None, "master", True)
        t.fails(p._verdict(b), "energized CH1 without its managed cap")
        return
    b._end_step()
    b.replug("supply_status")
    b._end_step()
    assert "CH1" not in b.oracle.lower_found
    assert b.oracle.installed("CH1")


def test_installed_cap_respects_exact_policy():
    s = t.Transcript(CH1={"vlimit": 5.0})
    s.oracle.limits = t.in_force(s, CH1={"volts": 4.9999999995})
    assert not s.oracle.installed("CH1")


@pytest.mark.parametrize("machine", [p.NoApproval, p.NoApproval2220])
def test_reclaim_rechecks_a_waiting_cap_after_panel_combine(
    tmp_path, monkeypatch, machine
):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    b = p._started(machine)
    try:
        b.lower_a_live_cap()
        b._end_step()
        b.reclaim(combine=True, then_write="supply_configure")
        b._end_step()
        assert "CH2" in b.oracle.lower_found
        assert b.oracle.bound("CH2", "volts") == 2
    finally:
        b.teardown()


@pytest.mark.parametrize("channel,target", [("CH1", 5), ("CH2", 5), ("CH1", 6)])
def test_recheck_after_panel_needs_the_current_target(channel, target):
    s = t._waiting()
    s.set("panel", "CH1", "vlimit", 11)
    assert t.check_limits(s, end=t._waiting_notice()) == []
    begin = next(s.order)
    s.connects.append(
        o.Connect(1, next(s.order), frozenset({"CH1"}), "NONE", done=True)
    )
    install = o.Install(channel, next(s.order), next(s.order), target=target)
    call = o.CapCall("connect", begin, o.Boundary(next(s.order), 1))
    errors = t.check_limits(
        s, end={"notices": [t.LIVE_NOTICE]}, installs=[install], cap_calls=[call]
    )
    if (channel, target) == ("CH1", 5):
        assert not errors, errors
        assert "CH1" in s.oracle.lower_found
    else:
        t.fails(errors, "no notice says so")
