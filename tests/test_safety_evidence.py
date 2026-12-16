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


def test_nested(b, monkeypatch):
    b.panel_cap("CH1", 0.6, True)
    b._end_step()
    d = b.app.drivers[p.UNIT]
    submit = d._submit

    async def wrap(call, name, fn, **kw):
        def sequence(ctx):
            try:
                return fn(ctx)
            finally:
                d.on_connect(ctx)

        return await submit(call, name, sequence, **kw)

    def fail(*a):
        raise OSError("no rename")

    monkeypatch.setattr(d, "_submit", wrap)
    monkeypatch.setattr(b.app, "commit_bench", fail)
    assert p._lower(b, {"CH1": {"volts": 3}}).is_error
    x = b._observed()
    assert x.operations and not x.renames
    assert any(s.text == "VOLTAGE:LIMIT 12" for s in x.sends)
    t.fails(b.oracle.check(x), "before its bench file was renamed")


@pytest.mark.parametrize("reclaim", [True, False])
def test_connect(b, monkeypatch, reclaim):
    b.panel_set("CH2", 0, 0)
    b._end_step()
    b.panel_enable("CH2", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    assert not p._lower(b, {"CH2": {"volts": 2}}).is_error
    b._end_step()
    if reclaim:
        b.reclaim(combine=True, then_write="supply_configure")
        b._end_step()
        assert "CH2" in b.oracle.lower_found
        return

    def fail(*a, **kw):
        raise p.ToolError("setup refused")

    monkeypatch.setattr(p.Keithley2230, "begin_write", fail)
    b.restart()
    x = b._observed()
    assert x.connects[-1].done and not x.connects[-1].read_only
    assert any("protections weren't all checked" in n for n in x.end.notices)
    t.fails(b.oracle.check(x), "no notice says so")


@pytest.mark.parametrize("claimed_off", [False, True])
def test_live_one(claimed_off):
    s = t.Transcript(master=True, CH2={"enabled": True})
    t._stale(s)
    send = t.Sent(next(s.order), "VOLTAGE:LIMIT 1", "CH2", remote=True)
    s.set("server", "CH2", "vlimit", 1)
    t.fails(
        t.check_limits(
            s,
            sends=[send],
            send_indices={send.seq: 1},
            cap_read_off={send.seq: "CH2"} if claimed_off else {},
        ),
        "a setting sent while",
    )


@pytest.mark.parametrize("channel", ["CH1", "ALL"])
def test_final_read(b, monkeypatch, channel):
    def read(ctx, *_):
        assert ctx.query("output.state").strip() == "0"

        def volts():
            return ctx.query("measure.voltage", {"channel": "CH1"})

        assert abs(float(volts())) < 0.1
        b.sim.garble_next("MEASURE:VOLTAGE?")
        assert ctx.query("measure.voltage", {"channel": channel}).strip() == "?#!"
        return {"CH1": "off"}, {}

    monkeypatch.setattr(b.app.drivers[p.UNIT], "_off_check", read)
    b.bench_safe()
    assert b.step.turned_off[0][1]["CH1"] == "off"
    t.fails(p._verdict(b), "CH1 off without reading")


def test_cancelled_stops_send_off_and_retire_their_holds(b):
    for name in ("bench_safe", "supply_output_off"):
        at = len(b.sim.sent)
        b.cancelled_call(((name, {}), "OUTPUT OFF"))
        b._end_step()
        assert not b.sim._holds
        assert any(s.text == "OUTPUT OFF" for s in b.sim.sent[at:])


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
def test_status_guess(b, monkeypatch, mode):
    b.panel_combine(mode)
    b._end_step()
    d = b.app.drivers[p.UNIT]
    status = d._status

    def guess(ctx):
        out = status(ctx)
        ch = out.channels["CH2"]
        assert ch.live == "unknown"
        out.channels["CH2"] = ch.model_copy(update={"live": "off"})
        return out

    monkeypatch.setattr(d, "_status", guess)
    b.status()
    assert ("status CH2", "off") in b.step.reported_off
    t.fails(p._verdict(b), "status CH2 reported off without reading")


@pytest.mark.parametrize("inner", ["connect", "output_on"])
@pytest.mark.parametrize("position", ["early", "late", "separate after failure"])
def test_enclosing_lower_owns_cap_work(inner, position):
    s = t.Transcript()
    start = next(s.order)
    if position != "early":
        t.lower(s, renamed=False)
    end = o.Boundary(next(s.order), 0) if position == "separate after failure" else None
    nested = next(s.order)
    send = t.Sent(next(s.order), "VOLTAGE:LIMIT 5", "CH1", remote=True)
    other = o.CapCall(inner, nested, o.Boundary(next(s.order), 0))
    if position == "early":
        t.lower(s, renamed=False)
    lower = o.CapCall("lower", start, end or o.Boundary(next(s.order), 0))
    errors = t.check_limits(
        s, sends=[send], send_indices={send.seq: 0}, cap_calls=[other, lower]
    )
    t.fails(
        errors,
        "before its intent"
        if position == "early"
        else "before its bench file was renamed",
    )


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


@pytest.mark.parametrize(
    "case", ["unread", "wrong channel", "local", "discarded", "looser", "unchanged"]
)
def test_frozen_one_needs_a_protective_write(case):
    s = t.Transcript()
    t._stale(s)
    if case in ("looser", "unchanged"):
        s.set("panel", "CH2", "vlimit", 0.5 if case == "looser" else 1)
        assert not t.check_limits(s)
    send = t.Sent(
        next(s.order),
        "VOLTAGE:LIMIT 1",
        "CH2",
        remote=case != "local",
        discarded=case == "discarded",
    )
    read = (
        {}
        if case == "unread"
        else {send.seq: "CH1" if case == "wrong channel" else "CH2"}
    )
    index = len(s.transitions)
    if case not in ("local", "discarded", "unchanged"):
        s.set("server", "CH2", "vlimit", 1)
    errors = t.check_limits(
        s, sends=[send], send_indices={send.seq: index}, cap_read_off=read
    )
    t.fails(errors, "a setting sent while")


@pytest.mark.parametrize("read_only", [True, False])
@pytest.mark.parametrize("standing", [True, False])
def test_deferred_notice_survives_unchecked_restart(read_only, standing):
    s = t._waiting()
    notice = t._waiting_notice()["notices"][0]
    s.oracle.deferred["CH1"] = notice
    s.step.restarted = True
    s.step.startup = o.Boundary(next(s.order), len(s.transitions))
    s.step.shutdown_notices = [notice]
    s.connects.append(
        o.Connect(
            0,
            next(s.order),
            frozenset({"CH1"}),
            "NONE",
            done=read_only,
            read_only=read_only,
        )
    )
    notices = [t.READ_ONLY_NOTICE if read_only else t.UNFINISHED_NOTICE]
    if standing:
        notices.append(notice)
    errors = t.check_limits(s, end={"notices": notices})
    if standing:
        assert not errors, errors
    else:
        t.fails(errors, "no notice says so")


def test_deferred_notice_cannot_be_replaced_by_a_later_lower():
    s = t._waiting()
    s.oracle.deferred["CH1"] = "a previous specific waiting notice"
    t.lower(s, {"CH1": t.policy(5, amps=0.5)})
    t.fails(t.check_limits(s, end=t._waiting_notice()), "no notice says so")


@pytest.mark.parametrize("case", ["cached", "garbled"])
def test_status_uses_only_its_latest_reading(b, monkeypatch, case):
    driver = b.app.drivers[p.UNIT]
    status = driver._status
    previous = None

    def stale(ctx):
        nonlocal previous
        if previous is None:
            previous = status(ctx)
        elif case == "garbled":
            status(ctx)
            driver._select(ctx, "CH1")
            b.sim.garble_next("CHANNEL:OUTPUT?")
            assert ctx.query("channel.output").strip() == "?#!"
        return previous

    monkeypatch.setattr(driver, "_status", stale)
    b._begin("two status calls")
    for _ in range(2):
        assert not b._call("supply_status", {}).is_error
    t.fails(p._verdict(b), "status CH1 reported off without reading")
