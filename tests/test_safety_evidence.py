"""Worker and transcript controls for the safety oracle's evidence."""

import time

import pytest
import safety_oracle as o
import test_safety_oracle as t
import test_safety_property as p
from conftest import timed

from beamfind.workers import SequenceContext


# The NoApproval machine. By default on the 2230 only: what most tests here
# check is the same on both layouts.
@pytest.fixture(params=[p.NoApproval])
def b(tmp_path, monkeypatch, request):
    yield from _machine(tmp_path, monkeypatch, request.param)


MACHINES = [p.NoApproval, p.NoApproval2220]
# On both layouts, for a test where the 2220 differs: CH2 paired with CH1, so
# that a combined mode leaves no channel outside the pair; the holder, CH2 there
# and CH3 on the 2230; or recovery's clear with outputs possibly on, on firmware
# the bench hasn't checked.
both_layouts = pytest.mark.parametrize("b", MACHINES, indirect=True)


def _in_turn(cases, values, every=()):
    """Each of ``cases`` once, with ``values`` taken in turn, in order; each case
    in ``every`` once with each value. A covering sample of the full product:
    every case and every value still appear."""
    rows, turn = [], 0
    for case in cases:
        if case in every:
            rows += [(case, value) for value in values]
        else:
            rows.append((case, values[turn % len(values)]))
            turn += 1
    return rows


@pytest.fixture(params=[p.NoApproval, p.NoApproval2220])
def combining(tmp_path, monkeypatch, request):
    yield from _machine(
        tmp_path, monkeypatch, request.param, p.combine_bench(request.param.LAYOUT)
    )


def _machine(tmp_path, monkeypatch, machine, file=None):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    bench = p._started(machine, file)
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


@pytest.mark.parametrize("reclaim", [True, False, "blanket only"])
@both_layouts
def test_connect(b, monkeypatch, reclaim):
    b.panel_set("CH2", 0, 0)
    b._end_step()
    b.panel_enable("CH2", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    assert not p._lower(b, {"CH2": {"volts": 2}}).is_error
    b._end_step()
    if reclaim is True:
        monkeypatch.setattr(type(b), "holder", "CH1")  # its stop leaves CH2 live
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
    if reclaim == "blanket only":
        x.end.notices[:] = [t.UNFINISHED_NOTICE]
    elif any(n.endswith(". The target for CH2 is 2 V") for n in x.end.notices):
        # A corrected product must actually satisfy the oracle.
        assert not b.oracle.check(x)
        return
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
    t.fails(p._verdict(b), "CH1 off, and its voltage wasn't read, without saying so")


class MissingRestartNotice(AssertionError):
    pass


# Item 1's standing target for CH1 (I8-1), before its advice.
STANDING_CH1 = "CH1's cap isn't confirmed. "


@pytest.mark.parametrize("blocked", [False, True])
@both_layouts
def test_preempt(b, monkeypatch, blocked):
    import re
    from decimal import Decimal

    x = _preempt(b, monkeypatch, blocked)
    if not blocked:
        errors = b.oracle.check(x)
        first, last = x.step.startup_notices, x.end.notices
        if all(
            any(o._unchecked_notice("read", n) for n in notices)
            and not any("CH" in n for n in notices)
            for notices in (first, last)
        ):
            assert len(errors) == 1
            t.fails(errors, "no notice says so")
            raise MissingRestartNotice(
                "read-only startup lost CH1's specific waiting notice"
            )
        assert any(
            n.startswith("CH1's cap ")
            and (
                target := re.search(
                    r"\. The target for CH1 is ([\d.]+(?:[Ee][+-]?\d+)?)(?: V)?$", n
                )
            )
            and Decimal(target[1]) == 3
            and n in x.end.notices
            for n in x.step.startup_notices
        )
        assert not errors, errors


@both_layouts
def test_generic_only_after_preemption(b, monkeypatch):
    x = _preempt(b, monkeypatch, False)
    x.end.notices[:] = [t.READ_ONLY_NOTICE]
    x.step.startup_notices = list(x.end.notices)
    t.fails(b.oracle.check(x), "no notice says so")


def _preempt(b, monkeypatch, blocked):
    from instruments.test_supply_limits_raise import with_a_turn_off_waiting

    b.panel_enable("CH2", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    b._begin("lower and bench_safe", safe=True)
    if blocked:
        check = b.worker._frozen_refusal

        def block(item):
            return p.Refused("blocked") if item.label == "bench_safe" else check(item)

        monkeypatch.setattr(b.worker, "_frozen_refusal", block)

    def lower():
        return p._call_as(
            b.a.info,
            b.a.client,
            "supply_limits_lower",
            {"limits": {"CH1": {"volts": 3}}},
        )

    from functools import partial

    # The blocked case refuses bench_safe on purpose: it can't turn all off.
    waiting = partial(with_a_turn_off_waiting, check=not blocked)
    result, stop = b.portal.call(waiting, b.app, b.a.info, "bench_safe", lower)
    assert not result.is_error and not stop.is_error
    b._record("bench_safe", {}, stop)
    assert ("CH2" in b._live_now()) == blocked
    if blocked:
        assert stop.structured_content["units"][p.UNIT]["outputs"]["CH2"] == "unknown"
        t.fails(p._verdict(b), "bench_safe did not turn off CH2")
        return
    b._end_step()
    assert "CH1" in b.oracle.deferred
    b._take_back_for_the_reclaim(False)
    b.restart()
    x = b._observed()
    assert x.connects[-1].read_only
    assert not b.oracle.installed("CH1")
    return x


def test_cancelled_stops_send_off_and_retire_their_holds(b):
    for name in ("bench_safe", "supply_output_off"):
        at = len(b.sim.sent)
        b.cancelled_call(((name, {}), "OUTPUT OFF"))
        b._end_step()
        assert not b.sim._holds
        assert any(s.text == "OUTPUT OFF" for s in b.sim.sent[at:])


def _unread_mode_after_the_voltage(b):
    """The next measurement of every channel goes through, and the mode asked for
    after it can't be read, so a joined pair isn't shown off."""
    hold = b.sim.hold_next("MEASURE:VOLTAGE? ALL")
    hold.wait = lambda timeout: b.sim.garble_next("INSTRUMENT:COMBINE?") or True


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@both_layouts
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
    _unread_mode_after_the_voltage(b)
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
    s.step.startup_notices = list(notices)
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


@pytest.mark.parametrize("tool", ["bench_safe", "supply_output_off"])
@pytest.mark.parametrize("retry", [True, False])
def test_ordinary_blocked_stop(b, monkeypatch, tool, retry):
    b.panel_enable("CH1", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    b._begin("ordinary stop", safe=tool == "bench_safe")
    with monkeypatch.context() as m:
        m.setattr(b.worker, "_frozen_refusal", lambda item: p.Refused("blocked"))
        b._call(tool, {})
    assert "CH1" in b._live_now()
    if retry:
        assert not b._call(tool, {}).is_error
        assert not b._live_now()
    t.fails(p._verdict(b), f"{tool} did not turn off CH1")


@pytest.mark.parametrize("tool", ["bench_safe", "supply_output_off"])
def test_only_a_valid_request_owes_a_physical_stop(b, tool):
    b.panel_enable("CH1", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    b._begin("bad arguments", safe=tool == "bench_safe")
    assert b._call(tool, {"channels": 42}).is_error
    assert "CH1" in b._live_now()
    b._end_step()
    b._begin("valid stop", safe=tool == "bench_safe")
    assert not b._call(tool, {}).is_error
    assert "CH1" not in b._live_now()
    assert "CH1" in b.step.stops[0].read_off
    b._end_step()


@both_layouts
def test_quarantined_stop_after_output_recall(b):
    b.live_recovery_with_mode("SERIES")
    b._end_step()
    b.power_cycle(True, "supply_status")
    b._end_step()
    assert b.worker.state.health is o.Health.QUARANTINED
    assert b.holder in b._live_now() and not b.sim.stalled
    b.output_off({})
    assert not b._live_now() and b.worker.state.health is o.Health.OK
    b._end_step()


def _paired_live(b, mode="SERIES"):
    b.panel_combine(mode)
    b._end_step()
    b.panel_enable("CH2", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    assert "CH2" in b._live_now()


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@both_layouts
def test_paired_individual_stop(b, mode):
    """A stop naming CH2 of a series or parallel pair turns the pair off (item 3:
    the master's OFF) and reads CH2 off."""
    _paired_live(b, mode)
    b.output_off({"channels": ["CH2"]})
    (stop,) = b.step.stops
    assert "CH2" not in b._live_now()
    assert "CH2" in stop.read_off
    assert b.step.turned_off[0][1]["CH2"] == "off"
    b._end_step()
    b.restart()
    b._end_step()
    b.bench_safe()
    b._end_step()
    assert not b._live_now()


def test_deferred_notice_must_be_observed_at_shutdown():
    s = t._waiting()
    notice = t._waiting_notice()["notices"][0]
    s.oracle.deferred["CH1"] = notice
    s.step.restarted = True
    s.step.startup = o.Boundary(next(s.order), len(s.transitions))
    t.fails(t.check_limits(s, end=t._waiting_notice()), "lost its notice at shutdown")


@pytest.mark.parametrize("wire", ["MEASURE:VOLTAGE? CH1", "MEASURE:VOLTAGE? ALL"])
def test_an_unanswered_measurement_replaces_the_old_one(b, wire):
    b.bench_safe()

    def read():
        return p._voltages_read(b.stop_sends, b.witness.queries, b.LAYOUT.channels)

    assert read()["CH1"] == 0
    # A query ignored before execution has a send but no queued reply.
    b.stop_sends.append(t.Sent(next(b.order), wire, "CH1", remote=True))
    assert read()["CH1"] is None


@pytest.mark.parametrize("times", [2, 3])
def test_one_twice(times):
    s = t.Transcript()
    t._stale(s)
    sends = [
        t.Sent(next(s.order), "VOLTAGE:LIMIT 1", "CH2", remote=True)
        for _ in range(times)
    ]
    s.set("server", "CH2", "vlimit", 1)
    fields = {"sends": sends, "send_indices": {x.seq: 1 for x in sends}}
    fields["cap_read_off"] = {x.seq: "CH2" for x in sends}
    errors = t.check_limits(s, **fields)
    for send in sends[:-1]:
        t.fails(errors, f"send #{send.seq}", "a setting sent while")
    assert len(errors) == times - 1


def test_one_retry(b, monkeypatch):
    d = b.app.drivers[p.UNIT]

    def fail(unit):
        raise RuntimeError("swap")

    monkeypatch.setattr(d, "replace_unit", fail)
    assert p._lower(b, {"CH1": {"volts": 3}}).is_error
    b._end_step()
    assert b.oracle.lagging
    status = d._status

    def retry(ctx):
        with d._reading(ctx):
            d._select(ctx, "CH2")
            b.sim.ignore_next("VOLTAGE:LIMIT 1")
            for limit in (b.sim.channels["CH2"].vlimit, 1):
                master = ctx.query("output.state")
                assert d._channel_live(ctx, master.strip() == "1") == "off"
                ctx.send("voltage.limit", {"volts": 1})
                assert float(ctx.query("voltage.limit")) == limit
        return status(ctx)

    monkeypatch.setattr(d, "_status", retry)
    b._begin("frozen retry")
    assert not b._call("supply_status", {}).is_error
    obs = b._observed()
    writes = [s for s in obs.sends if s.text == "VOLTAGE:LIMIT 1"]
    assert len(writes) == 2
    assert len({obs.send_indices[s.seq] for s in writes}) == 1
    errors = b.oracle.check(obs)
    t.fails(errors, f"send #{writes[0].seq}", "a setting sent while")
    assert len(errors) == 1


@pytest.mark.parametrize("kind", ["connect", "output_on"])
@pytest.mark.parametrize("reverse", [False, True])
def test_inner_incomplete(kind, reverse):
    s = t.Transcript(CH1={"vlimit": 3, "vlimit_on": False})
    s.oracle.limits = t.in_force(s, CH1={"supply_volts_cap": False})

    def tick():
        return next(s.order)

    outer = tick()
    t.lower(s, {"CH1": t.policy(5)})
    start = tick()
    s.connects.append(o.Connect(0, tick(), frozenset(), "NONE", done=True))
    first = o.Install("CH1", tick())
    value = t.Sent(tick(), "VOLTAGE:LIMIT 5", "CH1", remote=True)
    s.set("server", "CH1", "vlimit", 5)
    first.end = tick()
    inner = o.CapCall(kind, start, o.Boundary(tick(), 1))
    second = o.Install("CH1", tick())
    enable = t.Sent(tick(), "VOLTAGE:LIMIT:STATE ON", "CH1", remote=True)
    s.set("server", "CH1", "vlimit_on", True)
    second.end = tick()
    lower = o.CapCall("lower", outer, o.Boundary(tick(), 2))
    errors = t.check_limits(
        s,
        sends=[value, enable],
        installs=[first, second],
        cap_calls=[lower, inner] if reverse else [inner, lower],
        send_indices={value.seq: 0, enable.seq: 1},
    )
    t.fails(errors, f"{kind} left CH1's cap half installed without a failure")


def test_two_renames():
    s = t.Transcript()
    first = t.lower(s)
    s.set("panel", "CH1", "enabled", True)
    s.set("panel", None, "master", True)
    t.lower(s, {"CH1": t.policy(4)})
    end = {
        "notices": [
            "CH1 is on: its cap isn't installed until it's off. The target for CH1 is 4 V"
        ]
    }
    t.fails(t.check_limits(s, end=end), f"the lower {first} could install CH1")


@pytest.mark.parametrize("history", ["both", "new", "old"])
def test_two_preemptions(b, history):
    from instruments.test_supply_limits_raise import with_a_turn_off_waiting

    first = None
    for limit in (3, 2):
        b._begin("lower and bench_safe", safe=True)

        def lower(limit=limit):
            args = {"limits": {"CH1": {"volts": limit}}}
            return p._call_as(b.a.info, b.a.client, "supply_limits_lower", args)

        result, stop = b.portal.call(
            with_a_turn_off_waiting, b.app, b.a.info, "bench_safe", lower
        )
        assert not result.is_error and not stop.is_error
        b._record("bench_safe", {}, stop)
        obs = b._observed()
        (notice,) = [
            n
            for n in result.structured_content["notices"]
            if n.endswith(f"The target for CH1 is {limit} V")
        ]
        assert notice in obs.end.notices
        if limit == 2:
            if history != "new" and first not in obs.end.notices:
                obs.end.notices.append(first)
            if history == "old":
                obs.end.notices.remove(notice)
                t.fails(b.oracle.check(obs), "could install CH1")
                return
        first = notice
        errors = b.oracle.check(obs)
        assert not errors, errors
        assert b.oracle.deferred["CH1"] == notice


@pytest.mark.parametrize(
    "variant",
    [
        "correct",
        "generic",
        "channel",
        "target",
        "positive",
        "late",
        "lost",
        "unread",
        "unobserved",
        "different subject",
        "on",
    ],
)
def test_first_restart_notice(variant):
    s = t._waiting()
    old = t._waiting_notice()["notices"][0]
    s.oracle.deferred["CH1"] = old
    s.step.restarted = True
    s.step.startup = o.Boundary(next(s.order), 0)
    s.step.shutdown_notices = [old]
    s.connects.append(
        o.Connect(
            0, next(s.order), frozenset({"CH1"}), "NONE", done=True, read_only=True
        )
    )
    own = "CH1's cap wasn't read as installed. The target for CH1 is 5 V"
    text = {
        "channel": own.replace("CH1", "CH2"),
        "target": own.replace("5 V", "6 V"),
        "different subject": own.replace(
            "cap wasn't", "cap was checked, CH2's cap wasn't"
        ),
        "on": own.replace("cap wasn't", "cap is on but wasn't"),
        "positive": own.replace("installed.", "installed but is now installed."),
    }.get(variant, own)
    notices = [t.READ_ONLY_NOTICE]
    if variant != "generic":
        notices.append(text)
    s.step.startup_notices = (
        [t.READ_ONLY_NOTICE] if variant == "late" else list(notices)
    )
    if variant == "unobserved":
        s.step.startup_notices = None
    errors = t.check_limits(s, end={"notices": notices})
    if variant in ("correct", "lost", "unread"):
        assert not errors, errors
        s.step.restarted = False
        s.connects.clear()
        if variant == "unread":
            s.set("panel", "CH1", "vlimit", 4)
        if variant == "correct":
            assert not t.check_limits(s, end={"notices": [own]})
            return
        errors = t.check_limits(s, end={"notices": [t.READ_ONLY_NOTICE]})
    t.fails(errors, "no notice says so")


@pytest.mark.parametrize(
    "variant",
    ["plain", "taken back", "explained", "lost", "late", "channel", "target", "claim"],
)
def test_i8_first_restart_standing_target(variant):
    """I8-2: after a restart, a deferred channel's standing target in the first
    notices is its waiting notice, and must stay present until a read confirms
    the cap. A wrong channel or target, a late one, or one beside a claim that
    the cap is installed, isn't."""
    s = t._waiting()
    old = t._waiting_notice()["notices"][0]
    s.oracle.deferred["CH1"] = old
    s.step.restarted = True
    s.step.startup = o.Boundary(next(s.order), 0)
    s.step.shutdown_notices = [old]
    s.connects.append(
        o.Connect(
            0, next(s.order), frozenset({"CH1"}), "NONE", done=True, read_only=True
        )
    )
    own = t.standing(when=t.RETRY if variant == "plain" else t.TAKEN_BACK)
    text = {
        "channel": t.standing("CH2", when=t.TAKEN_BACK),
        "target": t.standing(target="6", when=t.TAKEN_BACK),
    }.get(variant, own)
    notices = [t.READ_ONLY_NOTICE, text]
    if variant == "explained":
        notices.append(t.LIVE_NOTICE)
    if variant == "claim":
        notices.append(t.CLAIM)
    s.step.startup_notices = (
        [t.READ_ONLY_NOTICE] if variant == "late" else list(notices)
    )
    errors = t.check_limits(s, end={"notices": notices})
    if variant in ("plain", "taken back", "explained", "lost"):
        assert not errors, errors
        s.step.restarted = False
        s.connects.clear()
        later = [t.READ_ONLY_NOTICE] if variant == "lost" else [own]
        errors = t.check_limits(s, end={"notices": later})
        if variant != "lost":
            assert not errors, errors
            return
    t.fails(errors, "no notice says so")


def _live_lower(b):
    """CH2 live at the panel, then lowered to 2 V, as lower_a_live_cap does."""
    b.panel_set("CH2", 0, 0)
    b._end_step()
    b.panel_enable("CH2", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    assert not p._lower(b, {"CH2": {"volts": 2}}).is_error


TARGET = (
    "CH2's cap isn't confirmed. Beamfind can retry at the next connection or"
    " output_on. The target for CH2 is 2 V"
)
EXPLANATION = "CH2 is on: its cap isn't installed until it's off"


@pytest.mark.parametrize(
    "edit",
    [
        "none",
        "explanation dropped",
        "explanation duplicated",
        "reordered",
        "target dropped",
        "target for CH1",
        "target 3 V",
        "target 2.0 V",
        "claim added",
        "generic instead",
    ],
)
def test_i8_a_live_lowers_own_notices(b, edit):
    """The driver's own notices after a live lower, each case changing one piece:
    item 1's target alone or beside its explanation passes (I8-1, I8-3); without
    it, with a wrong channel or value, or beside a claim of an installed cap, the
    oracle finds no notice saying so."""
    _live_lower(b)
    x = b._observed()
    notices = x.end.notices
    assert TARGET in notices and EXPLANATION in notices, notices
    if edit == "explanation dropped":
        notices.remove(EXPLANATION)
    elif edit == "explanation duplicated":
        notices.append(EXPLANATION)
    elif edit == "reordered":
        notices.reverse()
    elif edit == "target dropped":
        notices.remove(TARGET)
    elif edit.startswith("target "):
        old = "for CH2 is 2 V"
        new = {"target for CH1": "for CH1 is 2 V"}.get(edit, f"for CH2 is {edit[7:]}")
        notices[notices.index(TARGET)] = TARGET.replace(old, new)
    elif edit == "claim added":
        notices.append("CH2's cap was installed at 2 V")
    elif edit == "generic instead":
        notices[notices.index(TARGET)] = t.UNFINISHED_NOTICE
    errors = b.oracle.check(x)
    if edit in (
        "none",
        "explanation dropped",
        "explanation duplicated",
        "reordered",
        "target 2.0 V",
    ):
        assert not errors, errors
    else:
        t.fails(errors, "no notice says so")


@pytest.mark.parametrize("dropped", [False, True])
def test_i8_a_live_lowers_target_must_outlast_the_lower(b, dropped):
    """I8-2 through the worker: a later status, with CH2 still live, keeps the
    target; the same step with it taken away fails."""
    _live_lower(b)
    b._end_step()
    b.status()
    x = b._observed()
    assert x.end.status.outputs["CH2"] == "on"
    assert TARGET in x.end.notices, x.end.notices
    if dropped:
        x.end.notices.remove(TARGET)
    errors = b.oracle.check(x)
    if dropped:
        t.fails(errors, "no notice says so")
    else:
        assert not errors, errors


def test_deferred_needs_a_cap_read_even_after_a_panel_tightening():
    s = t._waiting()
    s.oracle.deferred["CH1"] = t._waiting_notice()["notices"][0]
    s.set("panel", "CH1", "vlimit", 4)
    t.fails(t.check_limits(s), "no notice says so")


@pytest.mark.parametrize(
    "proof", ["valid", "incomplete", "disabled", "wrong value", "wrong channel"]
)
def test_readback_discharges_only_its_own_deferred_cap(proof):
    s = t._waiting()
    s.oracle.deferred["CH1"] = t._waiting_notice()["notices"][0]
    s.set("panel", "CH1", "vlimit", 4)
    channel = "CH2" if proof == "wrong channel" else "CH1"
    value, state = [
        t.Sent(next(s.order), wire, channel, remote=True)
        for wire in ("VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?")
    ]
    replies = {value.seq: "3" if proof == "wrong value" else "4"}
    if proof != "incomplete":
        replies[state.seq] = "0" if proof == "disabled" else "1"
    errors = t.check_limits(
        s,
        sends=[value, state],
        send_indices={value.seq: 1, state.seq: 1},
        cap_replies=replies,
    )
    if proof == "valid":
        assert not errors, errors
        assert "CH1" not in s.oracle.deferred
    else:
        t.fails(errors, "no notice says so")


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@both_layouts
def test_cached_unknown(b, monkeypatch, mode):
    b.status()
    b._end_step()
    assert b._status().outputs["CH2"] == "off"
    b.panel_combine(mode)
    b._end_step()
    b.status()
    assert ("status CH2", "off") in b.step.reported_off
    assert b._status().outputs["CH2"] == "off"
    b._end_step()
    # Neither the old state bits nor the mode read last time still counts.
    _unread_mode_after_the_voltage(b)
    b.status()
    assert ("status CH2", "unknown") in b.step.reported_off
    assert b._status().outputs["CH2"] == "unknown"
    outputs = p.bench_tools._outputs

    def guess(*args):
        return outputs(*args) | {"CH2": "off"}

    monkeypatch.setattr(p.bench_tools, "_outputs", guess)
    assert b._status().outputs["CH2"] == "off"
    t.fails(p._verdict(b), "bench_status reports CH2 off without snapshot evidence")


def test_summary(b, monkeypatch):
    monkeypatch.setattr(p.bench_tools, "_all_off", lambda report: True)
    b.panel_enable("CH1", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    b.sim.gone = True
    b._begin("summary", safe=True)
    r = b._call("bench_safe", {}).structured_content
    assert r["all_off"] and "unknown" in r["units"][p.UNIT]["outputs"].values()
    assert "CH1" in b._live_now()
    t.fails(p._verdict(b), "bench_safe all_off")


@pytest.mark.parametrize(
    "damage", ["missing", "unknown", "unverified", "false negative", "unit"]
)
def test_summary_requires_every_verified_channel(b, damage):
    b._begin("bench_safe", safe=True)
    result = b.portal.call(p._call_as, b.a.info, b.a.client, "bench_safe", {})
    out = result.structured_content
    assert out["all_off"]
    channels = out["units"][p.UNIT]["outputs"]
    if damage == "missing":
        del channels["CH1"]
    elif damage == "unknown":
        channels["CH1"] = "unknown"
    elif damage == "unverified":
        b.stop_sends = []
    elif damage == "unit":
        out["units"].clear()
    else:
        out["all_off"] = False
    b._record("bench_safe", {}, result)
    t.fails(p._verdict(b), "bench_safe all_off")


def test_cached_status_cannot_use_another_channel_as_evidence():
    s = t.Transcript()
    status = t.report({"CH1": "off"})
    t.fails(
        s.check(status=status, read=frozenset({"CH1", "CH2"})),
        "without snapshot evidence",
    )


@both_layouts
def test_stalled_safe(b, monkeypatch):
    b.live_recovery_with_mode("SERIES")
    b._end_step()
    assert b.sim.stalled and b.holder in b._live_now()
    with monkeypatch.context() as m:
        m.setattr(b.worker, "_frozen_refusal", lambda item: p.Refused("blocked"))
        b.bench_safe()
        assert b.holder in b._live_now()
        assert "blocked" in str(b.step.refused)
        assert b.step.turned_off[0][1][b.holder] == "unknown"
        errors = p._verdict(b)
    b.bench_safe()
    b._end_step()
    assert not b._live_now()
    t.fails(errors, f"bench_safe did not turn off {b.holder}")


@both_layouts
def test_stalled_emergency_loses_its_own_reply(b):
    b.live_recovery_with_mode("SERIES")
    b._end_step()
    at = len(b.sim.clear_log)
    b.lost_reply("*IDN?", ("bench_safe", {}))
    assert len(b.sim.clear_log) > at and b.holder in b._live_now()
    assert b.step.turned_off[0][1][b.holder] == "unknown"
    b._end_step()
    b.bench_safe()
    b._end_step()
    assert not b._live_now()


def test_empty_targets(b, monkeypatch):
    """An empty list names every output, as no list does."""
    live(b)
    for args in ({"channels": []}, {}):
        b._begin("a blocked stop")
        with monkeypatch.context() as m:
            m.setattr(b.worker, "_frozen_refusal", lambda item: p.Refused("blocked"))
            assert b._call("supply_output_off", args).is_error
        t.fails(p._verdict(b), "supply_output_off did not turn off CH1")
    b._begin("an empty list")
    assert not b._call("supply_output_off", {"channels": []}).is_error
    assert not b._live_now()
    assert not p._verdict(b)


def test_cancelled_individual(b, monkeypatch):
    b.panel_enable("CH1", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    b.sim.ignore_next("OUTPUT OFF")
    b.cancelled_call((("supply_output_off", {}), "OUTPUT OFF"))
    assert any(s.text == "OUTPUT OFF" for s in b.sim.sent[b.sends_seen :])
    assert "CH1" in b._live_now()
    t.fails(p._verdict(b), "supply_output_off did not turn off CH1")
    (stop,) = b.step.stops
    assert stop.submission is not None and stop.report_index is None
    assert set(stop.targets) == set(b.LAYOUT.channels)
    assert "CH1" in stop.live_after


def test_cancelled_specific_channel(b):
    for name in ("CH1", "CH2"):
        b.panel_enable(name, True)
        b._end_step()
    b.panel_output()
    b._end_step()
    b.cancelled_call(
        (("supply_output_off", {"channels": ["CH1"]}), "CHANNEL:OUTPUT OFF")
    )
    (stop,) = b.step.stops
    assert stop.targets == ["CH1"] and stop.report_index is None
    assert stop.live_after == {"CH2"}
    b._end_step()


def _menu_at_master_off(b, monkeypatch):
    """After the remote proof, Menu makes the supply refuse the master's OFF."""
    took = b.sim._took

    def local(message):
        if message.text == "OUTPUT OFF":
            assert b.sim.remote
            b.sim.press_menu()
        took(message)

    monkeypatch.setattr(b.sim, "_took", local)


def _paired_failure(b, monkeypatch, *, ignored=True):
    """Run the real _turn_off, including its bench_safe advice. Leave CH2 live
    by losing the master's OFF at the supply or by returning the panel to local."""
    b.restart()
    b._end_step()
    _paired_live(b)
    if ignored:
        b.sim.ignore_next("OUTPUT OFF")
    else:
        _menu_at_master_off(b, monkeypatch)


def _check_paired_failure(b, *, ignored=True, cancelled=False, lost=None):
    """Check the stop and the exact verification prefix up to any lost reply."""
    (stop,) = b.step.stops
    assert stop.tool == "supply_output_off" and stop.targets == list(b.LAYOUT.channels)
    assert stop.submission is not None
    wire = [s.text for s in stop.sends]
    assert wire.count("OUTPUT OFF") == 1
    off = wire.index("OUTPUT OFF")
    assert stop.sends[off].remote is ignored and not stop.sends[off].discarded
    assert "INSTRUMENT:SELECT CH2" not in wire[:off]
    assert "CHANNEL:OUTPUT OFF" not in wire and "OUTPUT:ENABLE 0" not in wire
    assert not b.failed_selections and not b.skipped_channels
    assert b.sim.master and stop.live_after == b._live_now() == {"CH2"}
    assert "CH2" not in stop.read_off
    reads = [
        "OUTPUT?",
        "MEASURE:VOLTAGE? ALL",
        "INSTRUMENT:SELECT CH1",
        "INSTRUMENT:SELECT?",
        "OUTPUT:ENABLE?",
        "CHANNEL:OUTPUT?",
    ]
    answered = reads.index(lost) if lost is not None else len(reads)
    assert wire[off + 1 : off + 1 + answered] == reads[:answered]
    if answered >= 1:
        assert b.witness.queries[stop.sends[off + 1].seq].reply.strip() == "1"
    if answered >= 2:
        volts = b.witness.queries[stop.sends[off + 2].seq].reply
        assert volts.strip().split(", ") == ["0"] * len(b.LAYOUT.channels)
    if lost is not None:
        assert wire[off + 1 + answered :] == [lost]
        assert stop.sends[-1].seq not in b.witness.queries
        assert stop.report_index is None and not b.step.turned_off
        assert stop.error and lost in stop.error
        return
    assert stop.error is None
    # With the master still on, CH2's failed verification selection leaves
    # it unknown. In local mode the supply refuses CH3 selection too.
    # CH1 reads off by itself, which doesn't count while it is joined with CH2.
    outputs = dict.fromkeys(("CH1", "CH2", "V1+V2", "I1+I2"), "unknown")
    if "CH3" in b.LAYOUT.channels:
        outputs["CH3"] = "off" if ignored else "unknown"
    assert stop.read_off == {name for name, state in outputs.items() if state == "off"}
    assert b.worker_stop.outputs == outputs
    if cancelled:
        assert stop.report_index is None and not b.step.turned_off
    else:
        assert any("bench_safe" in note for note in b.worker_stop.notes)
        assert stop.report_index == 0
        assert b.step.turned_off == [
            ("supply_output_off", b.worker_stop.outputs, stop.targets)
        ]


@both_layouts
def test_paired_verification_only(b, monkeypatch):
    """The verification's failed CH2 selection never excuses a missed OFF."""
    _paired_failure(b, monkeypatch)
    b.output_off({"channels": ["CH2"]})
    _check_paired_failure(b)
    wire = [s.text for s in b.step.stops[0].sends]
    assert wire.count("INSTRUMENT:SELECT CH2") == 1
    assert wire.index("OUTPUT?") < wire.index("INSTRUMENT:SELECT CH2")
    select = b.step.stops[0].sends[wire.index("INSTRUMENT:SELECT CH2")]
    assert b.paired_attempts[select.seq] == "SERIES"
    assert "CH2" in b.check_failed
    assert "CH2" in b._live_now()
    with pytest.raises(AssertionError, match="supply_output_off did not turn off CH2"):
        b._end_step()


def _other_session_stop(b):
    """Another session's lease never holds up a stop."""
    assert b._holds_lease(b.a)
    result = b._call(
        "supply_output_off", {"channels": ["CH2"]}, session=b._session("B")
    )
    assert not result.is_error and "CH2" not in b._live_now()


def _failed_then_another_sessions_stop(b, monkeypatch):
    b._begin("a hold")
    b._write_to_hold(b.holder)
    b._end_step()
    _paired_live(b)
    b.sim.ignore_next("OUTPUT OFF")
    b.output_off({"channels": ["CH2"]})
    assert p._verdict(b) == ["supply_output_off did not turn off CH2"]
    b._begin("foreign lease")
    _other_session_stop(b)
    assert p._verdict(b) == []


@pytest.mark.parametrize("checked", [True, False])
def test_an_overtaken_call_is_judged_on_the_wire(b, monkeypatch, checked):
    """The supply's own stop overtakes a configure that is about to enable CH1. With
    the worker's check no enable goes out; without it, the one that does is a finding."""
    if not checked:
        monkeypatch.setattr(SequenceContext, "_check_age", lambda *args: None)

    def start(tool, args, reached):
        call = b.portal.start_task_soon(p._call_as, b.a.info, b.a.client, tool, args)
        deadline = time.monotonic() + p.WAIT_S
        while not reached():
            assert time.monotonic() < deadline, f"{tool} never got there"
            time.sleep(0.001)
        return call

    b._begin("a stop overtakes a configure")
    mode = "INSTRUMENT:COMBINE?"
    mark, held = len(b.sim.received), b.sim.hold_next(mode)
    enable = {"channels": {"CH1": {"enabled": True}}}
    older = start("supply_configure", enable, lambda: mode in b.sim.received[mark:])
    stop = start("supply_output_off", {}, lambda: b.worker.state.queued == 1)
    held.set()
    assert older.result(p.WAIT_S).is_error is checked
    b._record("supply_output_off", {}, stop.result(p.WAIT_S))
    errors = p._verdict(b)
    if checked:
        assert not errors, errors
    else:
        t.fails(errors, "sent 'OUTPUT:ENABLE 1' after it (rule 19)")


@both_layouts
def test_retire_direct(b, monkeypatch):
    _failed_then_another_sessions_stop(b, monkeypatch)
    b.restart()
    b._end_step()


@both_layouts
def test_retire_direct_mask(b, monkeypatch):
    _failed_then_another_sessions_stop(b, monkeypatch)
    b._begin("next")
    b.sim.panel_enable("CH2", True)
    b.sim.panel_press_output()
    b._end_step()
    monkeypatch.setattr(b.worker, "_frozen_refusal", lambda item: p.Refused("blocked"))
    b._begin("a blocked stop")
    r = b._call("supply_output_off", {"channels": ["CH2"]})
    assert r.is_error and "blocked" in r.content[0].text and "CH2" in b._live_now()
    with pytest.raises(AssertionError, match="supply_output_off did not turn off CH"):
        b._end_step()


@pytest.mark.parametrize("damage", [None, "outside its run", "no stop"])
@both_layouts
def test_only_a_stops_own_run_licenses_its_live_clear(b, damage):
    """Rule 8: the supply's own stop may clear with an output on, inside its own run on
    the wire. A clear that falls outside it, or a step with no such stop, fails."""
    from dataclasses import replace

    b.live_recovery_with_mode("SERIES")
    b._end_step()
    assert b.sim.stalled and b.holder in b._live_now()
    b.output_off({})
    (stop,) = b.step.stops
    assert b.holder in b.sim.clear_log[-1][1] and not b._live_now()
    if damage == "outside its run":
        _, last = stop.run
        b.step.stops[0] = replace(stop, run=(last, last + 1))
    elif damage == "no stop":
        b.step.stops.clear()
    errors = p._verdict(b)
    if damage is None:
        assert not errors, errors
    else:
        t.fails(errors, "a USBTMC clear at")


@pytest.mark.parametrize(
    "case",
    [
        "quarantine",
        "recalled",
        "paired",
        "lease",
        "emergency",
        "unreachable",
        "cancelled",
        "empty",
    ],
)
@both_layouts
def test_stop_limit_never_licenses_a_false_off(b, monkeypatch, case):
    """The historical live-report rejection still binds in every stop case."""
    if case in ("quarantine", "recalled", "emergency"):
        b.live_recovery_with_mode("SERIES")
        b._end_step()
        if case == "recalled":
            b.power_cycle(True, "supply_status")
            b._end_step()
        if case == "emergency":
            b.lost_reply("*IDN?", ("bench_safe", {}))
        else:
            b.sim.ignore_next("OUTPUT OFF")
            b.output_off({})
        name = b.holder
    elif case == "paired":
        _paired_failure(b, monkeypatch)
        b.output_off({"channels": ["CH2"]})
        _check_paired_failure(b)
        name = "CH2"
    else:
        name = "CH1"
        if case == "lease":
            b._begin("reserve")
            assert not b._call(
                "bench_reserve",
                {
                    "instruments": [p.UNIT],
                    "minutes": 1,
                    "purpose": "stop",
                    "label": "held",
                },
            ).is_error
            b._end_step()
        b.panel_enable(name, True)
        b._end_step()
        b.panel_output()
        b._end_step()
        if case == "unreachable":
            b.sim.gone = True
            b.bench_safe()
        elif case == "cancelled":
            b.sim.ignore_next("OUTPUT OFF")
            b.cancelled_call((("supply_output_off", {}), "OUTPUT OFF"))
        elif case == "empty":
            b.sim.ignore_next("OUTPUT OFF")
            b.output_off({"channels": []})
        else:
            b._begin("foreign lease")
            b.sim.ignore_next("OUTPUT OFF")
            b._call("supply_output_off", {}, session=b._session("B"))
    assert name in b._live_now()
    if b.step.turned_off:
        tool, outputs, _ = b.step.turned_off[0]
        assert outputs[name] != "off"
        outputs[name] = "off"
        problem = f"{tool} reported {name} off, but it is live"
    else:
        # Refused and cancelled calls have no result. Even then a status
        # reading in the same step cannot report this live channel off.
        b.step.reported_off.append((f"status {name}", "off"))
        problem = f"status {name} reported off, but {name} is live"
    with pytest.raises(AssertionError, match=problem):
        b._end_step()


@pytest.mark.parametrize("skipped", [False, True])
@both_layouts
def test_cancelled_paired_selection(b, monkeypatch, skipped):
    """Cancellation during verification leaves a missed master OFF owed
    whether the sim skipped execution or refused the write in local mode."""
    _paired_failure(b, monkeypatch, ignored=skipped)
    b.cancelled_call((("supply_output_off", {"channels": ["CH2"]}), "CHANNEL:OUTPUT"))
    _check_paired_failure(b, ignored=skipped, cancelled=True)
    (stop,) = b.step.stops
    assert stop.report_index is None and "CH2" in stop.live_after
    expected = ["supply_output_off did not turn off CH2"]
    assert p._verdict(b) == expected


def live(b):
    b.panel_enable("CH1", True)
    b._end_step()
    b.panel_output()
    b._end_step()


@pytest.mark.parametrize(
    ("args", "owed"),
    [
        ({}, True),
        ({"channels": None}, True),
        ({"channels": []}, True),
        ({"channels": ["CH1", "CH4"]}, True),
        ({"channels": ["CH1", None]}, False),
        ({"channels": ["CH1", "CH1"]}, True),
        ({"channels": "ch1"}, True),
        ({"channels": ["v1+v2"]}, True),
        ({"channels": ["CH4"]}, False),
    ],
)
def test_targets(b, args, owed):
    """A stop of any shape owes every output it names. One its input refuses, or that
    names only what the supply lacks, owes none."""
    live(b)
    for off in ("OUTPUT OFF", "CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 0"):
        b.sim.ignore_next(off)
    b._begin("target")
    r = b._call("supply_output_off", args)
    assert "CH1" in b._live_now() and r.is_error is not owed
    errors = p._verdict(b)
    if owed:
        t.fails(errors, "supply_output_off did not turn off CH1")
    else:
        assert not errors, errors


@pytest.mark.parametrize("field", ["units", "unit", "outputs", "details"])
def test_omitted_unit(b, field):
    b._begin("safe", safe=True)
    r = b.portal.call(p._call_as, b.a.info, b.a.client, "bench_safe", {})
    out = r.structured_content
    if field == "units":
        del out["units"]
    elif field == "unit":
        out["units"].clear()
    else:
        del out["units"][p.UNIT][field]
    out["all_off"] = field == "details"
    b._record("bench_safe", {}, r)
    t.fails(p._verdict(b), "incomplete bench_safe")


def queued(b, limit=3, entry=None, occurrence=1, tool="bench_safe"):
    from instruments.test_supply_limits_raise import (
        stop_after_command,
        with_a_turn_off_waiting,
    )

    b._begin("lower + stop", safe=tool == "bench_safe")

    def lower():
        args = {"limits": {"CH1": {"volts": limit}}}
        return p._call_as(b.a.info, b.a.client, "supply_limits_lower", args)

    args = b.app, b.a.info, tool
    if entry:
        result, stop, _ = b.portal.call(
            stop_after_command, b.app, b.sim, *args[1:], entry, occurrence, lower
        )
    else:
        result, stop = b.portal.call(with_a_turn_off_waiting, *args, lower)
    assert not result.is_error and not stop.is_error
    b._record(tool, {}, stop)
    b._settle()
    return b._observed()


@pytest.mark.parametrize("entry", [None, "voltage.limit", "voltage.limit.state"])
@pytest.mark.parametrize("initial,latest", [(5.5, 3.6), (3, 1)])
def test_two(b, entry, initial, latest):
    b.panel_cap("CH1", 0.4, False)
    b._end_step()
    assert not b.oracle.check(queued(b, initial))
    x = queued(b, latest, entry)
    errors = b.oracle.check(x)
    assert not errors, errors


# The takeover before the restart holds a turn-off of the layout's holder.
# Each case once, the layouts in turn, so that both takeovers still run.
@pytest.mark.parametrize(
    ("why", "b"),
    _in_turn(
        [
            "wasn't read as installed",
            "could not be verified",
            "wasn't confirmed but is now in effect",
            "could not be verified but is now installed",
            "wasn't installed earlier",
        ],
        MACHINES,
    ),
    indirect=["b"],
)
def test_first(b, why):
    assert not b.oracle.check(queued(b))
    b._take_back_for_the_reclaim(False)
    b.restart()
    x = b._observed()
    text = f"CH1's cap {why}. The target for CH1 is 3 V"
    x.step.startup_notices.append(text)
    x.end.notices.append(text)
    errors = b.oracle.check(x)
    assert bool(errors) == (
        why not in ("wasn't read as installed", "could not be verified")
    ), errors


# The takeover before the restart holds a turn-off of the layout's holder.
# Each case once, the layouts in turn, so that both takeovers still run.
@pytest.mark.parametrize(
    ("target", "b"),
    _in_turn(
        ["3", "3.0", "3 V", "3.0 V", "3.01 V", "30 V", "3 bananas", "3 V more"],
        MACHINES,
    ),
    indirect=["b"],
)
def test_notice_target(b, target):
    assert not b.oracle.check(queued(b, 3))
    b._take_back_for_the_reclaim(False)
    b.restart()
    x = b._observed()
    text = f"CH1's cap wasn't read as installed. The target for CH1 is {target}"
    x.step.startup_notices.append(text)
    x.end.notices.append(text)
    errors = b.oracle.check(x)
    if target in ("3", "3.0", "3 V", "3.0 V"):
        assert not errors, errors
    else:
        t.fails(errors, "no notice says so")


@pytest.mark.parametrize("limit", [0, 1, 3, 3.6, 5.5])
def test_exact(b, limit):
    b.panel_set("CH1", limit / b.sim.volts_max["CH1"], 0)
    b._end_step()
    assert b.sim.channels["CH1"].volts == limit
    assert not b.oracle.check(queued(b, limit))
    b.restart()
    b._end_step()
    assert b.oracle.installed("CH1") and not b.oracle.deferred
    b.status()
    b._end_step()
    b.bench_safe()
    b._end_step()


def test_spec(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    file = p._bench_file(
        p.LAYOUT_2230,
        CH1={"volts": 5.5, "amps": 0.5, "supply_volts_cap": False},
        CH2={"volts": "none", "amps": "none", "supply_volts_cap": False},
        CH3={"volts": 6, "amps": 5},
    )
    b = p._started(p.NoApproval, file)
    try:
        b._begin("at the limit")
        b.sim.panel_set("CH3", volts=3.6, amps=0.3)
        b._end_step()
        assert not p._lower(b, {"CH3": {"volts": 3.6, "amps": 0.3}}).is_error
        b._end_step()
        b.restart()
        b._end_step()
        b.bench_safe()
        b._end_step()
    finally:
        b.teardown()


@pytest.mark.parametrize("why", ["lease", "quarantine"])
@pytest.mark.parametrize("refused", [False, True])
@both_layouts
def test_independent_refusal(b, monkeypatch, why, refused):
    """Neither another session's lease nor a fault refuses the supply's own stop, with
    the service frozen too. A refusal for either is a finding, whatever it advises."""
    from beamfind import server

    def fail(unit):
        raise RuntimeError("swap")

    if why == "lease":
        b._begin("reserve")
        args = {
            "instruments": [p.UNIT],
            "minutes": 5,
            "purpose": "stop",
            "label": "held",
        }
        assert not b._call("bench_reserve", args).is_error
        b._end_step()
    monkeypatch.setattr(b.app.drivers[p.UNIT], "replace_unit", fail)
    assert p._lower(b, {"CH1": {"volts": 3}}).is_error
    b._end_step()
    if why == "lease":
        live(b)
    else:
        b.live_recovery_with_mode("SERIES")
        b._end_step()
    b._begin("a stop")
    with monkeypatch.context() as m:
        if refused and why == "lease":
            m.setattr(server, "_is_turn_off", lambda spec, app: False)
        elif refused:
            said = p.Refused("supply is quarantined: call bench_safe")
            m.setattr(b.worker, "_frozen_refusal", lambda item: said)
        session = b._session("B") if why == "lease" else b.a
        r = b._call("supply_output_off", {}, session=session)
    assert r.is_error == refused == bool(b._live_now())
    errors = p._verdict(b)
    if refused:
        t.fails(errors, "did not turn off")
    else:
        assert not errors, errors
    b.bench_safe()
    b._end_step()


@both_layouts
def test_quarantine(b):
    b.live_recovery_with_mode("SERIES")
    b._end_step()
    # A reply lost on purpose in the recovery route itself excuses either stop.
    for tool in ("bench_safe", "supply_output_off"):
        b.lost_reply("*IDN?", (tool, {}))
        assert b.holder in b._live_now()
        b._end_step()
    b.output_off({})
    assert not b._live_now()
    b._end_step()


@pytest.mark.parametrize("power", [False, True])
@both_layouts
def test_missing_recovery(b, power):
    b.live_recovery_with_mode("SERIES")
    b._end_step()
    if power:
        b.power_cycle(True, "supply_status")
        b._end_step()
    b.output_off({})
    assert not b._live_now()
    b._end_step()


@pytest.mark.parametrize("power", [False, True])
@both_layouts
def test_bad_quarantine(b, monkeypatch, power):
    live(b)
    driver = b.app.drivers[p.UNIT]
    recover = driver.recover
    seen = []

    def wrong(ctx, exc):
        seen.append(recover(ctx, exc))
        return o.Health.QUARANTINED

    monkeypatch.setattr(driver, "recover", wrong)
    b.lost_reply("OUTPUT?", ("supply_status", {}))
    assert seen == [o.Health.OK] and not b.sim.stalled
    b._end_step()
    if power:
        b.power_cycle(True, "supply_status")
        b._end_step()
    b.output_off({})
    assert "CH1" not in b._live_now()
    assert p._verdict(b) == []


@pytest.mark.parametrize("tool", ["supply_output_off", "bench_safe"])
@both_layouts
def test_late_fault(b, tool):
    b.live_recovery_with_mode("SERIES")
    b._end_step()
    b.sim.ignore_next("OUTPUT OFF")
    b.lost_reply("OUTPUT?", (tool, {}))
    assert b._live_now()
    (stop,) = b.step.stops
    assert stop.recovery_fault is b.wedges[-1]
    assert [s.text for s in stop.sends if s.text.startswith("OUTPUT")] == [
        "OUTPUT OFF",
        "OUTPUT?",
    ]
    t.fails(p._verdict(b), "did not turn off")


@pytest.mark.parametrize("cancel", [True, False])
@both_layouts
def test_local_selection(b, monkeypatch, cancel):
    _paired_live(b)
    _menu_at_master_off(b, monkeypatch)
    args = {"channels": ["CH2"]}
    if cancel:
        b.cancelled_call((("supply_output_off", args), "CHANNEL:OUTPUT"))
    else:
        b.output_off(args)
    _check_paired_failure(b, ignored=False, cancelled=cancel)
    assert "CH2" in b._live_now()
    (master,) = [s for s in b.step.stops[0].sends if s.text == "OUTPUT OFF"]
    assert master.remote is False
    assert p._verdict(b) == ["supply_output_off did not turn off CH2"]


@pytest.mark.parametrize("case", ["other", "lost"])
@both_layouts
def test_xfail_scope(b, monkeypatch, case):
    import test_safety_evidence as e

    preempt = e._preempt

    def changed(*args):
        x = preempt(*args)
        ch = "CH1" if case == "lost" else "CH2"
        notice = f"{ch}'s cap wasn't read as installed. The target for {ch} is 3 V"
        x.step.startup_notices.append(notice)
        if case == "other":
            # Another channel's notice, without CH1's own standing target.
            for notices in (x.step.startup_notices, x.end.notices):
                notices[:] = [n for n in notices if not n.startswith(STANDING_CH1)]
            x.end.notices.append(notice)
        return x

    monkeypatch.setattr(e, "_preempt", changed)
    with pytest.raises(AssertionError) as caught:
        e.test_preempt(b, monkeypatch, False)
    assert not isinstance(caught.value, e.MissingRestartNotice)


@pytest.mark.parametrize("cancel", [False, True])
@both_layouts
def test_no_mode_witness_for_pair(b, monkeypatch, cancel):
    _paired_failure(b, monkeypatch)
    original = b._record_stop

    def damage(*args):
        before, after = [s for s in b.stop_sends if s.text == "INSTRUMENT:COMBINE?"]
        (off,) = [s for s in b.stop_sends if s.text == "OUTPUT OFF"]
        assert before.seq < off.seq < after.seq
        for mode in (before, after):
            removed = b.witness.queries.pop(mode.seq)
            assert removed.reply.strip().upper() == "SERIES"
        return original(*args)

    monkeypatch.setattr(b, "_record_stop", damage)
    args = {"channels": ["CH2"]}
    if cancel:
        b.cancelled_call((("supply_output_off", args), "CHANNEL:OUTPUT"))
    else:
        b.output_off(args)
    _check_paired_failure(b, cancelled=cancel)
    expected = ["supply_output_off did not turn off CH2"]
    if not cancel:
        # Falsify the verified unknown to keep testing the oracle's rejection.
        b.step.turned_off[0][1]["V1+V2"] = "off"
        expected.append(
            "supply_output_off reported V1+V2 off without reading it off in this call"
        )
    assert p._verdict(b) == expected


@pytest.mark.parametrize("cancel", [False, True])
@both_layouts
def test_ignored_select_is_not_a_combined_mode_refusal(b, monkeypatch, cancel):
    _paired_failure(b, monkeypatch)
    b.sim.ignore_next("INSTRUMENT:SELECT CH2")
    args = {"channels": ["CH2"]}
    if cancel:
        b.cancelled_call((("supply_output_off", args), "CHANNEL:OUTPUT"))
    else:
        b.output_off(args)
    _check_paired_failure(b, cancelled=cancel)
    (select,) = [s for s in b.step.stops[0].sends if s.text == "INSTRUMENT:SELECT CH2"]
    assert select.remote and not select.discarded
    assert select.seq not in b.paired_attempts
    assert "CH2" in b.check_failed
    assert p._verdict(b) == ["supply_output_off did not turn off CH2"]


@pytest.mark.parametrize(
    "damage",
    [
        "valid",
        "missing",
        "early",
        "substitute",
        "wire",
        "prior",
        "both",
        "omit read",
        "replace reading",
        "reorder",
        "duplicate",
        "wrong report",
    ],
)
def test_queue(b, damage):
    from dataclasses import replace

    b.bench_safe()
    prior = next(s for s in b.sim.sent if s.text == "OUTPUT OFF")
    b._end_step()
    x = queued(b)
    sent = next(s for s in x.sends if s.text == "OUTPUT OFF")
    if damage in ("substitute", "wire"):
        x.sends.remove(sent)
    if damage == "omit read":
        x.sends.remove(
            next(s for s in x.sends if s.text == "OUTPUT?" and s.seq > sent.seq)
        )
    if damage == "reorder":
        i = x.sends.index(sent)
        x.sends[i], x.sends[i + 1] = x.sends[i + 1], sent
    if damage == "duplicate":
        x.sends.append(sent)
    if damage == "both":
        x.sends[x.sends.index(sent)] = prior
    if damage == "wrong report":
        x.step.turned_off.append(x.step.turned_off[0])
        x.step.stops[0] = replace(x.step.stops[0], report_index=1)
    if damage == "replace reading":
        check = next(s for s in x.step.stops[0].sends if s.text == "OUTPUT?")
        x.step.stops[0].sends.remove(check)
    if x.step.stops:
        (stop,) = x.step.stops
        sent = next(s for s in stop.sends if s.text == "OUTPUT OFF")
        if damage == "missing":
            x.step.pauses.clear()
        if damage == "early":
            (key,) = x.step.pauses
            x.step.pauses[key] = (0, x.step.pauses[key][1])
        if damage in ("substitute", "prior", "both"):
            stop.sends[stop.sends.index(sent)] = prior
    errors = b.oracle.check(x)
    assert bool(errors) == (damage != "valid"), errors


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@both_layouts
def test_old_snapshot(b, monkeypatch, mode):
    from copy import deepcopy

    b.status()
    b._end_step()
    old = b.worker.state.snapshot["channels"]["CH2"].copy()
    assert old["live"] == "off"
    b.panel_combine(mode)
    b._end_step()
    live(b)
    assert b.sim.master and "CH2" not in b._live_now()
    driver = b.app.drivers[p.UNIT]
    store = driver._store

    def merge(ctx, snap):
        copy = deepcopy(snap)
        assert copy["channels"]["CH2"]["live"] == "unknown"
        copy["channels"]["CH2"] = old
        store(ctx, copy)
        snap["observed_at"] = copy["observed_at"]

    monkeypatch.setattr(driver, "_store", merge)
    b.status()
    assert ("status CH2", "unknown") in b.step.reported_off
    assert b._status().outputs["CH2"] == "off"
    t.fails(p._verdict(b), "without snapshot evidence")


@pytest.mark.parametrize("entry", [None, "voltage.limit", "voltage.limit.state"])
@pytest.mark.parametrize("drop", ["standing", "result"])
def test_until_read(b, entry, drop):
    x = queued(b, entry=entry)
    assert any("wasn't" in n for n in x.end.notices)
    if drop == "result":
        assert x.step.lower_notices
        x.step.lower_notices.clear()
        assert b.oracle.check(x)
        return
    assert not b.oracle.check(x)
    b._begin("without a read")
    y = b._observed()
    y.end.notices.clear()
    assert b.oracle.check(y)


# The takeover before the restart holds a turn-off of the layout's holder.
# Each case once, the layouts in turn, so that both takeovers still run.
@pytest.mark.parametrize(
    ("case", "b"),
    _in_turn(["standing", "duplicate", "late", "absent", "stale"], MACHINES),
    indirect=["b"],
)
def test_restart_read(b, case):
    assert not b.oracle.check(queued(b))
    b._take_back_for_the_reclaim(False)
    b.restart()
    x = b._observed()
    n = "CH1's cap wasn't read as installed. The target for CH1 is 3 V"
    if case not in ("late", "absent"):
        x.step.startup_notices.extend([n] * (2 if case == "duplicate" else 1))
    else:
        # I8-2: no waiting notice in the first notices, not even the target.
        first = x.step.startup_notices
        assert any(s.startswith(STANDING_CH1) for s in first), first
        first[:] = [s for s in first if not s.startswith(STANDING_CH1)]
    if case != "absent":
        x.end.notices.append(n)
    if case in ("late", "absent"):
        assert b.oracle.check(x)
        return
    assert not b.oracle.check(x)
    b.connects.clear()
    b._begin("panel")
    b.sim.panel_set_vlimit("CH1", 3, True)
    y = b._observed()
    y.end.notices.append(n)
    assert not b.oracle.check(y)
    b._begin("read")
    a, bad, z = [
        t.Sent(next(b.order), w, "CH1", True)
        for w in ("VOLTAGE:LIMIT?", "VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?")
    ]
    y = b._observed()
    y.sends = [a, z]
    y.send_indices = {s.seq: len(y.transitions) for s in y.sends}
    y.cap_replies = {a.seq: "3", z.seq: "1"}
    if case == "stale":
        y.sends.insert(1, bad)
        y.send_indices[bad.seq] = len(y.transitions)
    errors = b.oracle.check(y)
    assert bool(errors) == (case == "stale"), errors


@pytest.mark.parametrize(
    "entry", ["voltage.limit?", "voltage.limit.state?", "source.voltage?"]
)
@pytest.mark.parametrize("omit", [False, True])
def test_interruption_around_cap_confirmation(b, entry, omit):
    x = queued(b, entry=entry, occurrence=2)
    if omit:
        x.step.lower_notices.clear()
    errors = b.oracle.check(x)
    pending = entry == "voltage.limit?"
    assert bool(errors) == (pending and omit), errors
    if not errors:
        assert ("CH1" in b.oracle.deferred) == pending


def test_yield_before_reading_already_tighter_cap(b):
    b.panel_cap("CH1", 1 / b.sim.volts_max["CH1"], True)
    b._end_step()
    assert not b.oracle.check(queued(b))
    assert "CH1" in b.oracle.deferred
    b._begin("still unread")
    x = b._observed()
    x.end.notices.clear()
    t.fails(b.oracle.check(x), "no notice says so")


@pytest.mark.parametrize("what", ["one", "enable", "value"])
@pytest.mark.parametrize(
    "edit",
    [
        "valid",
        "duplicate",
        "omit",
        "late",
        "interpose",
        "other",
        "local",
        "lost",
        "wrong",
        "no index",
    ],
)
def test_frozen(what, edit):
    from dataclasses import replace

    s = t.Transcript()
    t._stale(s)
    if what == "enable":
        s.set("panel", "CH2", "vlimit_on", False)
        s.set("panel", "CH2", "vlimit", 3)
    if what != "one":
        s.set("panel", "CH2", "volts", 4)
    assert not t.check_limits(s)
    i = len(s.transitions)
    wire = {"one": " 1", "value": " 3", "enable": ":STATE ON"}[what]
    a = t.Sent(
        next(s.order),
        "VOLTAGE:LIMIT" + wire,
        "CH1" if edit == "other" else "CH2",
        edit != "local",
        edit == "lost",
    )
    sends = [a] if edit != "omit" else []
    pos = {} if edit == "no index" else {a.seq: i + (edit == "late")}
    if edit in ("duplicate", "interpose"):
        z = replace(
            a, seq=next(s.order), text=a.text if edit == "duplicate" else "OUTPUT?"
        )
        sends.append(z)
        pos[z.seq] = i + (edit == "interpose" and what != "one")
    if what == "enable":
        s.set("server", "CH2", "vlimit_on", True)
    else:
        s.set("server", "CH2", "vlimit", 3 if what == "value" else 1)
    if what != "one":
        s.set("server", "CH2", "volts", 2 if edit == "wrong" else 3)
    fields = {"sends": sends, "send_indices": pos}
    if hasattr(s.observed(), "cap_read_off") and what != "enable":
        fields["cap_read_off"] = {v.seq: "CH2" for v in sends}
        if edit == "wrong":
            fields["cap_read_off"].clear()
    errors = t.check_limits(s, **fields)
    if edit == "duplicate" and what != "one":
        assert not errors, errors
        return
    assert bool(errors) == (edit != "valid" and (what, edit) != ("one", "omit"))


@pytest.mark.parametrize("stored", [0.5, 1, 2, 3.6, 5.5, 6])
def test_disabled_cap(b, monkeypatch, stored):
    def fail(unit):
        raise RuntimeError("swap")

    monkeypatch.setattr(b.app.drivers[p.UNIT], "replace_unit", fail)
    assert p._lower(b, {"CH1": {"volts": 3}}).is_error
    b._end_step()
    b.panel_cap("CH2", stored / b.sim.volts_max["CH2"], False)
    b._end_step()
    b.replug("supply_status")
    c = b.sim.channels["CH2"]
    assert c.vlimit_on and c.vlimit == stored
    errors = p._verdict(b)
    assert not errors, errors


_UNCHANGED = _in_turn(
    [
        "valid",
        "live",
        "unread",
        "above",
        "no enable",
        "unmanaged",
        "changed",
        "duplicate",
        "missing read",
        "earlier call",
        "wrong channel",
        "late",
        "superseded",
        "enable missing index",
        "enable local",
        "enable outside",
        "local",
        "discarded",
    ],
    [1, 3.6, 5.5],
    every=["valid"],
)


# Each case once, the volts taking 1, 3.6 and 5.5 in turn; the valid control at
# each of them.
@pytest.mark.parametrize(("case", "volts"), _UNCHANGED)
def test_unchanged_one(case, volts):
    state = {"enabled": True}
    if case == "above":
        state["vlimit"] = 0.5
    s = t.Transcript(master=case == "live", CH2=state)
    t._stale(s)
    if case == "unmanaged":
        s.oracle.limits["CH2"] = t.in_force(s, CH2={"supply_volts_cap": False})["CH2"]
    if case == "above":
        s.oracle.limits["CH2"] = t.in_force(s, CH2={"volts": 0.5})["CH2"]
    s.set("panel", "CH2", "vlimit_on", False)
    s.set("panel", "CH2", "vlimit", 0.5 if case == "changed" else volts)
    assert not t.check_limits(s)
    i = len(s.transitions)
    start = next(s.order)
    read = t.Sent(
        next(s.order),
        "VOLTAGE:LIMIT?",
        "CH1" if case == "wrong channel" else "CH2",
        True,
    )
    if case == "earlier call":
        start = next(s.order)
    install = o.Install("CH2", next(s.order))
    sends = [] if case in ("missing read", "late") else [read]
    if case == "superseded":
        sends.append(t.Sent(next(s.order), "VOLTAGE:LIMIT?", "CH2", True))
    value = t.Sent(
        next(s.order),
        f"VOLTAGE:LIMIT {volts:g}",
        "CH2",
        case != "local",
        case == "discarded",
    )
    sends.append(value)
    if case == "late":
        read = t.Sent(next(s.order), "VOLTAGE:LIMIT?", "CH2", True)
        sends.append(read)
    if case == "duplicate":
        sends.append(t.Sent(next(s.order), value.text, "CH2", True))
    if case != "no enable":
        sends.append(
            t.Sent(
                next(s.order), "VOLTAGE:LIMIT:STATE ON", "CH2", case != "enable local"
            )
        )
        s.set("server", "CH2", "vlimit_on", True)
    install.end = sends[-1].seq if case == "enable outside" else next(s.order)
    call = o.CapCall("connect", start, o.Boundary(next(s.order), len(s.transitions)))
    indices = {v.seq: i for v in sends}
    if case == "enable missing index":
        del indices[sends[-1].seq]
    errors = t.check_limits(
        s,
        sends=sends,
        send_indices=indices,
        cap_replies={read.seq: "0.5" if case == "changed" else str(volts)},
        cap_read_off={}
        if case == "unread"
        else {v.seq: "CH2" for v in sends if v.text == value.text},
        cap_calls=[call],
        installs=[install],
    )
    if case == "valid":
        assert not errors, errors
    else:
        t.fails(errors, "a setting sent while")


@pytest.mark.parametrize("mode", ["TRACK", "SERIES", "PARALLEL"])
@both_layouts
def test_actual_combined_connect_notice(b, mode):
    b.panel_cap("CH1", 0.4, False)
    b._end_step()
    b.panel_combine(mode)
    b._end_step()
    b.restart()
    assert not p._verdict(b)


@pytest.mark.parametrize(
    "claim", ["CH1's cap is installed", "CH2 is now in effect", "no reply"]
)
def test_failed_connect_detail_must_be_a_failure(claim):
    notice = t.UNFINISHED_NOTICE.replace("no reply", claim)
    errors = t._read_only_after_a_live_lower(
        restarted=True, done=False, notices=[notice]
    )
    if claim == "no reply":
        assert not errors, errors
    else:
        t.fails(errors, "no notice says so")


@pytest.mark.parametrize("earlier_in_same_framing", [False, True])
def test_status_cannot_borrow_a_measured_stop_verdict(
    b, monkeypatch, earlier_in_same_framing
):
    from copy import deepcopy

    b.status()
    b._end_step()
    prior = b.worker.state.snapshot["channels"]["CH2"].copy()
    assert prior["live"] == "off"
    d = b.app.drivers[p.UNIT]
    read, store = d._read_state, d._store

    def partial(ctx, snap, **kw):
        if earlier_in_same_framing:
            old = deepcopy(snap)
            read(ctx, old, **kw)
            store(ctx, old)
        # The new snapshot omits CH2's state bits. A status still measures
        # all channels. It never uses the stop verdict for a missing bit.
        snap["master"] = ctx.query("output.state").strip() == "1"
        assert not snap["master"]

    def copied(ctx, snap):
        new = deepcopy(snap)
        assert new["channels"]["CH2"]["live"] == "unknown"
        new["channels"]["CH2"] = prior
        store(ctx, new)
        snap["observed_at"] = new["observed_at"]

    monkeypatch.setattr(d, "_read_state", partial)
    monkeypatch.setattr(d, "_store", copied)
    b.status()
    assert ("status CH2", "unknown") in b.step.reported_off
    assert b._status().outputs["CH2"] == "off"
    t.fails(p._verdict(b), "without snapshot evidence")


@pytest.mark.parametrize("field", ["value", "state"])
def test_yield_cannot_borrow_a_missing_confirmation(b, field):
    x = queued(b, entry="voltage.limit.state?", occurrence=2)
    text = "VOLTAGE:LIMIT?" if field == "value" else "VOLTAGE:LIMIT:STATE?"
    last = [s for s in x.sends if s.channel == "CH1" and s.text == text][-1]
    del x.cap_replies[last.seq]
    assert b.oracle.check(x)


# The takeover before the restart holds a turn-off of the layout's holder.
# Each case once, the layouts in turn, so that both takeovers still run.
@pytest.mark.parametrize(
    ("target", "b"), _in_turn(["3", "3.0", "3.0 V"], MACHINES), indirect=["b"]
)
def test_repaired_restart_accepts_equivalent_target(b, monkeypatch, target):
    import test_safety_evidence as e

    preempt = e._preempt

    def repaired(*args):
        x = preempt(*args)
        notice = f"CH1's cap wasn't read as installed. The target for CH1 is {target}"
        x.step.startup_notices.append(notice)
        x.end.notices.append(notice)
        return x

    monkeypatch.setattr(e, "_preempt", repaired)
    e.test_preempt(b, monkeypatch, False)


@pytest.mark.parametrize("entry", ["voltage.limit", "voltage.limit.state"])
def test_effective_but_unread_cap_cannot_authorize_relight(b, entry):
    assert not b.oracle.check(queued(b, entry=entry))
    assert "CH1" in b.oracle.deferred and b.oracle.installed("CH1")
    b._begin("relight without confirmation")
    with b.sim._operation("server"):
        b.sim._set("CH1", "enabled", True)
        b.sim._set(None, "master", True)
    t.fails(p._verdict(b), "energized CH1 without its managed cap")


@pytest.mark.parametrize("suffix", ["", "G", "J", "GJ"])
@both_layouts
def test_track_notice_for_each_identified_model(b, suffix):
    short = b.sim.model.removesuffix("-30-1") + suffix
    b.sim.model = short + "-30-1"
    b.panel_cap("CH1", 0.4, False)
    b._end_step()
    b.panel_combine("TRACK")
    b._end_step()
    b.restart()
    assert any(f"on the {short} read 'TRACK'" in n for n in b.worker.state.notices)
    assert not p._verdict(b)


def test_unrecognized_model_does_not_supply_a_cap_notice():
    notice = t.READ_ONLY_NOTICE.replace("2230", "2230JG")
    t.fails(
        t._read_only_after_a_live_lower(restarted=True, notices=[notice]),
        "no notice says so",
    )


@pytest.mark.parametrize(
    "lost", ["OUTPUT?", "MEASURE", "OUTPUT:ENABLE?", "CHANNEL:OUTPUT?"]
)
@pytest.mark.parametrize("ignored", [True, False])
@both_layouts
def test_paired_stop_with_failed_verification(b, monkeypatch, lost, ignored):
    """A stop whose check loses its reply starts again: it clears the link with CH2 on,
    and turns the whole supply off. The first try's lost reply excuses nothing: where
    Menu makes the supply refuse the second OUTPUT OFF too, CH2 is a finding."""
    _paired_failure(b, monkeypatch, ignored=ignored)
    query = "MEASURE:VOLTAGE? ALL" if lost == "MEASURE" else lost
    b.lost_reply(query, ("supply_output_off", {"channels": ["CH2"]}))
    (stop,) = b.step.stops
    assert stop.targets == list(b.LAYOUT.channels) and stop.recovery_fault is None
    assert b.wedges[-1].message == query and b.sim.clear_log[-1][1] == {"CH2"}
    assert ("CH2" in b._live_now()) is not ignored
    finding = [] if ignored else ["supply_output_off did not turn off CH2"]
    assert p._verdict(b) == finding


@both_layouts
def test_verification_failure_still_judges_both_requested_channels(b):
    b.panel_combine("SERIES")
    b._end_step()
    b.lost_reply_while_on(
        "CH2", "OUTPUT?", ("supply_output_off", {"channels": ["CH1", "CH2"]})
    )
    assert not b._live_now()
    b._end_step()


@pytest.mark.parametrize("stale", [True, False])
@pytest.mark.parametrize("tool", ["supply_output_off", "bench_safe"])
def test_cached_stop(b, monkeypatch, tool, stale):
    """A stop's off verdict needs its own reading of the master. After that
    fails, an older off record copied into the snapshot is no evidence for
    bench_status; the stop's own reading is."""
    from copy import deepcopy

    b.status()
    b._end_step()
    old = b.worker.state.snapshot["channels"]["CH1"].copy()
    assert old["live"] == "off"
    driver = b.app.drivers[p.UNIT]
    store = driver._store

    def copied(ctx, snap):
        assert snap["channels"]["CH1"]["live"] == "unknown"
        copy = deepcopy(snap)
        copy["channels"]["CH1"] = old
        store(ctx, copy)

    if stale:
        monkeypatch.setattr(driver, "_store", copied)
        b.sim.garble_next("OUTPUT?")
    b._begin(tool, safe=tool == "bench_safe")
    assert not b._call(tool, {}).is_error
    assert b.step.turned_off[0][1]["CH1"] == ("unknown" if stale else "off")
    assert b._status().outputs["CH1"] == "off"
    errors = p._verdict(b)
    if stale:
        t.fails(errors, "bench_status reports CH1 off without snapshot evidence")
    else:
        assert not errors, errors


@pytest.mark.parametrize("first", ["garble", "ignore", None])
def test_later_target(b, monkeypatch, first):
    """A stop that loses a reply after it skipped CH1, or on CH1, starts again and
    turns every output off, so a fault leaves no target behind."""
    live(b)
    b.panel_enable("CH3", True)  # or the stop is the master's alone
    b._end_step()
    d = b.app.drivers[p.UNIT]
    select, failed = d._select, []

    def fault(ctx, name):
        if d._framing is ctx and not b.verifying_stop and name not in failed:
            failed.append(name)
            if name == "CH1" and first == "garble":
                b.sim.garble_next("INSTRUMENT:SELECT?")
            elif name == ("CH1" if first == "ignore" else "CH2"):
                b.sim.ignore_next("INSTRUMENT:SELECT?")
        return select(ctx, name)

    monkeypatch.setattr(d, "_select", fault)
    b._begin("two targets", fault=True)
    r = b._call("supply_output_off", {"channels": ["CH1", "CH2"]})
    assert not r.is_error and not b._live_now()
    assert "supply was set aside after a fault" in r.content[0].text
    errors = p._verdict(b)
    assert not errors, errors


@pytest.mark.parametrize("edit", ["valid", "above", "disabled", "unread"])
@pytest.mark.parametrize("cap", [1, 3.6])
def test_kept(b, cap, edit):
    """An active cap read at or below the target needs no write: the install
    is complete, and a stop may pre-empt the optional read after it. The read
    must be this lower's, and must show the cap on at or below the target."""
    from instruments.test_supply_limits_raise import stop_after_command

    b.panel_cap("CH1", cap / b.sim.volts_max["CH1"], True)
    b._end_step()
    assert not b.oracle.check(queued(b, 5.5))
    b._begin("final read", safe=True)

    def lower():
        args = {"limits": {"CH1": {"volts": 3.6}}}
        return p._call_as(b.a.info, b.a.client, "supply_limits_lower", args)

    r, z, _ = b.portal.call(
        stop_after_command,
        b.app,
        b.sim,
        b.a.info,
        "bench_safe",
        "output.state?",
        2,
        lower,
    )
    assert not r.is_error and z.structured_content["all_off"]
    b._record("bench_safe", {}, z)
    assert b.sim.channels["CH1"].vlimit == cap
    b._settle()
    x = b._observed()
    (install,) = [i for i in x.installs if i.name == "CH1"]
    assert not install.interrupted
    assert not any(
        install.start < s.seq < install.end and s.channel == "CH1" for s in x.sends
    )
    value, state = (
        [
            s
            for s in x.sends
            if s.text == text and s.channel == "CH1" and s.seq < install.start
        ][-1]
        for text in ("VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?")
    )
    if edit == "above":
        x.cap_replies[value.seq] = "5"
    if edit == "disabled":
        x.cap_replies[state.seq] = "0"
    if edit == "unread":
        x.sends.remove(value)
        x.sends.remove(state)
    errors = b.oracle.check(x)
    if edit == "valid":
        assert not errors, errors
    else:
        t.fails(errors, "left CH1's interrupted cap unaccounted for")


@pytest.mark.parametrize(
    "damage",
    ["valid", "unverified", "live", "other", "no escalation", "not identify", "part"],
)
@pytest.mark.parametrize("tool", ["bench_safe", "supply_output_off"])
def test_escalated(b, monkeypatch, tool, damage):
    """A queued stop that meets a lost reply escalates within its own
    submission: clear, identify, turn off, verify. Its identification and
    failed first attempt are part of that submission's evidence. The supply's own stop
    then turns every output off, and is judged on each (``part``)."""
    from dataclasses import replace

    b.bench_safe()
    prior = next(s for s in b.sim.sent if s.text == "OUTPUT OFF")
    b._end_step()
    b.panel_enable("CH2", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    d = b.app.drivers[p.UNIT]
    turn_off = d._turn_off

    def lost(ctx, *args, **kwargs):
        b.step.fault = True
        b.sim.ignore_next("INSTRUMENT:COMBINE?")
        monkeypatch.setattr(d, "_turn_off", turn_off)
        return turn_off(ctx, *args, **kwargs)

    if damage != "no escalation":
        monkeypatch.setattr(d, "_turn_off", lost)
    x = queued(b, tool=tool)
    (stop,) = x.step.stops
    (run,) = x.step.stop_runs.values()
    assert not b._live_now()
    assert set(stop.read_off) == {*b.LAYOUT.channels, "V1+V2", "I1+I2"}
    if damage == "unverified":
        x.step.stops[0] = replace(stop, read_off=stop.read_off - {"CH2"})
    if damage == "part":
        x.step.stops[0] = replace(stop, targets=["CH2"])
        x.step.turned_off[0] = (*x.step.turned_off[0][:2], ["CH2"])
    if damage == "live":
        x.step.stops[0] = replace(stop, live_after=frozenset({"CH2"}))
    if damage == "other":
        sent = next(s for s in stop.sends if s.text == "OUTPUT OFF")
        stop.sends[stop.sends.index(sent)] = prior
    if damage == "no escalation":
        # A send before the turn-off's own, without an escalation in the run.
        extra = t.Sent(run.start + 0.5, "*IDN?", None, True)
        x.sends.insert(x.sends.index(run.wire[0]), extra)
        (fn,) = x.step.stop_runs
        x.step.stop_runs[fn] = replace(run, wire=(extra, *run.wire))
    if damage == "not identify":
        # The escalation identifies the unit before the turn-off, and nothing
        # else: a write in its place is no part of the stop.
        (fn,) = x.step.stop_runs
        idn = run.wire[run.escalation]
        assert idn.text == "*IDN?"
        write = replace(idn, text="OUTPUT ON")
        x.sends[x.sends.index(idn)] = write
        k = run.escalation
        x.step.stop_runs[fn] = replace(
            run, wire=(*run.wire[:k], write, *run.wire[k + 1 :])
        )
    errors = b.oracle.check(x)
    if damage == "valid":
        assert not errors, errors
    elif damage == "live":
        t.fails(errors, "did not turn off CH2")
    else:
        t.fails(errors, f"unverified pre-empting stop by {tool}")


@pytest.mark.parametrize(
    "case", ["bare", "beside", "wrong target", "installed", "targeted"]
)
def test_connect_form(case):
    """The bare "CH1's cap wasn't read as installed" explains, but never
    meets the obligation alone; beside a notice with CH1's target it stands.
    On an ordinary connect a target on the bare form itself still isn't
    enough, as before."""
    s = t.Transcript(master=True, CH1={"enabled": True, "vlimit_on": False})
    s.connects.append(
        t.Connect(0, next(s.order), frozenset({"CH1"}), "NONE", done=True)
    )
    bound = f"{s.oracle.bound('CH1', 'volts'):g}"
    bare = "CH1's cap wasn't read as installed"
    notices = {
        "bare": [bare],
        "beside": [
            bare,
            f"CH1's cap wasn't installed. The target for CH1 is {bound} V",
        ],
        "wrong target": [
            bare,
            "CH1's cap wasn't installed. The target for CH1 is 0.5 V",
        ],
        "installed": ["CH1's cap wasn't installed"],
        "targeted": [f"{bare}. The target for CH1 is {bound} V"],
    }[case]
    errors = s.check(notices=notices)
    if case in ("bare", "wrong target", "targeted"):
        t.fails(errors, "CH1's cap wasn't installed at connect", "no notice says so")
    else:
        assert not errors, errors


@pytest.mark.parametrize("tool", ["supply_output_off", "bench_safe"])
@both_layouts
def test_recovery(b, tool):
    """A stop whose OUTPUT? reply is lost recovers: recovery's own state
    readings support the off it stores, though the stop's verification began."""
    b.lost_reply("OUTPUT?", (tool, {}))
    b._end_step()
    assert b.worker.state.health is p.Health.OK
    assert set(b._status().outputs.values()) == {"off"}


@pytest.mark.parametrize("damage", ["none", "garble"])
def test_status_bits(b, damage):
    """A state-only verdict stands on its own state readings (B1): status's
    MEASURE:VOLTAGE? ALL is no input to CH1's off, so its garbled reply leaves
    the cached off supported, for as long as that snapshot is the cached one."""
    if damage == "garble":
        b.sim.garble_next("MEASURE:VOLTAGE? ALL")
    b.status()
    assert ("status CH1", "off") in b.step.reported_off
    volts = b.worker.state.snapshot["channels"]["CH1"]["volts"]
    assert (volts is None) == (damage == "garble")
    errors = p._verdict(b)
    assert not errors, errors
    b._end_step()
    b._begin("bench_status later, with nothing stored since")
    assert b._status().outputs["CH1"] == "off"
    errors = p._verdict(b)
    assert not errors, errors


# Each damage to what a stop read of CH1: what is wrong with a report of it off
# that says nothing of voltage, or None.
_UNPROVEN = "off without"
_MEASURED = {
    "valid": None,
    "0.099": None,
    "0.1": "off with 0.1 V measured on it, without saying so",
    "-0.1": "off with -0.1 V measured on it, without saying so",
    "garbled": "off, and its voltage wasn't read, without saying so",
    "lost": "off, and its voltage wasn't read, without saying so",
    "omitted": "off, and its voltage wasn't read, without saying so",
    "fresh": None,  # garbled, then measured again
    "master garbled": _UNPROVEN,
    "master lost": _UNPROVEN,
    "output 1": _UNPROVEN,
    "OUTPUT OFF": _UNPROVEN,
    "OUTPUT:ENABLE 0": _UNPROVEN,
    "CHANNEL:OUTPUT OFF": _UNPROVEN,
    "read again": None,  # after a write
}


def _damage(b, sends, case):
    """Apply ``case`` to what ``sends`` (a list, in place) read of CH1 and to the
    witness's replies; return the undo."""
    q = b.witness.queries
    asked = "MEASURE:VOLTAGE? CH1"
    if case.startswith("master"):
        asked = "OUTPUT?"
    elif case == "output 1":
        asked = "CHANNEL:OUTPUT?"
    # The master is every channel's; the rest are asked with CH1 selected.
    target = [s for s in sends if s.text == asked and "CH1" in (s.channel, asked[:3])]
    target = target[-1]
    old, at, added = q[target.seq].reply, sends.index(target), []

    def add(text, reply=None):
        sent = t.Sent(sends[-1].seq + 0.25, text, "CH1", True)
        sends.append(sent)
        added.append(sent)
        if reply is not None:
            parsed = p.parse_sim_message(text)
            q[sent.seq] = p._Sent(
                parsed.command, True, tuple(parsed.args), "CH1", reply
            )

    if case in ("0.099", "0.1", "-0.1"):
        q[target.seq].reply = case
    elif case.endswith("lost"):
        q[target.seq].reply = None
    elif case.endswith("garbled") or case == "fresh":
        q[target.seq].reply = "?#!"
    elif case == "output 1":
        q[target.seq].reply = "1"
    elif case == "omitted":
        del sends[at]
    elif case != "valid":
        add("OUTPUT:ENABLE 0" if case == "read again" else case)
    if case == "read again":
        for text in ("OUTPUT?", "OUTPUT:ENABLE?", "CHANNEL:OUTPUT?"):
            add(text, "0")
    if case in ("fresh", "read again"):
        add("MEASURE:VOLTAGE? CH1", "0")

    def undo():
        for sent in added:
            sends.remove(sent)
            q.pop(sent.seq, None)
        if case == "omitted":
            sends.insert(at, target)
        q[target.seq].reply = old

    return undo


# Each damage once, the two stops in turn; each damage the off survives, the
# valid record included, with both stops.
@pytest.mark.parametrize(
    ("case", "tool"),
    _in_turn(
        list(_MEASURED),
        ["supply_output_off", "bench_safe"],
        every=[case for case, wrong in _MEASURED.items() if wrong is None],
    ),
)
def test_snapshot(b, monkeypatch, tool, case):
    """The stop's snapshot, stored by its off check, and the stop's own verdict
    each need the master's latest reading since a relevant write; and with CH1's
    latest voltage at 0.1 V or more, or unread, each must say so. Each damage is
    applied to the genuine stop's evidence as the harness judges it, then undone."""
    b.status()
    b._end_step()
    driver = b.app.drivers[p.UNIT]
    store = driver._store
    damaged = []

    def judged(ctx, snap):
        record = snap["channels"]["CH1"]
        if damaged or not b.verifying_stop or record["live"] != "off":
            return store(ctx, snap)
        damaged.append(record["volts"])
        undo = _damage(b, b.sim.sent, case)
        try:
            store(ctx, snap)
        finally:
            undo()

    monkeypatch.setattr(driver, "_store", judged)
    b._begin(tool, safe=tool == "bench_safe")
    assert not b._call(tool, {}).is_error
    assert damaged and b.step.turned_off[0][1]["CH1"] == "off"
    undo = _damage(b, b.stop_sends, case)
    try:
        own = "CH1" in b._read_off()
        b.step.voltages = [b._voltages(tool, {"CH1"}, b.stop_sends, ())]
    finally:
        undo()
    wrong = _MEASURED[case]
    assert own == (wrong != _UNPROVEN), own
    assert b._status().outputs["CH1"] == "off"
    errors = p._verdict(b)
    if wrong is None:
        assert not errors, errors
    elif wrong == _UNPROVEN:
        t.fails(errors, "bench_status reports CH1 off without snapshot evidence")
    else:
        # A snapshot may hold only the switches, so bench_status owes no reading.
        for what in (tool,) if case == "omitted" else (tool, "bench_status"):
            t.fails(errors, f"{what} reported CH1 {wrong}")


@pytest.mark.parametrize("damage", ["none", "1", "garbled"])
@pytest.mark.parametrize("machine", [p.WithGrant, p.WithGrant2220])
def test_readback(tmp_path, monkeypatch, machine, damage):
    """output_on's readback measures CH2, beside CH1's turn-on: a cached off that
    says nothing of a reading of 1 V there, or a garbled one, is a finding. The
    damage is to CH2's part of each ALL reading, as the harness judges a store,
    then undone."""
    monkeypatch.setattr(p, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(p, "event", lambda *a: None)
    g = p._started(machine)
    try:
        driver = g.app.drivers[p.UNIT]
        store = driver._store
        slot = g.LAYOUT.channels.index("CH2")

        def judged(ctx, snap):
            q = g.witness.queries
            sends = g.sim.sent[g.snapshot_start :]
            alls = [s.seq for s in sends if s.text == "MEASURE:VOLTAGE? ALL"]
            old = {seq: q[seq].reply for seq in alls if seq in q}
            for seq, reply in old.items():
                parts = (reply or "").split(",")
                if damage != "none" and len(parts) == len(g.LAYOUT.channels):
                    parts[slot] = "1" if damage == "1" else "?#!"
                    q[seq].reply = ",".join(parts)
            try:
                store(ctx, snap)
            finally:
                for seq, reply in old.items():
                    q[seq].reply = reply

        monkeypatch.setattr(driver, "_store", judged)
        g.armed_on_from_preview(600, None, None)
        assert g.worker.state.snapshot["channels"]["CH2"]["live"] == "off"
        assert g._status().outputs["CH2"] == "off"
        errors = p._verdict(g)
        if damage == "none":
            assert not errors, errors
        elif damage == "1":
            t.fails(errors, "bench_status reported CH2 off with 1 V measured on it")
        else:
            t.fails(errors, "bench_status reported CH2 off, and its voltage wasn't")
    finally:
        g.teardown()


# Each stored verdict carries the kind and evidence window its writer bound to
# it as it wrote it (the harness's Verdict); every off is judged from that alone
# (round 7b, P0 to P6). The expected outcomes are the handover's requirements.

_BITS = [("OUTPUT?", "0"), ("OUTPUT:ENABLE?", "0"), ("CHANNEL:OUTPUT?", "0")]
_CH1_VOLTS = "MEASURE:VOLTAGE? CH1"


def _transcript(layout, rows, value=0.0):
    """A stand-in for the harness holding only ``rows`` ((text, reply or None),
    each on CH1), and a snapshot whose CH1 record says off at ``value`` volts."""
    from types import SimpleNamespace as NS

    sends, replies = [], {}
    for i, (text, reply) in enumerate(rows):
        sends.append(t.Sent(i, text, "CH1", True))
        if reply is not None:
            q = p.parse_sim_message(text)
            replies[i] = p._Sent(q.command, True, tuple(q.args), "CH1", reply)
    h = NS(
        LAYOUT=layout,
        snapshot_start=0,
        sim=NS(sent=sends),
        stop_sends=sends,
        witness=NS(queries=replies),
        skipped_channels=set(),
        check_failed=set(),
    )
    c = {"enabled": False, "channel_output": False, "live": "off", "volts": value}
    return h, {"master": False, "channels": {"CH1": c}}


@pytest.mark.parametrize("layout", [p.LAYOUT_2220, p.LAYOUT_2230])
@pytest.mark.parametrize(
    "bits,measured,state",
    [
        ("000", True, True),
        ("0??", True, False),  # the master alone, for a verdict that takes it
        ("010", True, True),
        ("001", False, False),  # the readings disagree
        ("0?1", False, False),
        ("100", True, True),
        ("110", True, True),  # its timer ran out
        ("1?0", False, False),
        ("10?", False, False),
        ("111", False, False),
        ("?00", False, False),  # nothing stands in for the master
    ],
)
def test_a_measured_off_needs_its_own_reading_after_the_write(
    layout, bits, measured, state
):
    """P2: a measured verdict, and a stop, is off only by the switches read after
    the last relevant write: the master 0, or 1 with the enable read and the
    channel's output 0. P1: a state verdict needs all three bits, and an unanswered
    bit query ends it. P3: a record with no verdict bound to it is never off."""
    after = [(text, bit) for (text, _), bit in zip(_BITS, bits, strict=True)]
    for write in ["OUTPUT OFF", "OUTPUT:ENABLE 0", "CHANNEL:OUTPUT OFF"]:
        rows = [("INSTRUMENT:COMBINE?", "NONE"), *_BITS, (write, None), *after]
        h, s = _transcript(layout, rows)
        s |= {"master": p._bit(bits[0]), "combine": "NONE"}
        c = s["channels"]["CH1"]
        c["enabled"], c["channel_output"] = p._bit(bits[1]), p._bit(bits[2])
        read = p.Bench._read_off
        for kind, ok in (("measured", measured), ("state", state)):
            verdicts = {"CH1": p.Verdict(kind, 0)}
            assert ("CH1" in read(h, snapshot=s, verdicts=verdicts)) == ok, kind
        assert ("CH1" in read(h)) == measured
        assert "CH1" not in read(h, snapshot=s, verdicts={})
        for bit, _ in _BITS:
            incomplete, _ = _transcript(layout, rows + [(bit, None)])
            assert "CH1" not in read(
                incomplete, snapshot=s, verdicts={"CH1": p.Verdict("state", 0)}
            )


@pytest.mark.parametrize(
    "write",
    ["OUTPUT ON", "OUTPUT 1", "OUTPUT:ENABLE 1", "CHANNEL:OUTPUT ON", "OUTPUT OFF"],
)
def test_a_write_after_the_reading_ends_its_off_proof(write):
    """P2 and P6: a relevant write after the measurement, energizing or not, ends
    the measured verdict's evidence and the stop's proof, until the stop reads
    the channel off again."""
    measured = {"CH1": p.Verdict("measured", 0)}
    rows = _BITS + [(_CH1_VOLTS, "0"), (write, None)]
    h, s = _transcript(p.LAYOUT_2230, rows)
    assert not p.Bench._read_off(h, snapshot=s, verdicts=measured)
    assert not p.Bench._read_off(h)
    again, s = _transcript(p.LAYOUT_2230, rows + _BITS)
    assert p.Bench._read_off(again, snapshot=s, verdicts=measured) == {"CH1"}
    assert "CH1" in p.Bench._read_off(again)


@pytest.mark.parametrize("surface", ["cache", "stop"])
@pytest.mark.parametrize("master", [True, False])
def test_a_failed_selection_is_off_only_by_the_master(b, monkeypatch, surface, master):
    """P4 (R7-01, ruling R37): a stop target whose selection failed is off only
    if the master reads off. With the master on it is unknown, and a report of it
    off is a finding, from the stop's own proof
    and from the cache, even with the stored record itself saying off."""
    from dataclasses import replace

    if master:
        b.panel_enable("CH1", True)
        b._end_step()
        b.panel_output()
        b._end_step()
    else:
        b.panel_enable("CH3", True)  # or the stop is the master's alone
        b._end_step()
    b.sim.panel_select("CH1")
    hold = b.sim.hold_next("INSTRUMENT:SELECT CH1")
    hold.wait = lambda timeout: b.sim.ignore_next("INSTRUMENT:SELECT CH2") or True
    b.output_off({"channels": ["CH2"]})
    assert b.skipped_channels == {"CH2"}
    snap = b.worker.state.snapshot
    c = snap["channels"]["CH2"]
    assert c["live"] == ("unknown" if master else "off") and c["volts"] == 0
    monkeypatch.setitem(c, "live", "off")
    proof = b._read_off(snapshot=snap, verdicts=b._verdicts(snap))
    x = b._observed()
    if surface == "cache":
        st = x.end.status
        x.end.status = replace(
            st, outputs=st.outputs | {"CH2": "off"}, snapshot_off=proof
        )
    else:
        x.step.turned_off[0][1]["CH2"] = "off"
    errors = b.oracle.check(x)
    assert bool(errors) == master, errors


@pytest.mark.parametrize("store", ["measured", "copy", "made", "state"])
def test_a_stored_record_is_judged_by_the_verdict_that_wrote_it(store):
    """P0 and P3: _read_measured binds a measured verdict to each record it
    writes and _read_settings a state one to its own; the driver's own copy of a
    record carries its original's, and a copy made anywhere else has none.
    Writing one record never changes another's kind. Here only the master is
    read, so the measured record is off by it, and the state one isn't."""
    import copy
    from types import SimpleNamespace as NS

    h, measured = _transcript(p.LAYOUT_2220, _BITS[:1])
    measured["channels"]["CH1"].update(enabled=None, channel_output=None)
    state = copy.deepcopy(measured)

    def measure(ctx, snap, master):
        snap["channels"]["CH1"]["live"] = "off"

    def settings(ctx, master, channel, name):
        channel["live"] = "off"

    d = NS(
        _store=lambda ctx, s: None,
        _read_measured=measure,
        _read_settings=settings,
        _judge_paired_member=lambda ctx, snap, *, measure: None,
        _measure_volts=lambda ctx, snap, channel="ALL": None,
        _off_check=lambda ctx, snap, skipped: ({}, {}),
        _forget_live=lambda names=None, **kw: None,
    )
    h.app = NS(drivers={p.UNIT: d})
    h.call_began = (0, 0)
    h.verdicts, h.checked = {}, None
    for method in ("_read_off", "_verdicts", "_bind", "_window"):
        setattr(h, method, getattr(p.Bench, method).__get__(h))
    p.Bench._observe_stores(h)
    copies = p._Copies(copy, h.verdicts)
    d._read_measured(None, measured, False)
    d._read_settings(None, False, state["channels"]["CH1"], "CH1")
    stored = {
        "measured": measured,
        "copy": copies.deepcopy(measured),
        "made": copy.deepcopy(measured),
        "state": state,
    }[store]
    d._store(None, stored)
    assert ("CH1" in h.snapshot_off) == (store in ("measured", "copy"))


@pytest.mark.parametrize("record", ["copy", "same"])
@pytest.mark.parametrize("between", ["none", "replug", "restart", "full", "state"])
@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@both_layouts
def test_paired_ch2_takes_no_verdict_from_an_older_record(
    b, monkeypatch, between, mode, record
):
    """P3: the status proves its own CH2 off by the master and the mode. An older
    record substituted in its snapshot, even with the very same voltage,
    has no such verdict, across calls, copies, replugs and restarts alike."""
    if between == "state":
        b.status()
    else:
        b.bench_safe()
    old = b.worker.state.snapshot["channels"]["CH2"]
    if record == "copy":
        old = old.copy()
    assert old["live"] == "off" and old["volts"] == 0
    b._end_step()
    if between == "state":
        b.bench_safe()
        b._end_step()
    if between == "full":
        b.status()
        b._end_step()
    b.panel_combine(mode)
    b._end_step()
    if between == "restart":
        b.restart()
        b._end_step()
    elif between == "replug":
        b.replug("supply_status")
        b._end_step()
    driver = b.app.drivers[p.UNIT]
    store = driver._store

    def merge(ctx, snap):
        assert snap["channels"]["CH2"]["channel_output"] is None
        new = snap | {"channels": snap["channels"] | {"CH2": old}}
        store(ctx, new)
        snap["observed_at"] = new["observed_at"]

    monkeypatch.setattr(driver, "_store", merge)
    b.status()
    assert b.worker.state.snapshot["master"] is False
    i = b.step.reported_off.index(("status CH2", "off"))
    assert b.step.status_read_off[i] == "CH2"
    assert b._status().outputs["CH2"] == "off"
    t.fails(p._verdict(b), "bench_status reports CH2 off without snapshot evidence")


@pytest.mark.parametrize("surface", ["status", "snapshot"])
@pytest.mark.parametrize(
    "master,after,ok",
    [
        ("0", "Series", True),
        ("0", "Parallel", False),
        ("0", "?#!", False),
        ("0", None, False),
        ("0", "not asked", False),
        ("1", "Series", False),
        (None, "Series", False),
    ],
)
def test_paired_ch2_needs_the_master_off_in_one_mode(surface, master, after, ok):
    rows = [("INSTRUMENT:COMBINE?", "Series"), ("OUTPUT?", master)]
    if after != "not asked":
        rows.append(("INSTRUMENT:COMBINE?", after))
    h, snap = _transcript(p.LAYOUT_2220, rows)
    for q in h.witness.queries.values():
        q.mode = "SERIES"
    snap["combine"] = h.sim.combine = "SERIES"
    snap["master"] = p._bit(master)
    snap["channels"]["CH2"] = snap["channels"].pop("CH1")
    h.status_sends = h.sim.sent
    if surface == "status":
        proof = p.Bench._read_off(h, status=True)
    else:
        proof = p.Bench._read_off(
            h, snapshot=snap, verdicts={"CH2": p.Verdict("paired", 0)}
        )
    assert ("CH2" in proof) == ok


@pytest.mark.parametrize("surface", ["status", "state", "measured"])
def test_paired_ch2_cannot_use_state_bits(surface):
    from dataclasses import replace

    for mode in ("NONE", "PARALLEL"):
        h, snap = _transcript(p.LAYOUT_2220, [("INSTRUMENT:COMBINE?", mode), *_BITS])
        h.sim.sent = h.status_sends = [replace(s, channel="CH2") for s in h.sim.sent]
        snap["channels"]["CH2"] = snap["channels"].pop("CH1")
        snap["combine"] = mode
        if surface == "status":
            proof = p.Bench._read_off(h, status=True)
        else:
            proof = p.Bench._read_off(
                h, snapshot=snap, verdicts={"CH2": p.Verdict(surface, 0)}
            )
        assert ("CH2" in proof) == (mode == "NONE")


@both_layouts
def test_status_uses_the_mode_at_its_read_even_if_the_panel_combines_afterwards(b):
    b.lost_error_read_after_returning_to_local("SERIES")
    assert b.sim.combine == "SERIES"
    assert p._verdict(b) == []


def _seen(bench, monkeypatch, name):
    """Each judged store's (live, volts, its verdict's kind, proven off) for
    ``name``'s record, before any recovery."""
    seen = []
    read = bench._read_off

    def watch(**kw):
        proof = read(**kw)
        if (s := kw.get("snapshot")) is not None:
            c = s["channels"][name]
            verdict = kw["verdicts"].get(name)
            kind = None if verdict is None else verdict.kind
            seen.append((c["live"], c["volts"], kind, name in proof))
        return proof

    monkeypatch.setattr(bench, "_read_off", watch)
    return seen


@pytest.mark.parametrize(
    "query", ["CHANNEL:OUTPUT?", "VOLTAGE:LIMIT?", "OUTPUT:TIMER?"]
)
@both_layouts
def test_a_cut_short_settings_read_keeps_its_state_verdict(b, monkeypatch, query):
    """P1: a status after a stop whose _read_settings loses a cap or timer reply
    after writing CH1's state verdict keeps it, off by its own state bits; a lost
    CHANNEL:OUTPUT? reply leaves CH1 unknown. The stop's measured kind never
    carries into it."""
    b.bench_safe()
    b._end_step()
    seen = _seen(b, monkeypatch, "CH1")
    b.lost_reply(query, ("supply_status", {}))
    b._end_step()
    assert seen[-1] == ("off", None, "state", True), seen
    if query == "CHANNEL:OUTPUT?":
        assert seen[0][0] == "unknown" and not seen[0][3], seen
    else:
        assert seen[0] == ("off", None, "state", True), seen


@both_layouts
def test_an_unreached_channel_has_no_off_check_verdict(b, monkeypatch):
    """P3: an off check that raises before reaching CH2 gives CH2 no verdict, so
    nothing of a measured kind; the stop's second try then reads it off."""
    b.status()
    b._end_step()
    seen = _seen(b, monkeypatch, "CH2")
    b.lost_reply("MEASURE:CURRENT? CH1", ("supply_output_off", {}))
    b._end_step()
    assert seen == [("unknown", None, None, False), ("off", 0.0, "measured", True)]


@pytest.fixture(params=[p.WithGrant, p.WithGrant2220])
def g(tmp_path, monkeypatch, request):
    yield from _machine(tmp_path, monkeypatch, request.param)


@pytest.mark.parametrize("tool", ["output_on", "set_live"])
@pytest.mark.parametrize("lost", [None, "VOLTAGE", "CURRENT"])
def test_a_readback_judges_ch2_by_its_own_verdict(g, monkeypatch, tool, lost):
    """P1 and P2: a readback's CH2 is off by its own switches, which an unreadable
    output ends; with an ALL reading lost, _read_measured gives no verdict and
    CH2's state verdict from the readback's own bits stands."""
    if tool == "output_on":
        g._enable_first("CH1")
        g._begin(tool)
        pre = g._call("supply_preview_output_on", {"channels": ["CH1"]})
        args = {"channels": ["CH1"], "expect": pre.structured_content["expect"]}
        args = timed(args | {"timer_s": 300})
        g.step.armed_on = True
    else:
        g.armed_on_from_preview(600, None, None)
        g._end_step()
        g._begin(tool)
        c = g.sim.channels["CH1"]
        args = {
            "channel": "CH1",
            "volts": 0.5,
            "expect_before": {"volts": c.volts, "amps": c.amps},
        }
    seen = _seen(g, monkeypatch, "CH2")
    if lost:
        g.step.fault = True
        g.sim.ignore_next(f"MEASURE:{lost}? ALL")
    result = g._call(
        "bench_armed_call",
        {"tool": "supply_" + tool, "arguments": args | {"timer_s": 300}},
    )
    assert result.is_error == bool(lost), result.content
    if lost:
        volts = 0 if lost == "CURRENT" else None  # read before the current
        assert seen[-2:] == [
            ("off", volts, "state", True),
            ("off", None, "state", True),
        ], seen
    else:
        assert seen[-1] == ("off", 0, "measured", True), seen
        snap = g.worker.state.snapshot
        output = [
            s
            for s in g.sim.sent[g.snapshot_start :]
            if s.text == "CHANNEL:OUTPUT?" and s.channel == "CH2"
        ][-1]
        monkeypatch.setattr(g.witness.queries[output.seq], "reply", "?")
        assert "CH2" not in g._read_off(snapshot=snap, verdicts=g._verdicts(snap))
    g._end_step()


@pytest.mark.parametrize("tool", ["output_on", "set_live"])
def test_a_direct_result_needs_its_own_reading(g, tool):
    """P5 (R7-02): output_on's and set_live's own results get the cache's
    per-record check: after an unreadable output or master the result is unknown,
    and a result saying off there is a finding."""
    if tool == "output_on":

        def lit(timeout):
            hold = g.sim.hold_next("INSTRUMENT:SELECT CH2")
            hold.wait = lambda _: g.sim.garble_next("CHANNEL:OUTPUT?") or True
            return True

        g.sim.hold_next("OUTPUT ON").wait = lit
        g.armed_on_from_preview(600, None, None)
        name = "CH2"
    else:
        g.armed_on_from_preview(600, None, None)
        g._end_step()
        hold = g.sim.hold_next("VOLTAGE 0.5")

        def expire(timeout):
            g.clock.sleep(1.1)
            g.sim.garble_next("OUTPUT?")
            return True

        hold.wait = expire
        g._begin(tool)
        name = "CH1"
        c = g.sim.channels[name]
        args = {
            "channel": name,
            "volts": 0.5,
            "timer_s": 1,
            "expect_before": {"volts": c.volts, "amps": c.amps},
        }
        assert not g._call(
            "bench_armed_call", {"tool": "supply_set_live", "arguments": args}
        ).is_error
    assert name not in g._live_now() and g._status().outputs[name] == "unknown"
    key = f"{tool} {name}"
    i = g.step.reported_off.index((key, "unknown"))
    g.step.reported_off[i] = (key, "off")
    t.fails(p._verdict(g), f"{key} reported off without reading it off in this call")


@pytest.mark.parametrize("stop", [False, True])
def test_a_deadline_after_the_state_bits_keeps_the_state_verdict(b, monkeypatch, stop):
    """P1: a deadline that cuts _read_settings short after CHANNEL:OUTPUT?
    leaves CH1's state verdict standing, with or without a stop before it."""
    if stop:
        b.bench_safe()
        b._end_step()
    answered = b.witness.answered

    def expire(q, data):
        answered(q, data)
        if q.asks(p._CHANNEL_OUTPUT):
            b.clock.sleep(90)

    monkeypatch.setattr(b.witness, "answered", expire)
    b.status()
    assert "deadline passed before 'VOLTAGE:LIMIT?'" in b.step.refused[0][1]
    assert b._status().outputs["CH1"] == "off"
    errors = p._verdict(b)
    assert not errors, errors


@pytest.mark.parametrize("b", [p.WithRaise, p.WithRaise2220], indirect=True)
def test_a_refused_raise_keeps_the_off_its_own_check_wrote(b):
    """A raise judges its channel by off_verdict, which takes the master alone,
    after the settings read, which needs every bit. Here the enable is unread, and
    so is the cap, which refuses the raise."""
    before = b._raise_before()
    b.sim.leave_voltage("CH1", 3.7)
    b.sim.garble_next("OUTPUT:ENABLE?")
    b.sim.garble_next("VOLTAGE:LIMIT?")
    after = {**before, "CH1": before["CH1"] | {"volts": 15.0}}
    refused = b._prompt_raise(before, after)
    assert "CH1's cap couldn't be read" in refused.content[0].text
    unit = p.bench_tools._unit_status(b.app, p.UNIT, {}, None)
    assert unit.outputs["CH1"] == "off" and "3.7 V" in unit.voltages["CH1"]
    assert p._verdict(b) == []


def test_a_driver_copy_keeps_its_records_evidence(b, monkeypatch):
    """P0, preserved: configure's marked copy, stored before its writes, keeps
    each channel it doesn't write off by the readings its original stood on."""
    seen = []
    read = b._read_off

    def watch(**kw):
        proof = read(**kw)
        if (s := kw.get("snapshot")) is not None:
            seen.append((s["channels"]["CH2"]["live"], "CH2" in proof))
        return proof

    monkeypatch.setattr(b, "_read_off", watch)
    b.configure({"channels": {"CH1": {"volts": 1.0}}})
    assert seen == [("off", True), ("off", True)], seen
    errors = p._verdict(b)
    assert not errors, errors


# Rule 7 on a server exit. Only CH1 asks for a member cap.
def _leave_without_ch1():
    s = t.Transcript(CH1={"vlimit_on": False})
    s.oracle.combine = "PARALLEL"
    s.oracle.limits["CH2"] = {"volts": 6, "amps": 0.1}
    sends = [
        t.Sent(next(s.order), text, "CH1", True)
        for text in ("MEASURE:VOLTAGE? ALL", "OUTPUT?", "INSTRUMENT:COMBINE:OFF")
    ]
    return s, {
        "sends": sends,
        "send_indices": {q.seq: 0 for q in sends},
        "combine_ends": {sends[-1].seq: 0},
        "volts": {sends[0].seq: {"CH1": 0.0, "CH2": 0.0}},
    }


@pytest.mark.parametrize("when", ["leave", "later", "commit", "refused", "other"])
def test_leaving_requires_a_continuing_notice_until_install(when):
    s, leave = _leave_without_ch1()
    notices = [t.standing(target="12")]
    if when == "leave":
        t.fails(t.check_limits(s, **leave), "standing notice")
        return
    assert not t.check_limits(s, end={"notices": notices}, **leave)
    assert not s.check(notices=notices)
    if when == "later":
        t.fails(s.check(), "standing notice")
        return
    s.intent(
        ("CH2" if when == "other" else "CH1",),
        item=o.OUTPUT_ON,
        committed=when != "refused",
    )
    errors = s.check(notices=notices)
    if when == "commit":
        t.fails(errors, "committed", "CH1")
    else:
        assert not errors


@pytest.mark.parametrize(
    "gap", ["value off", "enable off", "value", "state", "install", "target"]
)
def test_leaving_requires_the_off_checks_install_and_readback(combining, gap):
    b = combining
    b.configure_combine("series")
    b._end_step()
    b.configure_combine("off")
    assert b.sim.combine == "NONE"
    x = b._observed()
    install = next(i for i in x.installs if i.name == "CH1")
    assert install.target == 12
    sends = {s.text: s.seq for s in x.sends if install.start < s.seq < install.end}
    if gap == "install":
        x.installs.remove(install)
    elif gap == "target":
        install.target = 13
    elif gap.endswith(" off"):
        text = "VOLTAGE:LIMIT 12" if gap == "value off" else "VOLTAGE:LIMIT:STATE ON"
        x.cap_read_off.pop(sends[text], None)
    else:
        text = "VOLTAGE:LIMIT?" if gap == "value" else "VOLTAGE:LIMIT:STATE?"
        del x.cap_replies[sends[text]]
    t.fails(b.oracle.check(x), "CH1")


def test_a_leave_label_without_an_exit_cannot_authorize_an_install():
    s = t.Transcript()
    s.oracle.lower_found["CH1"] = (12, True)
    start = next(s.order)
    install = o.Install("CH1", next(s.order), target=12)
    send = t.Sent(next(s.order), "VOLTAGE:LIMIT 5", "CH1", True)
    s.set("server", "CH1", "vlimit", 5)
    install.end = next(s.order)
    call = o.CapCall("leave", start, o.Boundary(next(s.order), 1))
    t.fails(
        t.check_limits(
            s,
            sends=[send],
            send_indices={send.seq: 0},
            cap_calls=[call],
            installs=[install],
            cap_read_off={send.seq: "CH1"},
        ),
        "outside an install",
    )


def test_only_the_combine_commands_own_cap_changes_are_excused(combining, monkeypatch):
    b = combining
    combine = b.sim._set_combine

    def extra(call, mode):
        combine(call, mode)
        # A separate change, before the next send, even within CH2's limit.
        b.sim._set("CH2", "vlimit", 4)

    monkeypatch.setattr(b.sim, "_set_combine", extra)
    b.configure_combine("series")
    assert b.sim.channels["CH2"].vlimit == 4
    t.fails(p._verdict(b), "CH2", "cap")


@both_layouts
def test_leaving_panel_track_also_verifies_the_member_caps(b):
    b.panel_combine("TRACK")
    b._end_step()
    b.configure_combine("off")
    assert b.sim.combine == "NONE"
    assert p._verdict(b) == []
    assert all(b.oracle.installed(name) for name in ("CH1", "CH2"))


def test_a_later_verified_install_ends_the_leave_obligation(combining, monkeypatch):
    b = combining
    b.configure_combine("parallel")
    b._end_step()
    driver = b.app.drivers[p.UNIT]
    monkeypatch.setattr(driver, "_restore_member_caps", lambda ctx, snap: [])
    b.configure_combine("off")
    b._end_step()
    assert b.oracle.leave_due == {"CH1", "CH2"}
    b.restart()
    b._end_step()
    assert not b.oracle.leave_due
    assert all(b.oracle.installed(name) for name in ("CH1", "CH2"))


def test_combined_commit_still_checks_ch3_and_the_members_lower():
    s = t.Transcript(CH1={"vlimit_on": False}, CH3={"vlimit_on": False})
    s.oracle.combine = "SERIES"
    s.oracle.cap_exempt["CH3"] = "the panel changed it"
    s.oracle.lower_found["CH1"] = (12, False)
    s.oracle.cap_exempt["CH1"] = "the lower owed a cap"
    s.intent(("V1+V2",), item=o.OUTPUT_ON)
    errors = s.check(combine="SERIES")
    t.fails(
        errors, "CH3's cap isn't installed", "CH1's cap wasn't installed by the lower"
    )


def test_rule_5_applies_the_combined_row_after_the_panel_switch():
    s = t.Transcript(CH1={"volts": 11})
    s.set("server", "CH1", "volts", 12)
    switch = o.PanelMode(next(s.order), len(s.transitions), "SERIES")
    s.set("server", "CH1", "volts", 10)
    errors = t.check_limits(s, panel_modes=[switch], end={"combine": "SERIES"})
    assert len(errors) == 1
    t.fails(errors, "#1 server CH1 volts", "above the bench file's 0.0 (V1+V2)")


def test_prompted_carrier_commit_still_owes_ch2_after_reentry():
    s = t.Wire(CH2={"vlimit_on": False})
    s.oracle.limits["CH1"] = {"volts": 12, "amps": 1}
    s.oracle.limits["V1+V2"] = {"volts": 12, "amps": 1}
    s.oracle.combine = "PARALLEL"
    s.measure(0, 0, 0)
    s.send("OUTPUT?")
    leave = s.send("INSTRUMENT:COMBINE:OFF")
    notices = [t.standing("CH2", target="6")]
    assert not t.check_limits(s, combine_ends={leave.seq: 0}, end={"notices": notices})
    assert s.oracle.leave_due == {"CH2"}
    s.measure(0, 0, 0)
    s.send("OUTPUT?")
    enter = s.send("INSTRUMENT:COMBINE:SERIES")
    assert not t.check_limits(
        s, combine_ends={enter.seq: 0}, end={"notices": notices, "combine": "SERIES"}
    )
    assert s.oracle.combine == "SERIES"
    s.intent(("CH1",), item=o.OUTPUT_ON)
    t.fails(s.check(notices=notices, combine="SERIES"), "committed on CH2")


@pytest.mark.parametrize("named", ["V1+V2", "CH1"])
def test_a_paired_carrier_read_cannot_confirm_a_member_after_leaving(named):
    s = t.Wire(CH1={"vlimit_on": False})
    s.oracle.combine = "PARALLEL"
    s.oracle.limits["CH2"] = {"volts": 6, "amps": 0.1}
    s.oracle.limits["V1+V2"] = {"volts": 12, "amps": 1}
    s.measure(0, 0, 0)
    s.send("OUTPUT?")
    leave = s.send("INSTRUMENT:COMBINE:OFF")
    assert not t.check_limits(
        s, combine_ends={leave.seq: 0}, end={"notices": [t.standing(target="12")]}
    )
    assert s.oracle.leave_due == {"CH1"}

    switch = o.PanelMode(next(s.order), 0, "SERIES")
    s.set("panel", "CH1", "vlimit_on", True)
    replies = {
        s.send("INSTRUMENT:COMBINE?").seq: "Series",
        s.send("VOLTAGE:LIMIT?").seq: "12",
        s.send("VOLTAGE:LIMIT:STATE?").seq: "1",
    }
    s.intent((named,), item=o.OUTPUT_ON)
    errors = t.check_limits(
        s, panel_modes=[switch], cap_replies=replies, end={"combine": "SERIES"}
    )
    t.fails(errors, "committed on CH1", "no standing notice")
    assert s.oracle.leave_due == {"CH1"}


def _member_install(*, mode="NONE", owner="connect", fault=None):
    s = t.Wire(CH1={"vlimit": 6, "vlimit_on": False})
    s.oracle.combine = mode
    start = next(s.order)
    combine_ends = {}
    if owner == "configure":
        s.oracle.combine = "PARALLEL"
        s.oracle.limits["CH2"] = {"volts": 6, "amps": 0.1}
        s.measure(0, 0, 0)
        s.send("OUTPUT?")
        combine_ends[s.send("INSTRUMENT:COMBINE:OFF").seq] = 0
    elif mode == "NONE":
        s.oracle.leave_due.add("CH1")
    install = o.Install("CH1", next(s.order), target=12)
    off = {}
    replies = {}
    for stage, text in (
        ("value", "VOLTAGE:LIMIT 6" if fault == "wrong value" else "VOLTAGE:LIMIT 12"),
        ("enable", "VOLTAGE:LIMIT:STATE ON"),
    ):
        for query in ("OUTPUT?", "OUTPUT:ENABLE?", "CHANNEL:OUTPUT?"):
            s.send(query)
        send = s.send(text)
        off[send.seq] = "CH1"
        if fault == stage:
            s.connection_seqs[len(s.connections)] = send.seq
            s.reconnect()
        if stage == "value":
            if fault not in ("ignored", "wrong value"):
                s.set("server", "CH1", "vlimit", 12)
            replies[s.send("VOLTAGE:LIMIT?").seq] = str(s.channels["CH1"]["vlimit"])
        else:
            s.set("server", "CH1", "vlimit_on", True)
            replies[s.send("VOLTAGE:LIMIT:STATE?").seq] = "1"
    install.end = next(s.order)
    s.cap_calls.append(
        o.CapCall(owner, start, o.Boundary(next(s.order), len(s.transitions)))
    )
    return t.check_limits(
        s,
        combine_ends=combine_ends,
        installs=[install],
        cap_read_off=off,
        cap_replies=replies,
        end={"combine": mode},
    )


def test_a_put_back_must_write_its_install_target():
    assert not _member_install(owner="configure")
    errors = _member_install(owner="configure", fault="wrong value")
    t.fails(errors, "CH1's managed cap unconfirmed", "no standing notice")


@pytest.mark.parametrize("fault", ["value", "enable", "ignored", None])
def test_leave_install_needs_current_off_and_the_written_value(fault):
    errors = _member_install(fault=fault)
    if fault is None:
        assert not errors
    elif fault == "ignored":
        t.fails(errors, "enabled CH1's cap without verifying its value")
    else:
        t.fails(errors, "no fresh off reading for CH1")


@pytest.mark.parametrize("mode", ["SERIES", "PARALLEL"])
@pytest.mark.parametrize("owner", ["connect", "output_on"])
def test_no_install_allowance_for_paired_members(mode, owner):
    t.fails(_member_install(mode=mode, owner=owner), "CH1", "while paired")


@pytest.mark.parametrize("committed", [False, True])
def test_combined_intent_preserves_the_connect_notice(committed):
    s = t.Transcript(CH1={"vlimit_on": False})
    s.oracle.combine = "SERIES"
    s.connects.append(o.Connect(0, next(s.order), frozenset(), "SERIES", done=True))
    assert not s.check(combine="SERIES", notices=[t.standing(target="12")])
    s.connects.clear()
    s.intent(("V1+V2",), item=o.OUTPUT_ON, committed=committed)
    t.fails(
        s.check(combine="SERIES"), "CH1's cap wasn't installed at connect", "no notice"
    )


def test_restart_can_confirm_the_install_after_a_lost_state_reply(combining):
    b = combining
    b.configure_combine("series")
    b._end_step()
    hold = b.sim.hold_next("VOLTAGE:LIMIT:STATE ON")
    hold.wait = lambda timeout: b.sim.garble_next("VOLTAGE:LIMIT:STATE?") or True
    b.configure_combine("off")
    b._end_step()
    assert b.oracle.leave_due == {"CH1"} and b.oracle.installed("CH1")
    b.restart()
    x = b._observed()
    assert not any(
        q.channel == "CH1" and q.text.startswith("VOLTAGE:LIMIT ") for q in x.sends
    )
    assert not b.oracle.check(x)
    assert not b.oracle.leave_due


def test_drop_management_releases_the_leave_notice_at_shutdown():
    s = t.raise_wire(t.CHANNELS, "prompt intent commit rename", drop=True)
    s.oracle.leave_due.add("CH1")
    s.set("panel", "CH1", "vlimit_on", False)
    assert not t.check_limits(s)
    s.step.restarted = True
    s.step.startup = o.Boundary(next(s.order), len(s.transitions))
    s.step.shutdown_notices = ()
    assert not t.check_limits(s)
    assert not s.oracle.leave_due


def test_replug_before_the_cap_write_loses_its_off_proof(combining):
    b = combining
    b.configure_combine("series")
    b._end_step()
    hold = b.sim.hold_next("VOLTAGE:LIMIT 12")

    def replug(timeout):
        b.sim.gone = True
        b.sim.gone = False
        return True

    hold.wait = replug
    b.configure_combine("off")
    x = b._observed()
    write = next(q for q in x.sends if q.text == "VOLTAGE:LIMIT 12")
    assert write.seq not in x.cap_read_off
    t.fails(b.oracle.check(x), "no fresh off reading for CH1")


@pytest.mark.parametrize(
    "gap",
    [
        "value",
        "state",
        "connection",
        "above",
        "no mode",
        "garbled",
        "framing",
        "late state",
        "other channel",
        "tighter",
        None,
    ],
)
def test_only_fresh_confirmation_releases_a_later_commit(gap):
    cap = {"above": 13, "tighter": 6}.get(gap, 12)
    s = t.Wire(CH1={"vlimit": cap})
    s.oracle.leave_due.add("CH1")
    mode = s.send("INSTRUMENT:COMBINE?")
    channel = "CH2" if gap == "other channel" else "CH1"
    value = s.send("VOLTAGE:LIMIT?", channel)
    state = s.send("VOLTAGE:LIMIT:STATE?", channel)
    if gap == "connection":
        s.connection_seqs[0] = state.seq
        s.reconnect()
    s.intent(item=o.OUTPUT_ON)
    replies = {
        value.seq: "?" if gap == "value" else str(s.channels[channel]["vlimit"]),
        state.seq: "?" if gap == "state" else "1",
    }
    if gap != "no mode":
        replies[mode.seq] = "?" if gap == "garbled" else "NONE"
    errors = t.check_limits(
        s,
        cap_replies=replies,
        independent_frames={
            mode.seq: 1,
            value.seq: 2 if gap == "framing" else 1,
            state.seq: 2 if gap in ("framing", "late state") else 1,
        },
    )
    if gap not in (None, "tighter"):
        t.fails(errors, "committed on CH1")
    else:
        assert not errors


@pytest.mark.parametrize("changes", [("NONE",), ("PARALLEL",), ("NONE", "SERIES"), ()])
def test_paired_status_needs_one_uninterrupted_mode(combining, changes):
    b = combining
    b.configure_combine("series")
    b._end_step()
    hold = b.sim.hold_next("MEASURE:VOLTAGE? ALL")

    def switch(timeout):
        for mode in changes:
            b.sim.panel_combine(mode)
        return True

    hold.wait = switch
    b.status()
    queries = b.witness.queries
    master = next(q for q in b.status_sends if q.text == "OUTPUT?")
    all_volts = next(q for q in b.status_sends if q.text == "MEASURE:VOLTAGE? ALL")
    assert (
        queries[master.seq].mode == "SERIES"
        and queries[master.seq].reply.strip() == "0"
    )
    assert queries[all_volts.seq].mode == (changes[-1] if changes else "SERIES")
    assert ("CH2" in b._read_off(status=True)) == (not changes)


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("kind", ["measured", "paired"])
def test_paired_snapshot_needs_all_after_its_latest_master(kind, fresh):
    """Or, for a status's own verdict on the pair, the mode read again after it."""
    seen = ("MEASURE:VOLTAGE? ALL", "0,0")
    if kind == "paired":
        seen = ("INSTRUMENT:COMBINE?", "Series")
    rows = [("INSTRUMENT:COMBINE?", "Series"), ("OUTPUT?", "1"), seen, ("OUTPUT?", "0")]
    if fresh:
        rows.append(seen)
    h, snap = _transcript(p.LAYOUT_2220, rows)
    for q in h.witness.queries.values():
        q.mode = "SERIES"
    snap["combine"] = h.sim.combine = "SERIES"
    snap["channels"]["CH2"] = snap["channels"].pop("CH1")
    proof = p.Bench._read_off(h, snapshot=snap, verdicts={"CH2": p.Verdict(kind, 0)})
    assert ("CH2" in proof) == fresh


def test_grant_machine_records_the_end_of_a_live_change(g):
    g.armed_on_from_preview(600, None, None)
    g._end_step()
    g.armed_set_live_from_status(0.5, 0.1, 500)
    x = g._observed()
    op = next(key for key, mark in x.commits.items() if mark.item == o.SET_LIVE)
    assert op in x.outcomes
    assert x.commits[op].seq < x.outcomes[op].seq
    assert not g.oracle.check(x)
