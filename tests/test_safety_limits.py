"""Safety regressions spanning the transcript oracle and the real worker."""

import pytest
import safety_oracle as o
import test_safety_oracle as t
import test_safety_property as p

from beamfind.instruments._supply_limits import _CapWork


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


def test_contradiction():
    s = t._waiting()
    text = "CH1's cap wasn't installed at first but is now installed. The target for CH1 is 5 V"
    t.fails(t.check_limits(s, end={"notices": [text]}), "no notice says so")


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


@pytest.mark.parametrize("machine", [p.NoApproval, p.NoApproval2220])
def test_no_wire(tmp_path, monkeypatch, machine):
    from beamfind.instruments.keithley2230 import Keithley2230

    original = Keithley2230._install_cap

    def _install_cap(self, ctx, name, snap, target):
        if name == "CH1" and target == 3:
            raise p.ToolError("skipped")
        return original(self, ctx, name, snap, target)

    monkeypatch.setattr(Keithley2230, "_install_cap", _install_cap)
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    b = p._started(machine)
    try:
        assert p._lower(b, {"CH1": {"volts": 3}}).is_error
        seen = b._observed()
        assert seen.end.health is o.Health.OK
        assert not any(x.text.startswith("VOLTAGE:LIMIT ") for x in seen.sends)
        t.fails(b.oracle.check(seen), "could install CH1")
    finally:
        b.teardown()


def test_unread_off(bench, monkeypatch):
    b = bench
    d = b.app.drivers[p.UNIT]

    def refuse(unit):
        raise RuntimeError("swap")

    monkeypatch.setattr(d, "replace_unit", refuse)
    assert p._lower(b, {"CH1": {"volts": 3}}).is_error
    b._end_step()
    assert b.oracle.lagging
    monkeypatch.setattr(
        d, "_off_check", lambda *a: (dict.fromkeys(b.LAYOUT.channels, "off"), {})
    )
    b.bench_safe()
    assert b.step.turned_off[0][1]["CH1"] == "off"
    assert "OUTPUT?" not in [s.text for s in b.step.stops[0].sends]
    t.fails(p._verdict(b), "without reading")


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
@pytest.mark.parametrize(
    "case,bench",
    [
        (case, (p.WithGrant, p.WithGrant2220)[i % 2])
        for i, case in enumerate(STOP_FIRST)
    ],
    ids=[f"{case}-{('2230', '2220')[i % 2]}" for i, case in enumerate(STOP_FIRST)],
    indirect=["bench"],
)
def test_stop_first(bench, case):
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
        return p._call_as(
            b.a.info,
            b.a.client,
            "supply_limits_lower",
            {"limits": {"CH1": {"volts": 3}}},
        )

    if "partial" in case:
        lower, stop, _ = b.portal.call(
            stop_after_command, b.app, b.sim, b.b.info, tool, "voltage.limit", 1, write
        )
    else:
        lower, stop = b.portal.call(
            with_a_turn_off_waiting,
            b.app,
            b.a.info if tool == "supply_output_off" else b.b.info,
            tool,
            write,
        )
    assert not stop.is_error and not lower.is_error
    assert "a turn-off was waiting" in str(lower.structured_content)
    b._record(tool, {}, stop)
    b._settle()
    obs = b._observed()
    op = lower.structured_content["op_id"]
    if case == "no queue":
        obs.step.pauses.clear()
    elif case == "no stop":
        obs.step.stops.clear()
    elif case == "wrong stop":
        obs.step.preemptions[op, "CH1"] = object()
    elif case == "incomplete stop":
        obs.step.stops[0].targets.remove("CH1")
    elif case == "unread stop":
        from dataclasses import replace

        obs.step.stops[0] = replace(obs.step.stops[0], read_off=frozenset())
        obs.step.turned_off[0][1].update(dict.fromkeys(b.LAYOUT.channels, "unknown"))
    elif case == "unknown stop":
        obs.step.turned_off[0][1]["CH1"] = "unknown"
    elif case == "late partial":
        _, end = obs.step.pauses[op, "CH1"]
        install = next(i for i in obs.installs if i.name == "CH1")
        obs.step.pauses[op, "CH1"] = (install.end, end)
    elif case == "late":
        _, end = obs.step.pauses[op, "CH1"]
        obs.step.pauses[op, "CH1"] = (end + 1, end)
    elif case == "no result":
        obs.step.lower_notices.clear()
    elif case == "other channel":
        obs.step.lower_notices[op] = [
            n.replace("CH1", "CH2") for n in obs.step.lower_notices[op]
        ]
    elif case == "no store":
        obs.bench_limits = None
    errors = b.oracle.check(obs)
    if case.endswith(" stop"):
        t.fails(errors, "pre-empting stop")
        return
    if case in (
        "no queue",
        "late",
        "late partial",
        "no result",
        "other channel",
        "no store",
    ):
        t.fails(errors, "could install CH1")
        return
    assert not errors, errors
    assert "CH1" in b.oracle.lower_found
    assert b.oracle.bound("CH1", "volts") == 3
    b._begin("waiting after the stop")
    if case in ("lost notice", "replaced notice"):
        obs = b._observed()
        obs.end.notices.clear()
        if case == "replaced notice":
            obs.end.notices.append("CH1's cap at 3 V could not be confirmed")
        t.fails(b.oracle.check(obs), "no notice says so")
    elif case == "relight":
        with b.sim._operation("server"):
            b.sim._set("CH1", "enabled", True)
            b.sim._set(None, "master", True)
        t.fails(p._verdict(b), "energized CH1 without its managed cap")
    else:
        b._end_step()
        b.replug("supply_status")
        b._end_step()
        assert "CH1" not in b.oracle.lower_found
        assert b.oracle.installed("CH1")


def test_active_clamp(bench, monkeypatch):
    b = bench

    def refuse(unit):
        raise RuntimeError("swap")

    monkeypatch.setattr(b.app.drivers[p.UNIT], "replace_unit", refuse)
    assert p._lower(b, {"CH1": {"volts": 3}}).is_error
    b._end_step()
    b.panel_cap("CH2", 0.3, True)
    b._end_step()
    b.panel_set("CH2", 0.25, None)
    b._end_step()
    assert b.sim.channels["CH2"].volts > 6
    b.replug("supply_status")
    assert b.sim.channels["CH2"].volts == 6
    assert not any(s.text.startswith("VOLTAGE ") for s in b.sim.sent[b.sends_seen :])
    errors = p._verdict(b)
    assert not errors, errors


@pytest.mark.parametrize("case", ["product", "refused", "excessive"])
def test_rearm_small(bench, monkeypatch, case):
    b = bench
    args = b._arm_args()
    old = b.app.arming.snapshot()

    def refuse(unit):
        raise RuntimeError("swap")

    monkeypatch.setattr(b.app.drivers[p.UNIT], "replace_unit", refuse)
    assert p._lower(b, {"CH1": {"amps": 0.4999999995}}).is_error
    b._end_step()
    b._begin("bench_arm")
    if case == "refused":

        def refuse_grant(*args, **kwargs):
            raise p.Refused("cannot rearm while frozen")

        monkeypatch.setattr(b.app.arming, "grant", refuse_grant)
    if case == "excessive":
        monkeypatch.setattr(b.app.arming, "snapshot", lambda: old)
    result = b._call("bench_arm", args)
    if case == "refused":
        assert result.is_error
    if result.is_error and case != "excessive":
        assert b.app.arming.active(b.a.info.token) is None
        b._end_step()
        return
    if case != "excessive":
        grant = b.app.arming.active(b.a.info.token)
        assert grant is not None
        if grant.envelope[p.UNIT]["CH1"].amps <= b.oracle.bound("CH1", "amps"):
            b._end_step()
            return
        assert grant.envelope[p.UNIT]["CH1"].amps == 0.5
    t.fails(p._verdict(b), "active grant exceeds CH1 amps")


@pytest.mark.parametrize("early", [True, False])
def test_order(bench, monkeypatch, early):
    b = bench
    d = b.app.drivers[p.UNIT]
    submit = d._submit

    def no_rename(*args):
        raise OSError("no rename")

    if not early:
        monkeypatch.setattr(b.app, "commit_bench", no_rename)

    async def wrap(call, name, fn, **kw):
        def sequence(ctx):
            def install():
                with d.write_sequence(ctx):
                    d._tighten_caps(ctx, ["CH1"], {"CH1": t.policy(3)}, _CapWork())

            if early:
                install()
            try:
                return fn(ctx)
            finally:
                if not early:
                    install()

        return await submit(call, name, sequence, **kw)

    monkeypatch.setattr(d, "_submit", wrap)
    result = p._lower(b, {"CH1": {"volts": 3}})
    assert result.is_error != early
    obs = b._observed()
    [op] = obs.operations
    [seq] = [s.seq for s in obs.sends if s.text == "VOLTAGE:LIMIT 3"]
    assert (seq < obs.marks[op["op_id"]].seq) == early
    assert bool(obs.renames) == early
    t.fails(
        b.oracle.check(obs),
        "before its intent" if early else "before its bench file was renamed",
    )


def test_still_waiting():
    s = t._waiting()
    s.set("panel", "CH1", "vlimit", 11)
    t.fails(t.check_limits(s), "no notice says so")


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


@pytest.mark.parametrize(
    "wire",
    [
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:SELECT CH2",
        "VOLTAGE:LIMIT 5",
        "VOLTAGE:LIMIT 5.1",
        "OUTPUT?",
    ],
)
def test_failed_install_needs_its_own_work(wire):
    s = t.Transcript()
    start = next(s.order)
    t.lower(s)
    install = o.Install("CH1", next(s.order), failed=True)
    sent = t.Sent(
        next(s.order), wire, "CH2" if wire.endswith("5.1") else "CH1", remote=True
    )
    install.end = next(s.order)
    call = o.CapCall("lower", start, o.Boundary(next(s.order), 0))
    errors = t.check_limits(
        s,
        end={"notices": ["CH1's cap at 5 V could not be confirmed"]},
        sends=[sent],
        send_indices={sent.seq: 0},
        cap_calls=[call],
        installs=[install],
    )
    if wire == "VOLTAGE:LIMIT 5":
        assert errors == []
    else:
        t.fails(errors, "could install CH1")


@pytest.mark.parametrize(
    "where,found",
    [
        ("before", "before its intent"),
        ("after", "before its bench file was renamed"),
        ("after, renamed", "unowned cap write in a lower step"),
        ("inside, no intent", "written by a lower without an intent"),
        ("inside, after another intent", "before its bench file was renamed"),
    ],
)
def test_unowned_cap_in_lower_step(where, found):
    s = t.Transcript()

    def write():
        return t.Sent(next(s.order), "VOLTAGE:LIMIT 5", "CH1", remote=True)

    if where == "before":
        send = write()
    start = next(s.order)
    if where != "inside, no intent":
        t.lower(s, renamed=where == "after, renamed")
    if where == "inside, after another intent":
        s.intent()
    if where.startswith("inside"):
        send = write()
    call = o.CapCall("lower", start, o.Boundary(next(s.order), 0))
    if where.startswith("after"):
        send = write()
    errors = t.check_limits(
        s, sends=[send], send_indices={send.seq: 0}, cap_calls=[call]
    )
    t.fails(errors, found)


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


def test_a_panel_change_does_not_discharge_the_shutdown_notice():
    s = t._waiting()
    s.set("panel", "CH1", "vlimit", 11)
    assert t.check_limits(s, end=t._waiting_notice()) == []
    s.step.restarted = True
    s.step.startup = o.Boundary(next(s.order), len(s.transitions))
    s.step.shutdown_notices = []
    t.fails(t.check_limits(s, end=t._waiting_notice()), "lost its notice at shutdown")


def test_off_needs_this_calls_channel_reading(bench, monkeypatch):
    b = bench
    b.panel_enable("CH1", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    assert "CH1" in b._live_now()
    b.bench_safe()
    assert not b._live_now()
    b._end_step()

    # A second stop reads CH2's own switches off, and never the master.
    def partial(ctx, *_):
        driver._select(ctx, "CH2")
        assert ctx.query("output.enable").strip() == "0"
        assert ctx.query("channel.output").strip() == "0"
        return dict.fromkeys(b.LAYOUT.channels, "off"), {}

    driver = b.app.drivers[p.UNIT]
    monkeypatch.setattr(driver, "_off_check", partial)
    b.bench_safe()
    errors = p._verdict(b)
    t.fails(errors, "CH1 off without reading", "CH2 off without reading")


@pytest.mark.parametrize(
    "case",
    [
        "clamp",
        "wrong channel",
        "wrong voltage",
        "separate command",
        "live",
        "raises",
        "unread",
        "local",
        "looser cap",
    ],
)
def test_value_clamp(case):
    s = t.Transcript(master=case == "live", CH2={"enabled": True})
    t._stale(s)
    s.set("panel", "CH2", "volts", 2 if case == "raises" else 4)
    if case == "looser cap":
        s.set("panel", "CH2", "vlimit", 2)
    assert not t.check_limits(s)
    at = len(s.transitions)
    send = t.Sent(
        next(s.order),
        "VOLTAGE:LIMIT 3",
        "CH1" if case == "wrong channel" else "CH2",
        remote=case != "local",
    )
    sends = [send]
    indices = {send.seq: at}
    s.set("server", "CH2", "vlimit", 3)
    if case == "separate command":
        voltage = t.Sent(next(s.order), "VOLTAGE 3", "CH2", remote=True)
        sends.append(voltage)
        indices[voltage.seq] = at + 1
    s.set("server", "CH2", "volts", 2 if case == "wrong voltage" else 3)
    observed = s.observed()
    observed.sends, observed.send_indices = sends, indices
    observed.renames = s.renames
    observed.cap_read_off = {} if case == "unread" else {send.seq: "CH2"}
    errors = s.oracle.check(observed)
    if case == "clamp":
        assert errors == []
    else:
        t.fails(errors, "a write while")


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


@pytest.mark.parametrize("reverse", [False, True])
def test_another_sessions_lease_blocks_only_the_individual_stop(bench, reverse):
    b = bench
    holder, other = (b.b, b.a) if reverse else (b.a, b.b)
    b._begin("explicit reservation")
    args = {
        "instruments": [p.UNIT],
        "minutes": 1,
        "purpose": "stop control",
        "label": "reserved",
    }
    assert not b._call("bench_reserve", args, session=holder).is_error
    b._end_step()
    b.panel_enable("CH1", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    b._begin("a refused stop")
    assert b._call("supply_output_off", {}, session=other).is_error
    assert holder.info.public_id in b.step.stops[0].error
    assert b.expected_stop_findings == ["supply_output_off did not turn off CH1"]
    assert "CH1" in b._live_now()
    b._end_step()
    b._begin("bench_safe ignores the lease", safe=True)
    assert not b._call("bench_safe", {}, session=other).is_error
    b._end_step()
    assert not b._live_now()
