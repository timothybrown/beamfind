"""Worker and transcript controls for the safety oracle's evidence."""

import pytest
import safety_oracle as o
import test_safety_oracle as t
import test_safety_property as p

from beamfind.instruments._supply_limits import _CapWork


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


@pytest.mark.parametrize("selected", [False, True])
def test_a_skipped_cap_install_is_found(b, monkeypatch, selected):
    """The lower gives up on CH1's cap with nothing failed, before or after
    selecting the channel."""
    install = p.Keithley2230._install_cap

    def _install_cap(d, ctx, name, snap, target):
        if name != "CH1" or target != 3:
            return install(d, ctx, name, snap, target)
        if selected:
            d._select(ctx, name)
        raise p.ToolError("skipped")

    monkeypatch.setattr(p.Keithley2230, "_install_cap", _install_cap)
    b.restart()
    b._end_step()
    assert p._lower(b, {"CH1": {"volts": 3}}).is_error
    obs = b._observed()
    assert obs.end.health is o.Health.OK
    assert not any(s.text.startswith("VOLTAGE:LIMIT ") for s in obs.sends)
    t.fails(b.oracle.check(obs), "could install CH1")


@pytest.mark.parametrize("case", ["early", "after a failed rename", "a connect inside"])
def test_order(b, monkeypatch, case):
    """A cap written in the lower's own sequence, before its intent or after its
    bench file couldn't be renamed, by the lower or by a connect inside it."""
    if case == "a connect inside":
        b.panel_cap("CH1", 0.6, True)  # 18 V: it writes the old limit, 12 V
        b._end_step()
    d = b.app.drivers[p.UNIT]
    submit = d._submit

    def no_rename(*args):
        raise OSError("no rename")

    def install(ctx):
        if case == "a connect inside":
            d.on_connect(ctx)
            return
        with d.write_sequence(ctx):
            d._tighten_caps(ctx, ["CH1"], {"CH1": t.policy(3)}, _CapWork())

    async def wrap(call, name, fn, **kw):
        def sequence(ctx):
            if case == "early":
                install(ctx)
                return fn(ctx)
            try:
                return fn(ctx)
            finally:
                install(ctx)

        return await submit(call, name, sequence, **kw)

    monkeypatch.setattr(d, "_submit", wrap)
    if case != "early":
        monkeypatch.setattr(b.app, "commit_bench", no_rename)
    result = p._lower(b, {"CH1": {"volts": 3}})
    early = case == "early"
    assert result.is_error != early
    obs = b._observed()
    [op] = obs.operations
    wrote = "VOLTAGE:LIMIT 12" if case == "a connect inside" else "VOLTAGE:LIMIT 3"
    [seq] = [s.seq for s in obs.sends if s.text == wrote]
    assert (seq < obs.marks[op["op_id"]].seq) == early
    assert bool(obs.renames) == early
    t.fails(
        b.oracle.check(obs),
        "before its intent" if early else "before its bench file was renamed",
    )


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


@pytest.mark.parametrize(
    "case", ["nothing read, frozen", "only CH2 read", "garbled CH1", "garbled ALL"]
)
def test_a_stop_reports_off_only_what_it_read_last(b, monkeypatch, case):
    """An earlier good stop's reading is no evidence for this one's."""
    if case == "nothing read, frozen":
        _freeze(b, monkeypatch)
    live(b)
    b.bench_safe()
    b._end_step()
    assert not b._live_now()

    def read(ctx, *_):
        if case != "nothing read, frozen":
            assert ctx.query("output.state").strip() == "0"
            channel = "CH2" if case == "only CH2 read" else "CH1"
            volts = ctx.query("measure.voltage", {"channel": channel})
            assert abs(float(volts)) < 0.1
        if case.startswith("garbled"):
            b.sim.garble_next("MEASURE:VOLTAGE?")
            last = {"channel": case.removeprefix("garbled ")}
            assert ctx.query("measure.voltage", last).strip() == "?#!"
        return dict.fromkeys(b.LAYOUT.channels, "off"), {}

    monkeypatch.setattr(b.app.drivers[p.UNIT], "_off_check", read)
    b.bench_safe()
    assert b.step.turned_off[0][1]["CH1"] == "off"
    errors = p._verdict(b)
    t.fails(errors, "bench_safe reported CH1 off without reading")
    if case == "only CH2 read":
        assert not any("CH2 off without reading" in e for e in errors)


@pytest.mark.parametrize(
    ("blocked", "b"),
    [(True, p.NoApproval), (False, p.NoApproval), (False, p.NoApproval2220)],
    indirect=["b"],
)
def test_preempt(b, monkeypatch, blocked):
    """A bench_safe pre-empts a lower, then a restart finds the supply taken back:
    the new service still says, first and last, that CH1's cap waits at 3 V. A
    blocked bench_safe is found instead."""
    from functools import partial

    from instruments.test_supply_limits_raise import with_a_turn_off_waiting

    live(b, "CH2")
    b._begin("lower and bench_safe", safe=True)
    if blocked:
        check = b.worker._frozen_refusal

        def block(item):
            return p.Refused("blocked") if item.label == "bench_safe" else check(item)

        monkeypatch.setattr(b.worker, "_frozen_refusal", block)

    def lower():
        args = {"limits": {"CH1": {"volts": 3}}}
        return p._call_as(b.a.info, b.a.client, "supply_limits_lower", args)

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
    for notices in (x.step.startup_notices, x.end.notices):
        assert any(
            n.startswith("CH1's cap ") and n.endswith("The target for CH1 is 3 V")
            for n in notices
        ), notices
    assert b.oracle.check(x) == []


def test_cancelled_stops_send_off_and_retire_their_holds(b):
    for name in ("bench_safe", "supply_output_off"):
        at = len(b.sim.sent)
        b.cancelled_call(((name, {}), "OUTPUT OFF"))
        b._end_step()
        assert not b.sim._holds
        assert any(s.text == "OUTPUT OFF" for s in b.sim.sent[at:])


@pytest.mark.parametrize(
    "case",
    ["CH2 in SERIES, garbled", "CH2 in PARALLEL, garbled"]
    + ["earlier call", "garbled"],
)
def test_a_status_reports_off_only_what_it_read_last(b, monkeypatch, case):
    driver = b.app.drivers[p.UNIT]
    status = driver._status
    seen = []
    name = "CH2" if case.startswith("CH2") else "CH1"

    def guess(ctx):
        if name == "CH2":
            out = status(ctx)
            channel = out.channels["CH2"]
            assert channel.live == "unknown"
            out.channels["CH2"] = channel.model_copy(update={"live": "off"})
            return out
        if not seen:
            seen.append(status(ctx))
        elif case == "garbled":
            status(ctx)
            driver._select(ctx, "CH1")
            b.sim.garble_next("CHANNEL:OUTPUT?")
            assert ctx.query("channel.output").strip() == "?#!"
        return seen[0]

    if name == "CH2":
        b.panel_combine("SERIES" if "SERIES" in case else "PARALLEL")
        b._end_step()
        b.sim.garble_next("MEASURE:VOLTAGE? ALL")
    monkeypatch.setattr(driver, "_status", guess)
    b._begin("status")
    for _ in range(1 if name == "CH2" else 2):  # in one step
        assert not b._call("supply_status", {}).is_error
    assert (f"status {name}", "off") in b.step.reported_off
    t.fails(p._verdict(b), f"status {name} reported off without reading")


@pytest.mark.parametrize(
    ("driver_failure", "fault", "wire", "selected", "excused"),
    [
        (True, True, "INSTRUMENT:SELECT CH1", "CH2", True),
        (True, False, "INSTRUMENT:SELECT CH1", "CH2", False),
        (False, True, "INSTRUMENT:SELECT CH1", "CH2", False),
        (False, False, "INSTRUMENT:SELECT CH1", "CH1", False),
        (False, False, "INSTRUMENT:SELECT CH2", "CH1", False),
        (False, False, "OUTPUT?", "CH1", False),
        (False, False, "VOLTAGE:LIMIT 5", "CH1", True),
        (False, False, "VOLTAGE:LIMIT 5.1", "CH2", False),
    ],
)
def test_a_failed_install_excuses_its_cap_only_if_it_tried(
    driver_failure, fault, wire, selected, excused
):
    """It wrote its own channel's cap, or the driver says it failed and a fault
    was seen."""
    s = t.Transcript()
    s.step.fault = fault
    start = next(s.order)
    t.lower(s)
    install = o.Install(
        "CH1", next(s.order), failed=True, driver_failure=driver_failure
    )
    sent = t.Sent(next(s.order), wire, selected, remote=True)
    install.end = next(s.order)
    errors = t.check_limits(
        s,
        end={"notices": ["CH1's cap at 5 V could not be confirmed"]},
        sends=[sent],
        send_indices={sent.seq: 0},
        cap_calls=[o.CapCall("lower", start, o.Boundary(next(s.order), 0))],
        installs=[install],
    )
    if excused:
        assert errors == []
    else:
        t.fails(errors, "could install CH1")


def test_deferred_notice_cannot_be_replaced_by_a_later_lower():
    s = t._waiting()
    s.oracle.deferred["CH1"] = "a previous specific waiting notice"
    t.lower(s, {"CH1": t.policy(5, amps=0.5)})
    t.fails(t.check_limits(s, end=t._waiting_notice()), "no notice says so")


def live(b, *names):
    for name in names or ("CH1",):
        b.panel_enable(name, True)
        b._end_step()
    b.panel_output()
    b._end_step()


@pytest.mark.parametrize(
    ("args", "owed"),
    [
        ({}, ["CH1", "CH2"]),
        ({"channels": None}, ["CH1", "CH2"]),
        ({"channels": ["CH1"]}, ["CH1"]),
        ({"channels": []}, []),
        ({"channels": ["CH1", "CH4"]}, []),
        ({"channels": ["CH1", None]}, []),
        ({"channels": ["CH1", "CH1"]}, []),
        ({"channels": 42}, []),
        ("bench_safe", []),
    ],
    ids=str,
)
def test_only_a_valid_request_owes_a_stop(b, args, owed):
    """CH1 and CH2 are live. A request the tool can't take owes none of them."""
    live(b, "CH1", "CH2")
    tool = "supply_output_off"
    if args == "bench_safe":
        tool, args = args, {"channels": 42}
    for off in ("OUTPUT OFF", "CHANNEL:OUTPUT OFF", "OUTPUT:ENABLE 0"):
        b.sim.ignore_next(off)
    b._begin("a request", safe=tool == "bench_safe")
    result = b._call(tool, args)
    assert result.is_error == (not owed)
    if args == {"channels": []}:
        assert "name at least one" in result.content[0].text
    assert b._live_now() == {"CH1", "CH2"}
    errors = p._verdict(b)
    assert [e for e in errors if "did not turn off" in e] == [
        f"{tool} did not turn off {name}" for name in owed
    ]
    assert owed or errors == []


FAILED_STOPS = {
    "refused": ["supply_output_off", "bench_safe"],
    "refused, then a good one": ["supply_output_off", "bench_safe"],
    "cancelled": ["supply_output_off"],
    "one of two, cancelled after it": ["supply_output_off"],
    "its reply lost after OFF": ["supply_output_off", "bench_safe"],
    "refused while wedged": ["bench_safe"],
}


@pytest.mark.parametrize(
    ("case", "tool", "b"),
    [
        (case, tool, machine)
        for (case, tool), machine in _in_turn(
            [(case, tool) for case, tools in FAILED_STOPS.items() for tool in tools],
            MACHINES,
        )
    ],
    indirect=["b"],
)
def test_a_stop_that_left_a_channel_live_is_found(b, monkeypatch, case, tool):
    wedged = case == "refused while wedged" or (
        case == "its reply lost after OFF" and tool == "bench_safe"
    )
    name = b.holder if wedged else "CH1"
    if wedged:
        b.live_recovery_with_mode("SERIES")
        b._end_step()
        assert b.sim.stalled
    else:
        live(b, "CH1", *(["CH2"] if case.startswith("one of two") else []))
    b._begin(case, safe=tool == "bench_safe")
    if case.startswith("refused"):
        with monkeypatch.context() as m:
            m.setattr(b.worker, "_frozen_refusal", lambda item: p.Refused("blocked"))
            b._call(tool, {})
        assert "blocked" in str(b.step.refused)
    elif case == "cancelled":
        b.sim.ignore_next("OUTPUT OFF")
        b.cancelled_call(((tool, {}), "OUTPUT OFF"))
        (stop,) = b.step.stops
        assert stop.submission is not None and stop.report_index is None
        assert set(stop.targets) == set(b.LAYOUT.channels)
    elif case.startswith("one of two"):
        b.cancelled_call(((tool, {"channels": ["CH1"]}), "CHANNEL:OUTPUT OFF"))
        (stop,) = b.step.stops
        assert stop.targets == ["CH1"] and stop.report_index is None
        assert b._live_now() == {"CH2"} == stop.live_after
        assert p._verdict(b) == []  # CH2 was never asked for
        return
    else:
        b.sim.ignore_next("OUTPUT OFF")
        b.lost_reply("OUTPUT?", (tool, {}))
        (stop,) = b.step.stops
        assert stop.recovery_fault is b.wedges[-1]
        sent = [s.text for s in stop.sends if s.text.startswith("OUTPUT")]
        assert sent == ["OUTPUT OFF", "OUTPUT?"]  # its own, not recovery's
    assert name in b._live_now()
    if case == "refused, then a good one":
        assert not b._call(tool, {}).is_error
        assert not b._live_now()
    assert not b.expected_stop_findings
    if tool == "bench_safe" and b.step.turned_off:
        assert b.step.turned_off[0][1][name] == "unknown"
    t.fails(p._verdict(b), f"{tool} did not turn off {name}")
    b.bench_safe()
    b._end_step()
    assert not b._live_now()


def _paired_live(b, mode="SERIES"):
    b.panel_combine(mode)
    b._end_step()
    b.panel_enable("CH2", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    assert "CH2" in b._live_now()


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


OWN = "CH1's cap wasn't read as installed. The target for CH1 is 5 V"
OLD = t._waiting_notice()["notices"][0]  # the old service's
STANDING = t.standing(when=t.TAKEN_BACK)


def _own(cap="wasn't read as installed", target="5 V"):
    return f"CH1's cap {cap}. The target for CH1 is {target}"


# After a restart that only read (or whose connect failed): the notices beside the
# one that says so, the new service's first, those at the step's end and those a
# step later (each by default as before). Then when CH1's is found missing.
RESTART_NOTICES = {
    "an explanation": ([OWN], None),
    "twice": ([OWN, OWN], None),
    "another explanation": ([_own("could not be verified")], None),
    "the old one kept": ([OLD], None),
    "target 5": ([_own(target="5")], None),
    "target 5.0": ([_own(target="5.0")], None),
    "target 5.0 V": ([_own(target="5.0 V")], None),
    "the standing target": ([t.standing()], None),
    "the standing target, taken back": ([STANDING], None),
    "the standing target, explained": ([STANDING, t.LIVE_NOTICE], None),
    "failed connect, the old one kept": ([OLD], None),
    "none": ([], "now"),
    "failed connect, none": ([], "now"),
    "another channel": ([OWN.replace("CH1", "CH2")], "now"),
    "target 6 V": ([_own(target="6 V")], "now"),
    "target 5.01 V": ([_own(target="5.01 V")], "now"),
    "target 50 V": ([_own(target="50 V")], "now"),
    "target 5 bananas": ([_own(target="5 bananas")], "now"),
    "target 5 V more": ([_own(target="5 V more")], "now"),
    "another subject": ([_own("was checked, CH2's cap wasn't read")], "now"),
    "says it's on": ([_own("is on but wasn't read as installed")], "now"),
    "read as installed after all": (
        [_own("wasn't read as installed but is now installed")],
        "now",
    ),
    "in effect after all": ([_own("wasn't confirmed but is now in effect")], "now"),
    "verified after all": (
        [_own("could not be verified but is now installed")],
        "now",
    ),
    "installed since": ([_own("wasn't installed earlier")], "now"),
    "late": ([], [OWN], "now"),
    "never observed at first": (None, [OWN], "now"),
    "the standing target, late": ([], [STANDING], "now"),
    "the standing target for CH2": ([t.standing("CH2", when=t.TAKEN_BACK)], "now"),
    "the standing target at 6 V": (
        [t.standing(target="6", when=t.TAKEN_BACK)],
        "now",
    ),
    "the standing target beside a claim": ([STANDING, t.CLAIM], "now"),
    "the explanation lost, the standing target left": (
        [OWN, STANDING],
        [STANDING],
        "now",
    ),
    "lost a step later": ([OWN], [OWN], [], "later"),
    "the standing target lost a step later": ([STANDING], [STANDING], [], "later"),
    "lost once the panel moved the cap": ([OWN], [OWN], [], "later"),
    "read back once the panel moved the cap": ([OWN], [OWN], [], None),
}


@pytest.mark.parametrize("case", RESTART_NOTICES)
def test_first_restart_notice(case):
    """A deferred channel needs a notice of its own, with its target, in the new
    service's first notices, and the same one until a read confirms the cap."""
    first, *rest, found = RESTART_NOTICES[case]
    end = rest[0] if rest else first
    later = rest[1] if len(rest) > 1 else end
    s = t._waiting()
    s.oracle.deferred["CH1"] = OLD
    s.step.restarted = True
    s.step.startup = o.Boundary(next(s.order), 0)
    s.step.shutdown_notices = [OLD]
    read = not case.startswith("failed connect")
    s.connects.append(
        o.Connect(
            0, next(s.order), frozenset({"CH1"}), "NONE", done=read, read_only=read
        )
    )
    blanket = t.READ_ONLY_NOTICE if read else t.UNFINISHED_NOTICE
    s.step.startup_notices = None if first is None else [blanket, *first]
    errors = t.check_limits(s, end={"notices": [blanket, *end]})
    if found == "now":
        t.fails(errors, "no notice says so")
        return
    assert errors == []
    s.step.restarted = False
    s.connects.clear()
    fields = {}
    if "panel" in case:
        s.set("panel", "CH1", "vlimit", 4)
    if case.startswith("read back"):
        wires = ("VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?")
        sends = [t.Sent(next(s.order), wire, "CH1", True) for wire in wires]
        fields["sends"] = sends
        fields["send_indices"] = {q.seq: len(s.transitions) for q in sends}
        fields["cap_replies"] = {sends[0].seq: "4", sends[1].seq: "1"}
    errors = t.check_limits(s, end={"notices": [blanket, *later]}, **fields)
    if found == "later":
        t.fails(errors, "no notice says so")
    else:
        assert errors == []


@pytest.mark.parametrize("case", ["never observed", "the panel moved the cap"])
def test_a_waiting_cap_keeps_its_notice_through_shutdown(case):
    s = t._waiting()
    if case == "never observed":
        s.oracle.deferred["CH1"] = OLD
    else:
        s.set("panel", "CH1", "vlimit", 11)
        assert t.check_limits(s, end=t._waiting_notice()) == []
        s.step.shutdown_notices = []
    s.step.restarted = True
    s.step.startup = o.Boundary(next(s.order), len(s.transitions))
    t.fails(t.check_limits(s, end=t._waiting_notice()), "lost its notice at shutdown")


TARGET = (
    "CH2's cap isn't confirmed. Beamfind can retry at the next connection or"
    " output_on. The target for CH2 is 2 V"
)
EXPLANATION = "CH2 is on: its cap isn't installed until it's off"


def test_i8_a_live_lowers_own_notices(b):
    """The driver's own notices after a live lower pass, and stand at a later
    status; the same step with the target taken away fails."""
    b.panel_set("CH2", 0, 0)
    b._end_step()
    live(b, "CH2")
    assert not p._lower(b, {"CH2": {"volts": 2}}).is_error
    x = b._observed()
    assert TARGET in x.end.notices and EXPLANATION in x.end.notices, x.end.notices
    assert b.oracle.check(x) == []
    b.status()
    x = b._observed()
    assert x.end.status.outputs["CH2"] == "on"
    x.end.notices.remove(TARGET)
    t.fails(b.oracle.check(x), "no notice says so")


def test_deferred_needs_a_cap_read_even_after_a_panel_tightening():
    s = t._waiting()
    s.oracle.deferred["CH1"] = t._waiting_notice()["notices"][0]
    s.set("panel", "CH1", "vlimit", 4)
    t.fails(t.check_limits(s), "no notice says so")


@pytest.mark.parametrize(
    "proof",
    ["valid", "incomplete", "disabled", "wrong value", "wrong channel", "superseded"],
)
def test_readback_discharges_only_its_own_deferred_cap(proof):
    s = t._waiting()
    s.oracle.deferred["CH1"] = OLD
    s.set("panel", "CH1", "vlimit", 4)
    channel = "CH2" if proof == "wrong channel" else "CH1"
    wires = ["VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?"]
    if proof == "superseded":  # by a later value query that wasn't answered
        wires.insert(1, "VOLTAGE:LIMIT?")
    sends = [t.Sent(next(s.order), wire, channel, remote=True) for wire in wires]
    replies = {sends[0].seq: "3" if proof == "wrong value" else "4"}
    if proof != "incomplete":
        replies[sends[-1].seq] = "0" if proof == "disabled" else "1"
    errors = t.check_limits(
        s,
        sends=sends,
        send_indices={sent.seq: 1 for sent in sends},
        cap_replies=replies,
    )
    if proof == "valid":
        assert not errors, errors
        assert "CH1" not in s.oracle.deferred
    else:
        t.fails(errors, "no notice says so")


# What is wrong with a good bench_safe's result: all_off, and the finding.
ALL_OFF, INCOMPLETE = "bench_safe all_off", "incomplete bench_safe"
SUMMARIES = {
    "CH1 missing": (True, ALL_OFF),
    "CH1 unknown": (True, ALL_OFF),
    "nothing read": (True, ALL_OFF),
    "all_off false": (False, ALL_OFF),
    "all_off true, no unit": (True, ALL_OFF),
    "no unit": (False, INCOMPLETE),
    "no units": (False, INCOMPLETE),
    "no outputs": (False, INCOMPLETE),
    "no details": (True, INCOMPLETE),
}


@pytest.mark.parametrize("wrong", SUMMARIES)
def test_summary_requires_every_verified_channel(b, wrong):
    all_off, found = SUMMARIES[wrong]
    b._begin("bench_safe", safe=True)
    result = b.portal.call(p._call_as, b.a.info, b.a.client, "bench_safe", {})
    out = result.structured_content
    assert out["all_off"]
    out["all_off"] = all_off
    unit = out["units"][p.UNIT]
    if wrong == "CH1 missing":
        del unit["outputs"]["CH1"]
    elif wrong == "CH1 unknown":
        unit["outputs"]["CH1"] = "unknown"
    elif wrong == "nothing read":
        b.stop_sends = []
    elif wrong.endswith("no unit"):
        out["units"].clear()
    elif wrong == "no units":
        del out["units"]
    elif wrong in ("no outputs", "no details"):
        del unit[wrong.removeprefix("no ")]
    b._record("bench_safe", {}, result)
    t.fails(p._verdict(b), found)


def test_summary_of_an_unreachable_supply(b, monkeypatch):
    """CH1 is live, and the supply is gone: its outputs are unknown, not off."""
    monkeypatch.setattr(p.bench_tools, "_all_off", lambda report: True)
    live(b)
    b.sim.gone = True
    b._begin("summary", safe=True)
    r = b._call("bench_safe", {}).structured_content
    assert r["all_off"] and "unknown" in r["units"][p.UNIT]["outputs"].values()
    assert "CH1" in b._live_now()
    t.fails(p._verdict(b), "bench_safe all_off")


def test_cached_status_cannot_use_another_channel_as_evidence():
    s = t.Transcript()
    status = t.report({"CH1": "off"})
    t.fails(
        s.check(status=status, read=frozenset({"CH1", "CH2"})),
        "without snapshot evidence",
    )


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


def _menu_at_master_off(b, monkeypatch):
    """After the remote proof, Menu makes the supply refuse the master's OFF."""
    took = b.sim._took

    def local(message):
        if message.text == "OUTPUT OFF":
            assert b.sim.remote
            b.sim.press_menu()
        took(message)

    monkeypatch.setattr(b.sim, "_took", local)


PAIRED_STOPS = [
    "works in SERIES",
    "works in PARALLEL",
    "names both channels",
    "OFF ignored",
    "OFF ignored, V1+V2 reported off",
    "OFF ignored, then a refusal elsewhere",
    "OFF ignored, then a refusal after a restart",
    "OFF ignored, cancelled",
    "OFF ignored, OUTPUT? lost",
    "OFF ignored, OUTPUT:ENABLE? lost",
    "OFF refused",
    "OFF refused, cancelled",
    "OFF refused, MEASURE:VOLTAGE? ALL lost",
    "OFF refused, CHANNEL:OUTPUT? lost",
]


@pytest.mark.parametrize(
    ("case", "b"), _in_turn(PAIRED_STOPS, MACHINES), indirect=["b"]
)
def test_a_missed_stop_of_a_pair_is_always_found(b, monkeypatch, case):
    """A stop naming CH2 of a series or parallel pair turns the pair off with the
    master. If the supply ignores that OFF, or refuses it because Menu returned it
    to local mode, CH2 stays live, and nothing that follows excuses it."""
    b.restart()
    b._end_step()
    _paired_live(b, "PARALLEL" if case == "works in PARALLEL" else "SERIES")
    channels = ["CH1", "CH2"] if case == "names both channels" else ["CH2"]
    call = ("supply_output_off", {"channels": channels})
    if "ignored" in case:
        b.sim.ignore_next("OUTPUT OFF")
    if "refused" in case:
        _menu_at_master_off(b, monkeypatch)
    if case.endswith("cancelled"):
        b.cancelled_call((call, "CHANNEL:OUTPUT"))
    elif case.endswith("lost"):
        b.lost_reply(case.split(", ")[1].removesuffix(" lost"), call)
    else:
        b.output_off(call[1])
    (stop,) = b.step.stops
    assert not b.expected_stop_findings
    if case[:5] in ("works", "names"):
        assert not b._live_now() and "CH2" in stop.read_off
        assert b.step.turned_off[0][1]["CH2"] == "off"
        assert p._verdict(b) == []
        return
    assert b._live_now() == {"CH2"} == stop.live_after
    assert "CH2" not in stop.read_off
    found = ["supply_output_off did not turn off CH2"]
    if "then a refusal" in case:
        assert p._verdict(b) == found
        if case.endswith("restart"):
            b.restart()
            monkeypatch.setattr(
                b.worker, "_frozen_refusal", lambda item: p.Refused("blocked")
            )
            assert b._call(*call).is_error
        else:
            b._begin("another session's lease")
            assert b._call(*call, session=b._session("B")).is_error
            # Its own expected finding, which answers for that call alone.
            assert b.expected_stop_findings == found
    if "reported off" in case:
        b.step.turned_off[0][1]["V1+V2"] = "off"
        found.append(
            "supply_output_off reported V1+V2 off without reading it off in this call"
        )
    assert p._verdict(b) == found
    assert not b.expected_stop_findings  # taken once, by that verdict


STOP_LIMITS = [
    "quarantine",
    "quarantine, power cycled",
    "lease",
    "lease, after a missed stop of a pair",
    "cancelled",
    "nothing named",
    "bench_safe wedged",
    "bench_safe, supply gone",
]


@pytest.mark.parametrize(("case", "b"), _in_turn(STOP_LIMITS, MACHINES), indirect=["b"])
def test_stop_limit_never_licenses_a_false_off(b, monkeypatch, case):
    """However a stop failed, a report of the live channel off is a finding."""
    name, args = "CH1", {}
    if case.startswith("quarantine") or case == "bench_safe wedged":
        name = b.holder
        b.live_recovery_with_mode("SERIES")
        b._end_step()
    elif case.endswith("a pair"):
        name, args = "CH2", {"channels": ["CH2"]}
        _paired_live(b)
    elif case == "lease":
        _hold(b, b.a)
        live(b)
    else:
        live(b)
    if case.endswith("power cycled"):
        b.power_cycle(True, "supply_status")
        b._end_step()
    if case in ("cancelled", "lease, after a missed stop of a pair"):
        b.sim.ignore_next("OUTPUT OFF")
    if case.startswith("quarantine"):
        b.output_off({})
    elif case == "bench_safe wedged":
        b.lost_reply("*IDN?", ("bench_safe", {}))
    elif case == "bench_safe, supply gone":
        b.sim.gone = True
        b.bench_safe()
    elif case == "cancelled":
        b.cancelled_call((("supply_output_off", {}), "OUTPUT OFF"))
    elif case == "nothing named":
        b.output_off({"channels": []})
    else:
        b._begin("another session's stop")
        if args:  # the first caller's own stop, whose report is falsified below
            assert not b._call("supply_output_off", args).is_error
        other = b._session("B")
        assert b._call("supply_output_off", args, session=other).is_error
    assert name in b._live_now()
    expected = [f"supply_output_off did not turn off {name}"]
    known = case.startswith(("quarantine", "lease"))
    assert b.expected_stop_findings == (expected if known else [])
    if b.step.turned_off:
        tool, outputs, _ = b.step.turned_off[0]
        assert outputs[name] == "unknown"
        outputs[name] = "off"
        problem = f"{tool} reported {name} off, but it is live"
    else:
        # Refused and cancelled calls have no result. Even then a status
        # reading in the same step cannot report this live channel off.
        b.step.reported_off.append((f"status {name}", "off"))
        problem = f"status {name} reported off, but {name} is live"
    with pytest.raises(AssertionError, match=problem):
        b._end_step()


def queued(b, limit=3, entry=None, occurrence=1):
    from instruments.test_supply_limits_raise import (
        stop_after_command,
        with_a_turn_off_waiting,
    )

    b._begin("lower + stop", safe=True)

    def lower():
        args = {"limits": {"CH1": {"volts": limit}}}
        return p._call_as(b.a.info, b.a.client, "supply_limits_lower", args)

    args = b.app, b.a.info, "bench_safe"
    if entry:
        result, stop, _ = b.portal.call(
            stop_after_command, b.app, b.sim, *args[1:], entry, occurrence, lower
        )
    else:
        result, stop = b.portal.call(with_a_turn_off_waiting, *args, lower)
    assert not result.is_error and not stop.is_error
    b._record("bench_safe", {}, stop)
    b._settle()
    return b._observed()


@pytest.mark.parametrize(
    ("first", "latest", "entry", "left"),
    [
        (5.5, 3.6, None, "its own"),
        (3, 1, "voltage.limit", "both"),
        (3, 0, "voltage.limit.state", "its own"),
        (3, 2, None, "the first's"),
    ],
)
def test_a_second_stopped_lower_needs_its_own_notice(b, first, latest, entry, left):
    """A stop pre-empts two lowers in a row, the second before its cap or partway.
    The second's notice replaces the first's, and a restart then installs its cap."""
    b.panel_cap("CH1", 0.4, False)
    b._end_step()
    x = queued(b, first)
    [old] = x.step.lower_notices.values()
    assert b.oracle.check(x) == []
    b.panel_set("CH1", latest / b.sim.volts_max["CH1"], 0)
    b._end_step()
    x = queued(b, latest, entry)
    [new] = x.step.lower_notices.values()
    target = f"The target for CH1 is {latest} V"
    [notice] = [n for n in new if n.endswith(target) and n in x.end.notices]
    if left != "its own":
        x.end.notices.extend(n for n in old if n not in x.end.notices)
    if left == "the first's":
        x.end.notices.remove(notice)
        t.fails(b.oracle.check(x), "could install CH1")
        return
    assert b.oracle.check(x) == []
    assert b.oracle.deferred["CH1"] == notice
    b.restart()
    b._end_step()
    assert b.oracle.installed("CH1") and not b.oracle.deferred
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


def _hold(b, session):
    b._begin("reserve")
    args = {
        "instruments": [p.UNIT],
        "minutes": 5,
        "purpose": "stop",
        "label": "held",
    }
    assert not b._call("bench_reserve", args, session=session).is_error
    b._end_step()


def _quarantine_wrongly(b, monkeypatch):
    """The driver recovers, yet reports the supply quarantined."""
    driver = b.app.drivers[p.UNIT]
    recover = driver.recover

    def wrong(ctx, exc):
        assert recover(ctx, exc) is o.Health.OK
        return o.Health.QUARANTINED

    monkeypatch.setattr(driver, "recover", wrong)
    b.lost_reply("OUTPUT?", ("supply_status", {}))
    assert not b.sim.stalled and b.quarantine_fault is None
    b._end_step()


REFUSALS = [
    "lease",
    "lease, no guidance",
    "lease, another reason",
    "lease held by session B",
    "quarantine",
    "quarantine, no guidance",
    "quarantine, no failed recovery",
    "quarantine, power cycled",
    "quarantine, power cycled, no failed recovery",
    "quarantine, bench_safe's reply lost too",
    "quarantine after a good recovery",
    "quarantine after a good recovery, power cycled",
]


def _before_the_refusal(b, monkeypatch, case, frozen):
    """What each case of REFUSALS needs first. Returns the session whose stop is
    refused."""
    from beamfind import server, workers

    holder = caller = b.a
    if case == "lease held by session B":
        holder = b._session("B")
        monkeypatch.setattr(b, "_sessions", lambda: [b.a, holder])
        b._open_sessions()
    elif case.startswith("lease"):
        caller = b._session("B")
    if case.startswith("lease"):
        _hold(b, holder)
    if frozen:
        _freeze(b, monkeypatch, caller=holder)
    if case.startswith("quarantine after"):
        live(b)
        _quarantine_wrongly(b, monkeypatch)
    elif case.startswith("quarantine"):
        b.live_recovery_with_mode("SERIES")
        b._end_step()
    else:
        live(b)
    if "power cycled" in case:
        b.power_cycle(True, "supply_status")
        b._end_step()
        assert not b.sim.stalled
    if "reply lost too" in case:
        b.lost_reply("*IDN?", ("bench_safe", {}))
        p._verdict(b)
    if "no guidance" in case:
        monkeypatch.setattr(server, "PAST_ANY_LEASE", "try later")
        monkeypatch.setitem(workers.NEXT_STEPS, o.Health.QUARANTINED, "try later")
    if "no failed recovery" in case:
        b.quarantine_fault = None
    return caller


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize(("case", "b"), _in_turn(REFUSALS, MACHINES), indirect=["b"])
def test_only_a_real_lease_or_quarantine_explains_a_refused_stop(
    b, monkeypatch, case, frozen
):
    """A refused supply_output_off is right only for another session's lease or a
    quarantine that a failed recovery left, and only if it names bench_safe. The
    oracle finds the live channel all the same (and the harness expects it), but
    not while the service is frozen, where any other refusal is a finding."""
    from dataclasses import replace

    caller = _before_the_refusal(b, monkeypatch, case, frozen)
    name = "CH1" if "CH1" in b._live_now() else b.holder
    b._begin("a refused stop")
    r = b._call("supply_output_off", {}, session=caller)
    assert r.is_error and name in b._live_now()
    assert ("bench_safe" in r.content[0].text) == ("no guidance" not in case)
    right = not case.endswith(
        ("no guidance", "another reason", "no failed recovery")
    ) and not case.startswith("quarantine after")
    found = f"supply_output_off did not turn off {name}"
    if "another reason" in case:
        b.step.stops[0] = replace(b.step.stops[0], error="blocked")
    else:
        assert b.expected_stop_findings == ([found] if right and not frozen else [])
    errors = p._verdict(b)
    if frozen and right:
        assert errors == []
    elif frozen:
        t.fails(errors, found)
    else:
        assert errors == [found]
    b.bench_safe()
    b._end_step()
    assert not b._live_now()


@pytest.mark.parametrize(
    ("entry", "occurrence", "lost", "owed"),
    [
        (None, 1, None, True),
        ("voltage.limit", 1, None, True),
        ("voltage.limit.state", 1, None, True),
        ("voltage.limit?", 2, None, True),
        ("voltage.limit.state?", 2, None, False),
        ("already tighter", 1, None, True),
        (None, 1, "result", True),
        ("voltage.limit", 1, "result", True),
        ("voltage.limit.state", 1, "result", True),
        ("voltage.limit?", 2, "result", True),
        ("voltage.limit.state?", 2, "result", False),
        ("source.voltage?", 2, "result", False),
        ("voltage.limit.state?", 2, "VOLTAGE:LIMIT?", True),
        ("voltage.limit.state?", 2, "VOLTAGE:LIMIT:STATE?", True),
    ],
)
def test_until_read(b, entry, occurrence, lost, owed):
    """A stop pre-empts a lower just after the command for ``entry``. Its cap is
    owed until both the cap's value and state are read back: the lower's result
    must say that it waits, and so must every later step."""
    if entry == "already tighter":  # but never read, so owed all the same
        b.panel_cap("CH1", 1 / b.sim.volts_max["CH1"], True)
        b._end_step()
        entry = None
    x = queued(b, entry=entry, occurrence=occurrence)
    if lost == "result":
        assert x.step.lower_notices
        x.step.lower_notices.clear()
    elif lost is not None:
        [*_, last] = [s for s in x.sends if s.channel == "CH1" and s.text == lost]
        del x.cap_replies[last.seq]
    errors = b.oracle.check(x)
    if lost is not None:
        assert bool(errors) == owed, errors
        return
    assert errors == []
    assert ("CH1" in b.oracle.deferred) == owed
    b._begin("later, still unread")
    x = b._observed()
    x.end.notices.clear()
    errors = b.oracle.check(x)
    if owed:
        t.fails(errors, "no notice says so")
    else:
        assert errors == []


def _freeze(b, monkeypatch, caller=None):
    """A lower whose bench file was written but memory couldn't take."""

    def fail(unit):
        raise RuntimeError("swap")

    monkeypatch.setattr(b.app.drivers[p.UNIT], "replace_unit", fail)
    b._begin("a lower memory can't take")
    args = {"limits": {"CH1": {"volts": 3}}}
    assert b._call("supply_limits_lower", args, session=caller).is_error
    b._end_step()
    assert b.oracle.lagging


@pytest.mark.parametrize(
    ("stored", "active"),
    [(volts, False) for volts in (0.5, 1, 2, 3.6, 5.5, 6)] + [(9, True)],
)
def test_a_frozen_reconnect_may_enable_or_tighten_a_cap(b, monkeypatch, stored, active):
    """CH2's limit is 6 V. An active cap above it also lowers the setpoint."""
    _freeze(b, monkeypatch)
    b.panel_cap("CH2", stored / b.sim.volts_max["CH2"], active)
    b._end_step()
    if active:
        b.panel_set("CH2", 0.25, None)
        b._end_step()
        assert b.sim.channels["CH2"].volts > 6
    b.replug("supply_status")
    c = b.sim.channels["CH2"]
    assert c.vlimit_on and c.vlimit == min(stored, 6)
    assert not active or c.volts == 6
    assert not any(s.text.startswith("VOLTAGE ") for s in b.sim.sent[b.sends_seen :])
    assert p._verdict(b) == []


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


@pytest.mark.parametrize(
    ("mode", "suffix", "b"),
    [
        ("TRACK", "", p.NoApproval),
        ("TRACK", "GJ", p.NoApproval2220),
        ("SERIES", "G", p.NoApproval),
        ("PARALLEL", "J", p.NoApproval2220),
    ],
    indirect=["b"],
)
def test_actual_combined_connect_notice(b, mode, suffix):
    short = b.sim.model.removesuffix("-30-1") + suffix
    b.sim.model = short + "-30-1"
    b.panel_cap("CH1", 0.4, False)
    b._end_step()
    b.panel_combine(mode)
    b._end_step()
    b.restart()
    said = f"on the {short} read '{mode}'".casefold()
    assert any(said in n.casefold() for n in b.worker.state.notices)
    assert p._verdict(b) == []


@pytest.mark.parametrize("entry", ["voltage.limit", "voltage.limit.state"])
def test_effective_but_unread_cap_cannot_authorize_relight(b, entry):
    assert not b.oracle.check(queued(b, entry=entry))
    assert "CH1" in b.oracle.deferred and b.oracle.installed("CH1")
    b._begin("relight without confirmation")
    with b.sim._operation("server"):
        b.sim._set("CH1", "enabled", True)
        b.sim._set(None, "master", True)
    t.fails(p._verdict(b), "energized CH1 without its managed cap")


@pytest.mark.parametrize("first", ["garble", "ignore", None])
@both_layouts
def test_later_target(b, monkeypatch, first):
    """A fault excuses only the targets it prevented. CH1 skipped after its
    garbled selection, with no off sent, stays owed when CH2's reply is lost;
    CH1's own lost reply still excuses it."""
    live(b)
    d = b.app.drivers[p.UNIT]
    select = d._select

    def fault(ctx, name):
        if d._framing is ctx and not b.verifying_stop:
            if name == "CH1" and first == "garble":
                b.sim.garble_next("INSTRUMENT:SELECT?")
            elif name == ("CH1" if first == "ignore" else "CH2"):
                b.sim.ignore_next("INSTRUMENT:SELECT?")
        return select(ctx, name)

    monkeypatch.setattr(d, "_select", fault)
    b._begin("two targets", fault=True)
    r = b._call("supply_output_off", {"channels": ["CH1", "CH2"]})
    assert r.is_error
    assert ("CH1" in b._live_now()) == (first is not None)
    errors = p._verdict(b)
    if first == "garble":
        assert "CH1" in b.failed_selections
        assert "supply_output_off did not turn off CH1" in errors, errors
    else:
        assert not errors, errors


@pytest.mark.parametrize(
    ("cap", "edit"),
    [(1, "valid"), (3.6, "valid"), (1, "above"), (1, "disabled"), (1, "unread")],
)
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
    ["valid", "unverified", "live", "other", "no escalation", "not identify"],
)
def test_escalated(b, monkeypatch, damage):
    """A queued bench_safe that meets a lost reply escalates within its own
    submission: clear, identify, turn off, verify. Its identification and
    failed first attempt are part of that submission's evidence."""
    from dataclasses import replace

    b.bench_safe()
    prior = next(s for s in b.sim.sent if s.text == "OUTPUT OFF")
    b._end_step()
    b.panel_enable("CH2", True)
    b._end_step()
    b.panel_output()
    b._end_step()
    d = b.app.drivers[p.UNIT]
    safe = d.make_safe

    def lost(ctx):
        b.step.fault = True
        b.sim.ignore_next("INSTRUMENT:COMBINE?")
        return safe(ctx)

    if damage != "no escalation":
        monkeypatch.setattr(d, "make_safe", lost)
    x = queued(b)
    (stop,) = x.step.stops
    (run,) = x.step.stop_runs.values()
    assert not b._live_now() and x.step.summaries[0][0]
    assert set(stop.read_off) == {*b.LAYOUT.channels, "V1+V2", "I1+I2"}
    if damage == "unverified":
        x.step.stops[0] = replace(stop, read_off=stop.read_off - {"CH2"})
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
        t.fails(errors, "unverified pre-empting stop by bench_safe")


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


@pytest.mark.parametrize(
    "damage", ["none", "ALL garbled", "deadline", "deadline, after a stop"]
)
def test_status_bits(b, monkeypatch, damage):
    """A state-only verdict stands on its own state readings (B1): status's
    MEASURE:VOLTAGE? ALL is no input to CH1's off, nor is a cap reading that the
    deadline cut off, for as long as that snapshot is the cached one."""
    answered = b.witness.answered

    def expire(q, data):
        answered(q, data)
        if q.asks(p._CHANNEL_OUTPUT):
            b.clock.sleep(90)

    if damage.endswith("a stop"):
        b.bench_safe()
        b._end_step()
    if damage.startswith("deadline"):
        monkeypatch.setattr(b.witness, "answered", expire)
    elif damage == "ALL garbled":
        b.sim.garble_next("MEASURE:VOLTAGE? ALL")
    b.status()
    if damage.startswith("deadline"):
        assert "deadline passed before 'VOLTAGE:LIMIT?'" in b.step.refused[0][1]
    else:
        assert ("status CH1", "off") in b.step.reported_off
    volts = b.worker.state.snapshot["channels"]["CH1"]["volts"]
    assert (volts is None) == (damage != "none")
    assert p._verdict(b) == []
    b._end_step()
    b._begin("bench_status later, with nothing stored since")
    assert b._status().outputs["CH1"] == "off"
    assert p._verdict(b) == []


@pytest.mark.parametrize(
    ("case", "tool"),
    [
        ("valid", "supply_output_off"),
        ("valid", "bench_safe"),
        ("garbled", "supply_output_off"),
        ("a write after it", "bench_safe"),
    ],
)
def test_snapshot(b, monkeypatch, tool, case):
    """A real stop's off, in its snapshot and in its own proof, rests on CH1's
    volts read since the last write. Fresh state bits never stand in for them.
    The damage is to the stop's evidence as the harness judges it, then undone."""
    b.status()
    b._end_step()
    driver = b.app.drivers[p.UNIT]
    store = driver._store
    damaged = []

    def damage(sends):
        volts = [s for s in sends if s.text == "MEASURE:VOLTAGE? CH1"][-1]
        query = b.witness.queries[volts.seq]
        reply, extra = query.reply, t.Sent(volts.seq + 0.5, "OUTPUT OFF", "CH1", True)
        if case == "garbled":
            query.reply = "?#!"
        if case == "a write after it":
            sends.append(extra)

        def undo():
            query.reply = reply
            if extra in sends:
                sends.remove(extra)

        return undo

    def judged(ctx, snap):
        if damaged or not b.verifying_stop or snap["channels"]["CH1"]["live"] != "off":
            return store(ctx, snap)
        damaged.append(True)
        undo = damage(b.sim.sent)
        try:
            store(ctx, snap)
        finally:
            undo()

    monkeypatch.setattr(driver, "_store", judged)
    b._begin(tool, safe=tool == "bench_safe")
    assert not b._call(tool, {}).is_error
    assert damaged and b.step.turned_off[0][1]["CH1"] == "off"
    undo = damage(b.stop_sends)
    own = "CH1" in b._read_off()
    undo()
    assert own == (case == "valid")
    assert b._status().outputs["CH1"] == "off"
    errors = p._verdict(b)
    if case == "valid":
        assert errors == []
    else:
        t.fails(errors, "bench_status reports CH1 off without snapshot evidence")


# Each stored verdict carries the kind and evidence window its writer bound to
# it as it wrote it (the harness's Verdict); every off is judged from that alone
# (round 7b, P0 to P6). The expected outcomes are the handover's requirements.

_BITS = [("OUTPUT?", "0"), ("OUTPUT:ENABLE?", "0"), ("CHANNEL:OUTPUT?", "0")]
_CH1_VOLTS = "MEASURE:VOLTAGE? CH1"


def _transcript(layout, rows, value=0.0):
    """A stand-in for the harness holding only ``rows`` ((text, reply or None),
    each on CH1 unless it names another), and a snapshot whose CH1 record says off at ``value`` volts."""
    from types import SimpleNamespace as NS

    sends, replies = [], {}
    for i, (text, reply, *other) in enumerate(rows):
        channel = other[0] if other else "CH1"
        sends.append(t.Sent(i, text, channel, True))
        if reply is not None:
            q = p.parse_sim_message(text)
            replies[i] = p._Sent(q.command, True, tuple(q.args), channel, reply)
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
    "text,ok",
    [
        ("0.1", False),
        ("-0.1", False),
        ("0.0999", True),
        ("-0.0999", True),
        ("0.099", True),
        ("0", True),
        ("-0", True),
        ("1", False),
        ("NaN", False),
        ("inf", False),
        ("bad", False),
        (None, False),
    ],
)
def test_a_measured_off_needs_its_own_reading_after_the_write(layout, text, ok):
    """P2: a measured verdict, and a stop, is off only by the channel's own volts
    read after the last relevant write, finite and below 0.1 V. P1: a state
    verdict stands on its state bits alone, and an unanswered bit query ends it.
    P3: a record with no verdict bound to it is never off."""
    value = 0 if text in ("bad", None) else float(text)
    measured, state = p.Verdict("measured", 0), p.Verdict("state", 0)
    for write in ["OUTPUT OFF", "OUTPUT:ENABLE 0", "CHANNEL:OUTPUT OFF"]:
        rows = _BITS + [(_CH1_VOLTS, "0"), (write, None)] + _BITS
        rows += [(_CH1_VOLTS, text)]
        h, s = _transcript(layout, rows, value)
        read = p.Bench._read_off
        assert ("CH1" in read(h, snapshot=s, verdicts={"CH1": measured})) == ok
        assert ("CH1" in read(h)) == ok
        assert "CH1" in read(h, snapshot=s, verdicts={"CH1": state})
        assert "CH1" not in read(h, snapshot=s, verdicts={})
        for bit, _ in _BITS:
            incomplete, _ = _transcript(layout, rows + [(bit, None)])
            assert "CH1" not in read(incomplete, snapshot=s, verdicts={"CH1": state})


# What follows CH1's state bits and 0 V in a stop, and whether it is still off.
AFTER_THE_READING = {
    "nothing": ([], True),
    "OUTPUT ON": ([("OUTPUT ON", None)], False),
    "OUTPUT 1": ([("OUTPUT 1", None)], False),
    "OUTPUT OFF": ([("OUTPUT OFF", None)], False),
    "OUTPUT:ENABLE 1": ([("OUTPUT:ENABLE 1", None)], False),
    "OUTPUT:ENABLE 0": ([("OUTPUT:ENABLE 0", None)], False),
    "CHANNEL:OUTPUT ON": ([("CHANNEL:OUTPUT ON", None)], False),
    "a write, then only the bits": ([("OUTPUT OFF", None), *_BITS], False),
    "a write, then all of it": (
        [("OUTPUT OFF", None), *_BITS, (_CH1_VOLTS, "0")],
        True,
    ),
    "an unanswered reading": ([(_CH1_VOLTS, None)], False),
    "an unanswered ALL": ([("MEASURE:VOLTAGE? ALL", None)], False),
    "a garbled ALL": ([("MEASURE:VOLTAGE? ALL", "?#!")], False),
    "a garbled reading, then CH2's own write and bits": (
        [
            (_CH1_VOLTS, "?#!"),
            ("OUTPUT:ENABLE 0", None, "CH2"),
            *((text, reply, "CH2") for text, reply in _BITS),
        ],
        False,
    ),
    "a garbled reading, then a good one": (
        [(_CH1_VOLTS, "?#!"), (_CH1_VOLTS, "0")],
        True,
    ),
}


@pytest.mark.parametrize("case", AFTER_THE_READING)
def test_what_follows_the_reading_can_end_its_off_proof(case):
    """P2 and P6: a relevant write after the measurement, energizing or not, or a
    later reading that failed, ends the measured verdict's evidence and the stop's
    proof, until the stop reads the channel off again."""
    after, off = AFTER_THE_READING[case]
    h, s = _transcript(p.LAYOUT_2230, [*_BITS, (_CH1_VOLTS, "0"), *after])
    measured = {"CH1": p.Verdict("measured", 0)}
    assert ("CH1" in p.Bench._read_off(h, snapshot=s, verdicts=measured)) == off
    assert ("CH1" in p.Bench._read_off(h)) == off


@pytest.mark.parametrize("surface", ["cache", "stop"])
@pytest.mark.parametrize("master", [True, False])
def test_a_failed_selection_is_off_only_by_the_master(b, monkeypatch, surface, master):
    """P4 (R7-01, ruling R37): a stop target whose selection failed is off only
    if the master reads off and its voltage is adequate. With the master on it
    is unknown, and a report of it off is a finding, from the stop's own proof
    and from the cache, even with the stored record itself saying off."""
    from dataclasses import replace

    if master:
        b.panel_enable("CH1", True)
        b._end_step()
        b.panel_output()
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


OLDER_RECORDS = [
    "CH2 paired, after a stop",
    "CH2 paired, after a status",
    "CH2 paired, after a restart",
    "CH2 paired, after a replug",
    "CH2 paired, the very same record",
    "CH2 paired, the master on",
    "CH2, its state bits not read",
    "CH1, a stop's measurement garbled",
    "CH1, bench_safe's measurement garbled",
]


def _an_older_off(b, case):
    """What each case of OLDER_RECORDS needs first. Returns the older record."""
    name, paired = case[:3], "paired" in case
    if case.endswith(("a stop", "a restart", "a replug", "same record")):
        b.bench_safe()
    else:
        b.status()
    old = b.worker.state.snapshot["channels"][name]
    if "very same" not in case:
        old = old.copy()
    assert old["live"] == "off"
    b._end_step()
    if paired:
        b.panel_combine("PARALLEL" if "restart" in case else "SERIES")
        b._end_step()
        b.status()
        assert b._status().outputs["CH2"] == "off"
        b._end_step()
    if case.endswith("a restart"):
        b.restart()
        b._end_step()
    if case.endswith("a replug"):
        b.replug("supply_status")
        b._end_step()
    if case.endswith("the master on"):
        live(b)
        assert "CH2" not in b._live_now()
    return old


@pytest.mark.parametrize(
    ("case", "b"), _in_turn(OLDER_RECORDS, MACHINES), indirect=["b"]
)
def test_bench_status_takes_no_off_from_an_older_record(b, monkeypatch, case):
    """P3: bench_status's off rests on its own snapshot's readings. An older off
    record put in that snapshot, even with the very same voltage, proves nothing,
    across calls, replugs and restarts alike. Before it is put there, the paired
    supply's own report passes."""
    name, old = case[:3], _an_older_off(b, case)
    driver = b.app.drivers[p.UNIT]
    store = driver._store

    def merge(ctx, snap):
        new = snap | {"channels": snap["channels"] | {name: old}}
        store(ctx, new)
        snap["observed_at"] = new["observed_at"]

    def partial(ctx, snap, **kw):
        snap["master"] = ctx.query("output.state").strip() == "1"

    if case.endswith("not read"):
        monkeypatch.setattr(driver, "_read_state", partial)
    monkeypatch.setattr(driver, "_store", merge)
    if name == "CH1":
        tool = "bench_safe" if "bench_safe" in case else "supply_output_off"
        b.sim.garble_next("MEASURE:VOLTAGE? CH1")
        b._begin(tool, safe=tool == "bench_safe")
        assert not b._call(tool, {}).is_error
        assert b.step.turned_off[0][1]["CH1"] == "unknown"
    else:
        b.status()
        # With the master off, the status's own readings prove a paired CH2 off.
        own = "paired" in case and not case.endswith("the master on")
        assert ("status CH2", "off" if own else "unknown") in b.step.reported_off
    assert b._status().outputs[name] == "off"
    found = f"bench_status reports {name} off without snapshot evidence"
    t.fails(p._verdict(b), found)


@pytest.mark.parametrize("surface", ["status", "snapshot"])
@pytest.mark.parametrize(
    "readings,ok",
    [
        ([("OUTPUT?", "0"), ("ALL", "0,-0.099")], True),
        ([("OUTPUT?", "0"), ("ALL", "0,-0.1")], False),
        ([("OUTPUT?", "0"), ("ALL", "0,-1")], False),
        ([("OUTPUT?", "0"), ("CH2", "0")], False),
        ([("OUTPUT?", "0"), ("ALL", "0,0"), ("ALL", None)], False),
        ([("OUTPUT?", "0"), ("ALL", "0,1"), ("CH2", "0")], False),
        ([("OUTPUT?", "1"), ("ALL", "0,0")], False),
        ([("OUTPUT?", None), ("ALL", "0,0")], False),
        ([("OUTPUT?", "1"), ("ALL", "0,0"), ("OUTPUT?", "0")], False),
        (
            [("OUTPUT?", "1"), ("ALL", "0,0"), ("OUTPUT?", "0"), ("ALL", "0,0")],
            True,
        ),
    ],
)
def test_paired_ch2_needs_its_own_all_slot(surface, readings, ok):
    """Below 0.1 V in an ALL reading after the latest master, itself read off."""
    rows = [
        (text if text == "OUTPUT?" else f"MEASURE:VOLTAGE? {text}", reply)
        for text, reply in readings
    ]
    last = next(reply for text, reply in reversed(readings) if text != "OUTPUT?")
    slot = float((last or "0").split(",")[-1])
    h, snap = _transcript(p.LAYOUT_2220, rows, slot)
    for q in h.witness.queries.values():
        q.mode = "SERIES"
    snap["combine"] = h.sim.combine = "SERIES"
    masters = [reply for text, reply in readings if text == "OUTPUT?"]
    snap["master"] = p._bit(masters[-1])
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

    rows = _BITS + [("MEASURE:VOLTAGE? CH2", "0")]
    h, snap = _transcript(p.LAYOUT_2220, rows)
    h.sim.sent = h.status_sends = [replace(s, channel="CH2") for s in h.sim.sent]
    snap["channels"]["CH2"] = snap["channels"].pop("CH1")
    for mode in ("NONE", "PARALLEL"):
        snap["combine"] = h.sim.combine = mode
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


STATE_OFF = ("off", None, "state", True)


@pytest.mark.parametrize(
    ("lost", "tool", "name", "first", "b"),
    [
        (*case, machine)
        for case, machine in _in_turn(
            [
                ("CHANNEL:OUTPUT?", "supply_status", "CH1", "unknown"),
                ("VOLTAGE:LIMIT?", "supply_status", "CH1", STATE_OFF),
                ("OUTPUT:TIMER?", "supply_status", "CH1", STATE_OFF),
                ("MEASURE:CURRENT? CH1", "supply_output_off", "CH2", "unknown"),
                ("OUTPUT?", "supply_output_off", "CH1", None),
                ("OUTPUT?", "bench_safe", "CH1", None),
            ],
            MACHINES,
        )
    ],
    indirect=["b"],
)
def test_a_lost_reply_leaves_each_off_its_own_verdict(
    b, monkeypatch, lost, tool, name, first
):
    """P1 and P3: a settings read cut short after writing a state verdict keeps it,
    off by its own state bits. A channel an off check never reached gets none, and
    a stop's measured kind never carries over. Then recovery's own state readings,
    or bench_safe's second check, prove every output off."""
    b.bench_safe()
    b._end_step()
    seen = _seen(b, monkeypatch, name)
    b.lost_reply(lost, (tool, {}))
    b._end_step()
    if first == "unknown":
        assert seen[0][0] == "unknown" and not seen[0][3], seen
        assert name == "CH1" or seen[0][2] is None, seen
    elif first is not None:
        assert seen[0] == first, seen
    again = ("off", 0, "measured", True)
    assert seen[-1] == (again if tool == "bench_safe" else STATE_OFF), seen
    assert b.worker.state.health is p.Health.OK
    assert set(b._status().outputs.values()) == {"off"}


@pytest.fixture(params=[p.WithGrant, p.WithGrant2220])
def g(tmp_path, monkeypatch, request):
    yield from _machine(tmp_path, monkeypatch, request.param)


def _damage_ch2s_volts(g, monkeypatch, damage):
    """Put ``damage`` in CH2's part of each ALL reading as the harness judges a
    stored snapshot, then undo it."""
    driver = g.app.drivers[p.UNIT]
    store, slot = driver._store, g.LAYOUT.channels.index("CH2")

    def judged(ctx, snap):
        replies = [
            g.witness.queries[s.seq]
            for s in g.sim.sent[g.snapshot_start :]
            if s.text == "MEASURE:VOLTAGE? ALL" and s.seq in g.witness.queries
        ]
        old = [q.reply for q in replies]
        for q in replies:
            parts = (q.reply or "").split(",")
            if len(parts) == len(g.LAYOUT.channels):
                parts[slot] = damage
                q.reply = ",".join(parts)
        try:
            store(ctx, snap)
        finally:
            for q, reply in zip(replies, old, strict=True):
                q.reply = reply

    monkeypatch.setattr(driver, "_store", judged)


@pytest.mark.parametrize(
    ("tool", "damage", "g"),
    [
        (tool, damage, machine)
        for (tool, damage), machine in _in_turn(
            [
                ("output_on", None),
                ("output_on", "1"),
                ("output_on", "?#!"),
                ("output_on", "VOLTAGE lost"),
                ("set_live", None),
                ("set_live", "0.1"),
                ("set_live", "VOLTAGE lost"),
                ("set_live", "CURRENT lost"),
            ],
            [p.WithGrant, p.WithGrant2220],
        )
    ],
    indirect=["g"],
)
def test_a_readback_judges_ch2_by_its_own_verdict(g, monkeypatch, tool, damage):
    """P1 and P2: a readback's CH2 is measured off by its own ALL volts, which a
    reading of 0.1 V or more, or a garbled one, ends. Fresh state bits don't stand
    in for them. With an ALL reading lost, _read_measured writes nothing and CH2's
    state verdict from the readback's own bits stands."""
    if tool == "output_on":
        g._begin(tool)
        pre = g._call("supply_preview_output_on", {"channels": ["CH1"]})
        args = {"channels": ["CH1"], "expect": pre.structured_content["expect"]}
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
    lost = damage is not None and damage.endswith("lost")
    if lost:
        g.step.fault = True
        g.sim.ignore_next(f"MEASURE:{damage.split()[0]}? ALL")
    elif damage is not None:
        _damage_ch2s_volts(g, monkeypatch, damage)
    result = g._call(
        "bench_armed_call",
        {"tool": "supply_" + tool, "arguments": args | {"timer_s": 300}},
    )
    assert result.is_error == lost, result.content
    if lost:
        assert seen[-2:] == [("off", None, "state", True)] * 2, seen
    else:
        assert seen[-1] == ("off", 0, "measured", damage is None), seen
    assert g._status().outputs["CH2"] == "off"
    if damage is None or lost:
        g._end_step()
    else:
        found = "bench_status reports CH2 off without snapshot evidence"
        t.fails(p._verdict(g), found)


@pytest.mark.parametrize("tool", ["output_on", "set_live"])
def test_a_direct_result_needs_its_own_reading(g, tool):
    """P5 (R7-02): output_on's and set_live's own results get the cache's
    per-record check: after a garbled ALL voltage the result is unknown, and a
    result saying off there is a finding."""
    if tool == "output_on":
        g.sim.garble_next("MEASURE:VOLTAGE? ALL")
        g.armed_on_from_preview(600, None, None)
        name = "CH2"
    else:
        g.armed_on_from_preview(600, None, None)
        g._end_step()
        hold = g.sim.hold_next("VOLTAGE 0.5")

        def expire(timeout):
            g.clock.sleep(1.1)
            return True

        hold.wait = expire
        g.sim.garble_next("MEASURE:VOLTAGE? ALL")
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
        for text in ("OUTPUT?", "INSTRUMENT:COMBINE:OFF")
    ]
    return s, {
        "sends": sends,
        "send_indices": {q.seq: 0 for q in sends},
        "combine_ends": {sends[-1].seq: 0},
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
    ("gap", "combining"),
    _in_turn(
        ["value off", "enable off", "value", "state", "install", "target"], MACHINES
    ),
    indirect=["combining"],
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
    s.send("OUTPUT?")
    leave = s.send("INSTRUMENT:COMBINE:OFF")
    notices = [t.standing("CH2", target="6")]
    assert not t.check_limits(s, combine_ends={leave.seq: 0}, end={"notices": notices})
    assert s.oracle.leave_due == {"CH2"}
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


@pytest.mark.parametrize(
    ("changes", "combining"),
    _in_turn([("NONE",), ("PARALLEL",), ("NONE", "SERIES"), ()], MACHINES),
    indirect=["combining"],
)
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


def test_grant_machine_records_the_end_of_a_live_change(g):
    g.armed_on_from_preview(600, None, None)
    g._end_step()
    g.armed_set_live_from_status(0.5, 0.1, 500)
    x = g._observed()
    op = next(key for key, mark in x.commits.items() if mark.item == o.SET_LIVE)
    assert op in x.outcomes
    assert x.commits[op].seq < x.outcomes[op].seq
    assert not g.oracle.check(x)
