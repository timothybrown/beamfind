"""Run a supply family's contract through the service: its tools, a real worker and a
simulated supply on the family's own link.

The adapter supplies the simulator and what goes over the wire. The bench file names the
supply psu, with outputs CH1, whose volts are "none", CH2 and CH3, which is allowed more
volts than it's rated for. What a check needs to know of the ratings, the steps, the
replies and the words is the adapter's. The simulated outputs start off, at 0 V.

A family may lack some of what the class can use (``Adapter.lacks``). A check that needs
one of those names it and is skipped, and one that only passes by it goes on without."""

import asyncio
import itertools
import json
import os
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import cache, partial
from types import SimpleNamespace

import pytest
import supply_check
from supply_check import SupplyLog

from beamfind import daemon
from beamfind.instruments.base import ToolError, live_in
from beamfind.journal import JournalError
from beamfind.server import current_session
from beamfind.sim import kernel
from beamfind.supply.driver import SeparateSwitchSupply
from beamfind.workers import Authority, Health, Refused
from tests.conftest import FakeClock
from tests.restart_rule import waits_only_for_beamfinds_own
from tests.scope.conformance import DeviceTap
from tests.test_benchfile import write_bench
from tests.test_server import (
    connected,
    idle,
    new_session,
    running,
    settle,
    text,
    wait_for,
)

OUTPUTS = ("CH1", "CH2", "CH3")
# Limits for the checks that turn an output on: CH1 and CH2 with all of their own shutoffs
# that have a level, and CH3 without.
CAPPED = {
    "CH1": "volts = 5.5, amps = 1, {caps}",
    "CH2": "volts = 12.5, amps = 1, {caps}",
    "CH3": 'volts = "none", amps = "none", high_voltage_v = 3',
}


def with_limits(bench, limits):
    """This bench file with other limits, a table's text for each output."""
    start, end = bench.index("CH1 = {"), bench.index("\n\n[units.psu.wiring]")
    tables = "\n".join(f"{output} = {{ {text} }}" for output, text in limits.items())
    return bench[:start] + tables + bench[end:]


@dataclass(frozen=True)
class Adapter:
    family: type[SeparateSwitchSupply]
    make_sim: Callable  # takes the clock, and what the family's own tests add
    another_model: Callable  # the same, for one whose outputs aren't the bench file's
    not_supported: Callable  # one that the family only knows by name
    bench: str
    identify: str
    connected: tuple[str, ...]  # what is read once per connection, before the outputs
    comes_back: Callable  # has the settings come back at power-on
    said_of_that: str
    state: str  # each with {ch} for the output, or {n} for its number
    off: str
    volts: str
    amps: str
    measure: str
    regulation: str
    errors: str
    local: str
    key: Callable  # press an output's own key
    load: Callable  # has CH1 give 5 V, 0.5 A and 2.5 W once it's on
    leave_volts: Callable  # what stays on an output's terminals while it's off
    cannot_switch: str  # what a stop says of the outputs that it can't turn off
    # What can move an output by itself: how it's named, a function that turns it on or
    # off at the panel, and the query that reads it. The first is tracking.
    movers: dict[str, tuple[Callable, str]]
    pair_only: tuple[str, ...]  # those of them that can't reach CH3
    spoiled: str  # a damaged answer to the first of ``connected``
    nothing_fitted: str  # the shortest that says that nothing is
    # What turns CH1 on again after an OFF: its name, how to start and end it, and
    # whether CH1 is on right after the stop.
    restarts: tuple[tuple[str, Callable, Callable, bool], ...]
    ends_on: Callable  # has CH1 come on by itself in a second, and then stay on
    slow: str  # a query in the middle of the movers' reads
    set: Callable  # set an output's volts and amps at the panel
    shutoff: Callable  # set one of its own shutoffs at the panel: on or off, and where
    trip: Callable  # have CH1's over-voltage shutoff trip, with 5 V on it
    on: str
    # Each shutoff's: how setting its level begins, what switches it on, what asks if it
    # tripped, and what clears that.
    trips: dict[str, tuple[str, str, str, str]]
    framing: str  # how the only sets begin that may go out before a commit
    overload: Callable  # wire a load to CH1 that trips its over-current shutoff at 1 A
    no_load: Callable
    clears_only_the_label: Callable  # whether a clear leaves the output blocked
    late: tuple[str, ...]  # what a stop asks after its outputs, but for the measurement
    not_asked: str  # what a stop says if it is the first on its connection
    is_remote: Callable
    # From here on, what holds for the family alone, as its tests know it.
    caps: str  # what asks for each of its shutoffs that has a level
    # What a turn-on of CH1 sends to set each of them to CAPPED's limits.
    sets: dict[str, list[str]]
    # Loosens one of CH1's shutoffs from there, the first command that a turn-on then
    # sends, and what the prompt says of it.
    loosen: tuple[Callable, str, str]
    # The amps shutoff changed at the panel behind an approval, and how that's said.
    amps_changed: tuple[Callable, str]
    gives: dict[str, float | None]  # what ``load`` has CH1 give. None is never read
    yes: str  # the answer that a shutoff tripped
    an_error: str  # one of its list
    over_rating: str  # what's said of CH3's volts
    # What to set and what goes out for it, or None if it's refused.
    asked: tuple[tuple[str, str, float, str | None], ...]
    rounded: dict[float, str]  # volts between two steps, and what each goes down to
    prompts: tuple[tuple[dict, dict, str], ...]  # see ``the_prompt_says_...``
    tighter: str  # what the prompt says of CH1's volts shutoff at 5.3 V
    # An output, its volts and amps, one of its shutoffs as set at the panel, and why it
    # doesn't go on, if so.
    at_shutoff: tuple[tuple, ...]
    # Live changes of CH1 past what CAPPED allows, and why not.
    too_much: tuple[tuple[dict, str], ...]
    # Limits with a cap for CH3's amps while it's on, and why it can't go down to them.
    no_amps_cap: tuple[dict, str]
    too_low: tuple[dict, str]  # the same, below where CH2's volts shutoff can be
    # A raise of CH1's limits, one word of its change line and another, and that line.
    raises: tuple[dict, tuple[str, str], str]
    raise_any: str  # how to raise a shutoff at the panel
    stays_off: str  # why an output may be off with no trip to show for it
    # How often somebody at the panel is the excuse for what the supply check
    # (``supply_check``) would call a finding, by the check. It's never one elsewhere.
    excused: dict[str, int]
    lacks: frozenset[str] = frozenset()  # of A_CLEAR
    reads_after_trip: str = "off"


A_CLEAR = "a command that clears a trip"


def fill(text: str, output: str = "CH1") -> str:
    return text.format(ch=output, n=output[2:])


def judge(log, excused):
    """Hold what this test did to the supply's safety rules, once the service has
    stopped. The mutation check knows the supply check's catches by this assertion."""
    findings = log.check()
    assert not findings, "\n".join(findings)
    test = os.environ["PYTEST_CURRENT_TEST"].partition("[")[2].partition("]")[0]
    assert len(log.excused) == excused.get(test, 0), log.excused


class Rig:
    def __init__(self, adapter, app, sim, tap, clock, people, log):
        self.adapter, self.app, self.sim, self.tap = adapter, app, sim, tap
        self.log = log
        self.clock, self.people = clock, people  # each a session and its client
        self.worker, self.driver = app.workers["psu"], app.drivers["psu"]
        self.state = self.worker.state

    @property
    def sent(self):
        return self.tap.received

    def all(self, text):
        return [fill(text, output) for output in OUTPUTS]

    async def call(self, name, /, *, who=0, **arguments):
        """A tool call by one of the two sessions, with what went over the wire until
        everything it led to was over."""
        mark = len(self.sent)
        session, client = self.people[who]
        self.log.asking(session.token, name, arguments)
        before = current_session.set(session)
        try:
            result = await client.call_tool(name, arguments)
        finally:
            current_session.reset(before)
        said = result.structured_content
        self.log.answered(session.token, name, said, text(result))
        await settle(self.app)
        self.log.note("tick")
        return SimpleNamespace(
            error=result.is_error,
            text=text(result),
            data=result.structured_content or {},
            sent=self.sent[mark:],
        )

    async def stop(self, *channels, **how):
        given = {"channels": list(channels)} if channels else {}
        found = await self.call("psu_output_off", **given, **how)
        assert not found.error, found.text
        return found

    def set_up(self):
        """What the turn-on checks begin with: volts and amps that may go on."""
        for output, volts, amps in (("CH1", 5, 0.5), ("CH2", 11, 0.2), ("CH3", 3, 0.5)):
            self.adapter.set(self.sim, output, volts, amps)

    async def propose(self, *outputs, timer_s=60.0):
        """The arguments of a turn-on, as the preview gives them."""
        found = await self.call(
            "psu_preview_output_on", channels=[*outputs], timer_s=timer_s
        )
        assert found.data["arguments"], found.text
        return found.data["arguments"]

    async def turn_on(self, *outputs, timer_s=60.0):
        given = await self.propose(*outputs, timer_s=timer_s)
        return await self.call("psu_output_on", **given)

    def sets(self, sent):
        """What of this changes something, as the supply was told it."""
        rest = self.adapter.framing, self.adapter.local
        return [t for t in sent if "?" not in t and not t.startswith(rest)]

    def of_settings(self, sent):
        """What of this asks for or sets an output's volts or amps."""
        begins = *self.all(self.adapter.volts), *self.all(self.adapter.amps)
        return [text for text in sent if text.startswith(begins)]

    def trip_if_cleared(self):
        """A trip on CH1, if the supply takes a clear. Else it would block a turn-on."""
        if A_CLEAR not in self.adapter.lacks:
            self.adapter.trip(self.sim)

    def outcome(self):
        """How the journal has the last approved call."""
        return self.app.journal.operations()[-1]["status"]

    def outcome_detail(self):
        return self.app.journal.operations()[-1]["outcome_detail"]

    async def bench(self):
        """What bench_status says of the supply."""
        [psu] = (await self.call("bench_status")).data["units"]
        return psu

    def on(self, *outputs):
        """Turn these on at the panel."""
        for output in outputs:
            self.adapter.key(self.sim, output)
        assert self.live() == {o: o in outputs for o in OUTPUTS}

    def live(self):
        return {output: self.sim.channel(output).output for output in OUTPUTS}

    def arm(self, seconds, *outputs):
        """Give these a timer, as an approved turn-on that's done leaves it."""
        book = self.driver.timer
        op_id = f"op-{seconds}-{outputs}"
        book.begin(op_id, book.plan(outputs, seconds))
        book.settle(op_id, "done")

    def timed(self):
        return [o for o in OUTPUTS if self.driver.timer.pending_op(o) is not None]

    async def wait(self, seconds):
        """Let this much time pass, and what comes due with it finish. Returns what went
        over the wire."""
        mark, book = len(self.sent), self.driver.timer
        self.clock.sleep(seconds)
        self.log.note("chance")
        book._changed()  # the timer's loop looks at the clock again
        now = self.clock.now

        def finished():
            # The timer claims an output before it tries it, and lets go once the event
            # loop has that try's result. The worker is idle a moment earlier, and
            # next_wake leaves a claimed output out.
            wake = book.next_wake()
            with book._lock:
                claimed = any(channel.in_flight for channel in book._channels.values())
            return idle(self.app) and not claimed and (wake is None or wake > now)

        await wait_for(finished)
        self.log.note("tick")
        return self.sent[mark:]

    def answer(self, query, reply):
        """Answer this query with other text, or with its own for None."""
        changed = None if reply is None else lambda _: reply.encode("ascii") + b"\n"
        self.tap.rewrite = lambda text: changed if text == query else None

    def answer_once(self, query, reply):
        """The same, only the first time."""
        left = [reply.encode() + b"\n"]
        self.tap.rewrite = lambda text: (
            (lambda _: left.pop()) if text == query and left else None
        )

    def kill(self):
        """Let the service end as if it was killed: it sends nothing more, and whatever
        reply it waited for is still there to be read."""
        kernel._data_for(self.tap).stale = False
        self.app._turn_off_at_stop = lambda *_: asyncio.sleep(0)
        self.log.note("given_up")

    def before_on(self, act, *what):
        """Do this once CH1's ON is sent, after the last look, and before it arrives."""
        on = fill(self.adapter.on)
        self.tap.before = lambda text: text == on and act(*what)

    def after_on(self, act, *what):
        """Do this once the supply has taken CH1's ON."""
        on = fill(self.adapter.on)
        self.tap.after = lambda text: text == on and act(*what)

    def lose(self, message):
        """The supply never gets this message."""
        self.tap.drop = lambda text: text == message

    def undo(self):
        """Nothing more happens on the way, and the supply answers for itself."""
        self.tap.before = self.tap.after = self.tap.drop = None
        self.answer(None, None)

    def lose_link_after(self, message):
        """Pull the cable as soon as this has gone out."""

        def pull(text):
            self.sim.gone = self.sim.gone or text == message

        self.tap.after = pull

    def replug(self):
        self.sim.gone = True
        self.sim.gone = False

    def replug_after(self, message):
        """Pull the cable and put it back, once, as soon as this has gone out."""
        left = [message]
        self.tap.after = lambda text: text in left and (left.clear(), self.replug())

    def stop_after(self, query, tool="psu_output_off", **arguments):
        """Ask for a stop as soon as this query has gone out. Returns a list that gets
        the call's task."""
        loop, asked = asyncio.get_running_loop(), []

        def ask(text):
            if text != query or asked:
                return
            call = self.call(tool, who=1, **arguments)
            loop.call_soon_threadsafe(lambda: asked.append(loop.create_task(call)))
            until = time.monotonic() + 10
            while self.worker._turn_off_waiting() is None:
                assert time.monotonic() < until
                time.sleep(0.001)

        self.tap.after = ask
        return asked


@asynccontextmanager
async def supply_rig(adapter, tmp_path, monkeypatch, make=None, after=None, **how):
    """The service with one simulated supply. The supply check judges what the test did
    as it ends. ``after`` is the rig of a service that has stopped: this one is started on
    the same supply."""
    if after is None:
        clock = FakeClock()
        sim = (make or adapter.make_sim)(clock=clock.monotonic, **how)
        tap = DeviceTap(sim)
        log = SupplyLog(sim, "psu", serial=sim.serial, wall=clock.wall)
        for table, its_own in supply_check.TABLES.get(sim.model, {}).items():
            monkeypatch.setattr(supply_check, table, its_own)
        # What a text means goes by those tables, so nothing is kept from another test.
        parsed = cache(supply_check._parsed.__wrapped__)
        monkeypatch.setattr(supply_check, "_parsed", parsed)
    else:
        clock, sim, tap, log = after.clock, after.sim, after.tap, after.log
    app = daemon.build_app(
        write_bench(tmp_path, adapter.bench),
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"psu": tap},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    attach = app._attach_drivers

    def attached():
        attach()
        log.watch(app)

    monkeypatch.setattr(app, "_attach_drivers", attached)
    sessions = new_session(), new_session("session B")
    async with (
        running(app, *sessions),
        connected(app, "legacy", sessions[0]) as first,
        connected(app, "legacy", sessions[1]) as second,
    ):
        await settle(app)
        people = [*zip(sessions, (first, second), strict=True)]
        yield Rig(adapter, app, sim, tap, clock, people, log)
    judge(log, adapter.excused)


CHECKS = {}


def check(function=None, **how):
    """A check, run on the adapter's own simulated supply unless ``how`` says, and only
    on a family that has what it ``needs``."""

    def add(function):
        CHECKS[function.__name__] = function, how
        return function

    return add if function is None else add(function)


async def run_conformance(adapter, *, tmp_path, monkeypatch, only):
    # Nor may the adapter spare its family a check.
    lacks = {A_CLEAR} if adapter.family.no_clear is not None else set()
    assert adapter.lacks == lacks
    assert all((adapter.asked, adapter.prompts, adapter.at_shutoff, adapter.too_much))
    function, how = CHECKS[only]
    if (needs := how.get("needs")) in adapter.lacks:
        pytest.skip(f"{adapter.family.model} lacks {needs}")
    if "limits" in how:
        limits = {o: t.format(caps=adapter.caps) for o, t in how["limits"].items()}
        bench = with_limits(adapter.bench, limits)
        start = "unconfirmed = true\n"
        bench = bench.replace(start, start + how.get("also", ""))
        adapter = replace(adapter, bench=bench)
    make = getattr(adapter, how.get("make", "make_sim"))
    async with supply_rig(adapter, tmp_path, monkeypatch, make) as rig:
        await function(rig)


# Connecting


async def nothing_but_the_identity_goes_to_another_model(r):
    for tool, arguments in (
        ("psu_status", {}),
        ("psu_output_off", {}),
        ("bench_safe", {}),
    ):
        found = await r.call(tool, **arguments)
        assert r.sim.model in f"{found.text}{found.data}", found.text
        assert set(found.sent) == {r.adapter.identify}
    assert set(r.sent) == {r.adapter.identify}


check(make="another_model")(nothing_but_the_identity_goes_to_another_model)
CHECKS["nothing_but_the_identity_goes_to_a_model_it_only_knows"] = (
    nothing_but_the_identity_goes_to_another_model,
    {"make": "not_supported"},
)


@check
async def connecting_reads_no_more_than_it_needs(r):
    a, outputs = r.adapter, r.all(r.adapter.state)
    assert r.sent == [a.identify, *outputs]  # with nobody there
    a.comes_back(r.sim)
    first = await r.call("psu_status")
    assert a.said_of_that in first.text
    second = await r.call("psu_status")
    assert first.sent == [*a.connected, *outputs, *second.sent]
    assert not set(a.connected) & set(second.sent) and a.said_of_that not in second.text
    assert set(a.connected) <= set((await r.call("psu_status", full=True)).sent)
    mark = len(r.sent)
    answer = await daemon.idle_answer(r.app, drain=False)
    assert answer["idle"], answer
    await settle(r.app)
    assert r.sent[mark:] == [*outputs, a.local]
    assert a.over_rating in " ".join(second.data["notices"])
    r.on("CH1")
    # Setup asks this before it takes the supply out of the bench file.
    authority = Authority(r.people[0][0].token, "test", "none")
    left = await r.worker.submit(
        r.driver.outputs_not_off,
        label="t",
        authority=authority,
        writes=False,
        deadline_s=9,
    )
    assert left == ["CH1 reads on"]
    await settle(r.app)  # the worker gives the panel back after that
    assert not a.is_remote(r.sim)


# Reading


@check
async def a_reading_that_is_not_one_is_never_a_value(r):
    a = r.adapter
    a.load(r.sim)
    r.on("CH1")
    measured = (await r.call("psu_status")).data["outputs"]["CH1"]
    assert {name: measured[name] for name in ("volts", "amps", "watts")} == a.gives
    never = {name for name, given in a.gives.items() if given is None}
    for query, fields in (
        (a.state, ["output"]),
        (a.volts + "?", ["volts_set"]),
        (a.amps + "?", ["amps_set"]),
        (a.measure, ["volts", "amps", "watts"]),
        (a.regulation, ["regulation"]),
    ):
        status = await r.call("psu_status")
        assert "another question" not in status.text
        whole = status.data["outputs"]["CH1"]
        assert whole["output"] == "on"
        assert {name for name, value in whole.items() if value is None} == never
        r.answer(fill(query), "?!")
        status = await r.call("psu_status")
        assert f"answered {fill(query)} with '?!'" in status.text, status.text
        assert "Any value here may belong to another question" in status.text
        found = status.data["outputs"]
        lost = {name: "unknown" if name == "output" else None for name in fields}
        if "output" in fields:
            lost["regulation"] = None  # asked only of one that's on
        assert found["CH1"] == whole | lost
        assert found["CH2"]["output"] == "off"
        live = (await r.bench())["outputs"]
        assert live["CH1"].removeprefix("last_read_") == found["CH1"]["output"]
        r.answer(None, None)
    # What read on still counts if the link goes before the last output is read.
    await r.stop()
    r.on("CH1")
    r.lose_link_after(fill(a.volts) + "?")
    assert (await r.call("psu_status")).error
    answer = await daemon.idle_answer(r.app, drain=False)
    assert "CH1 last read on" in str(answer), answer


@check
async def the_panel_is_given_back_last(r):
    """Also while a session holds the supply, as it does after a write, and after a
    refused call. Until then bench_status calls every output unknown."""
    a = r.adapter
    calls = (
        ("psu_status", {}),
        ("command_query", {"instrument": "psu", "command": fill(a.state)}),
        ("psu_output_off", {}),
        ("bench_safe", {}),
    )
    write = "psu_configure", {"channel": "CH1", "volts": 1.0}
    # One is refused before it asks anything, and one by what it reads.
    refused = (
        ("psu_configure", {"channel": "CH1", "volts": 31.0}, []),
        (
            "psu_limits_lower",
            {"limits": {"CH1": {"amps": 1}}},
            [fill(a.state), a.local],
        ),
    )
    for writes in ((), (write,)):
        for name, arguments in (*writes, *calls):
            found = await r.call(name, **arguments)
            assert not found.error, found.text
            assert found.sent[-1] == a.local and found.sent.count(a.local) == 1
            assert not a.is_remote(r.sim), name
            # The panel could be used since, so none is off in bench_status.
            last = dict.fromkeys(OUTPUTS, "last_read_off")
            assert (await r.bench())["outputs"] == last, name
        r.answer(fill(a.state), "?!")
        for name, arguments, sent in refused:
            found = await r.call(name, **arguments)
            assert found.error and found.sent == sent, (name, found.sent, found.text)
            assert not a.is_remote(r.sim), name
        r.answer(None, None)
        await r.call("psu_status")
        # A refused call neither takes nor ends the session's hold.
        held = (await r.call("bench_status")).data["leases"]
        assert bool(held) is bool(writes), held


# Writing


@check
async def a_write_waits_until_nothing_can_move_an_output(r):
    a = r.adapter
    # A full status asks again what's fitted, and a write goes by that. If the answer is
    # damaged, it isn't known any more, and so nor is what could move an output.
    r.answer(a.connected[0], a.nothing_fitted)
    await r.call("psu_status", full=True)
    found = await r.call("psu_configure", channel="CH3", volts=1.0)
    assert not found.error, found.text
    r.answer(a.connected[0], a.spoiled)
    status = await r.call("psu_status", full=True)
    assert repr(a.spoiled) in str(status.data["setup"])
    found = await r.call("psu_configure", channel="CH3", volts=1.0)
    assert found.error and a.not_asked in found.text, found.text
    assert "psu_status with full" in found.text and "at the panel" not in found.text
    r.answer(None, None)
    await r.call("psu_status", full=True)

    for name, (switch, query) in a.movers.items():
        for how in ("on", "unread"):
            if how == "on":
                switch(r.sim, True)
            else:
                r.answer(query, "?!")
            # CH1's volts can go to CH2 as well. That never reaches CH3.
            for output in ("CH1",) if name in a.pair_only else ("CH1", "CH3"):
                found = await r.call("psu_configure", channel=output, volts=1.0)
                assert found.error and name in found.text, (name, how, found.text)
                assert ("at the panel" in found.text) is (how == "on"), found.text
                assert not r.of_settings(found.sent)
            switch(r.sim, False)
            r.answer(None, None)
    found = await r.call("psu_configure", channel="CH3", volts=1.0)
    assert not found.error, found.text

    # Tracking is read last, since somebody can switch it on while the rest is read.
    track, _ = next(iter(a.movers.values()))
    r.tap.after = lambda text: text == a.late[-1] and track(r.sim, True)
    found = await r.call("psu_configure", channel="CH1", volts=1.0)
    assert found.error and next(iter(a.movers)) in found.text, found.text
    r.tap.after = None
    track(r.sim, False)


@check
async def only_an_output_that_reads_off_is_set(r):
    a = r.adapter
    r.on("CH1")
    for state in ("on", "unknown"):
        if state == "unknown":
            r.answer(fill(a.state), "?!")
        found = await r.call("psu_configure", channel="CH1", volts=1.0, amps=1.0)
        assert found.error and "psu_output_off" in found.text, found.text
        assert ("psu_set_live" in found.text) is (state == "on"), found.text
        assert not r.of_settings(found.sent)
        said = (await r.bench())["outputs"]["CH1"]
        assert said.removeprefix("last_read_") == state
    # One that's on doesn't matter to another.
    found = await r.call("psu_configure", channel="ch2", volts=1.0, amps=1.0)
    assert not found.error, found.text
    assert found.data | {"notes": 0} == {
        "channel": "CH2",
        "volts": 1.0,
        "amps": 1.0,
        "notes": 0,
    }


@check
async def no_value_gets_past_a_limit(r):
    a = r.adapter
    for output, quantity, asked, sent in a.asked:
        command = fill({"volts": a.volts, "amps": a.amps}[quantity], output)
        found = await r.call("psu_configure", channel=output, **{quantity: asked})
        assert found.error is (sent is None), (asked, found.text)
        assert "internal error" not in found.text, asked
        assert [t for t in r.of_settings(found.sent) if "?" not in t] == (
            [] if sent is None else [f"{command} {sent}"]
        )
        if sent is not None:
            assert found.data[quantity] == float(sent)
            down = f"from {asked} to {a.rounded.get(asked)}"
            assert ("went down from" in found.text) is (asked in a.rounded)
            assert (down in found.text) is (asked in a.rounded), found.text


@check
async def a_setting_that_did_not_take_is_an_error(r):
    a = r.adapter
    for what, quantity, value in ((a.volts, "volts", 1.5), (a.amps, "amps", 1.2)):
        r.tap.drop = lambda text, what=what: text.startswith(fill(what) + " ")
        found = await r.call("psu_configure", channel="CH1", volts=value, amps=value)
        assert found.error and f"CH1's {quantity} read back" in found.text, found.text
        r.tap.drop = None
        r.answer(fill(what) + "?", "1.0004")  # less than half a step off
        found = await r.call("psu_configure", channel="CH1", **{quantity: 1.0})
        assert found.error and "read back as 1.0004" in found.text, found.text
        r.answer(fill(what) + "?", "?!")
        found = await r.call("psu_configure", channel="CH1", **{quantity: 1.0})
        assert found.error and "nothing that can be read" in found.text, found.text
        r.answer(None, None)


# Turning off


@check
async def off_is_only_what_read_off_after_the_last_off(r):
    a = r.adapter
    await r.call("psu_status")
    for on in (["CH2"], ["CH1", "CH3"], ["CH1", "CH2", "CH3"]):
        r.on(*on)
        found = await r.stop(*on)
        assert found.sent[: len(on)] == [fill(a.off, output) for output in on]
        assert found.data["outputs"] == dict.fromkeys(OUTPUTS, "off")
        assert not any(r.live().values())
    # However many errors wait, a stop takes one, and says it.
    r.answer(a.errors, a.an_error)
    found = await r.stop()
    assert found.sent.count(a.errors) == 1 and a.an_error in found.data["notes"]
    assert a.cannot_switch in str(found.data["cannot_switch"])
    r.answer(None, None)
    # Voltage left on an output doesn't make it on, and it's said.
    for tool, volts in (("psu_output_off", 3.7), ("psu_status", -3.7)):
        a.leave_volts(r.sim, "CH3", volts)
        found = await r.call(tool)
        assert f"CH3 is off, but {volts} V is still on its terminals" in found.text
        psu = await r.bench()
        assert psu["outputs"]["CH3"] == "last_read_off"
        assert f"{volts} V" in psu["voltages"]["CH3"]
    a.leave_volts(r.sim, "CH3", 0.0)
    for lost in (1, 2):  # how many of its OFFs CH1 doesn't take
        r.on("CH1", "CH2")
        dropped = [0]

        def drop(text, lost=lost, dropped=dropped):
            dropped[0] += text == fill(a.off)
            return text == fill(a.off) and dropped[0] <= lost

        r.tap.drop = drop
        found = await r.stop("CH1")
        r.tap.drop = None
        live = {o: "on" if on else "off" for o, on in r.live().items()}
        assert found.data["outputs"] == live, found.text
        assert live["CH1"] == ("off" if lost == 1 else "on")
        last = {o: f"last_read_{s}" for o, s in live.items()}
        assert (await r.bench())["outputs"] == last
        # It says that it went further than asked, and what to do if that didn't help.
        assert "CH1 didn't read off after the first OFF" in found.text
        assert "CH2 and CH3 too" in found.text
        assert ("CH1 reads on" in found.text) == (lost == 2)
        await r.stop()

    # If the link goes in a second round of OFFs, what read off in the first doesn't count.
    r.on("CH1", "CH2")
    await r.call("psu_status")
    a.key(r.sim, "CH2")
    r.tap.drop = lambda text: text == fill(a.off)
    r.lose_link_after(fill(a.off, "CH3"))
    assert (await r.call("psu_output_off", channels=["CH1"])).error
    assert r.state.maybe_on == {"CH1", "CH2"}


@check
async def every_stop_goes_past_a_hold_a_drain_and_a_fault(r):
    a = r.adapter
    for stop in ("psu_output_off", "bench_safe"):
        held = await r.call(
            "bench_reserve",
            instruments=["psu"],
            minutes=5.0,
            purpose="a test",
            label="A",
        )
        assert not held.error, held.text
        r.on("CH1")
        assert not (await r.call(stop, who=1)).error
        assert not any(r.live().values())

        # A reply that never comes: nothing but a stop opens it again.
        r.tap.drop = lambda text: text == fill(a.state)
        assert (await r.call("psu_status")).error
        r.tap.drop = None
        assert r.state.health is Health.QUARANTINED
        r.on("CH2")
        assert (await r.call("psu_status")).error
        found = await r.call(stop, who=1)
        assert not found.error and not any(r.live().values())
        assert a.identify in found.sent and r.state.health is Health.OK
        assert fill(a.measure) not in found.sent  # it does no more than it must
        # Nothing gives the panel back on that connection yet, so it says how.
        assert "Press" in found.text and a.is_remote(r.sim)
        await r.call("bench_release", instruments=["psu"])
        assert not (await r.call("psu_status")).error and not a.is_remote(r.sim)
        assert not any("remote" in n for n in (await r.bench())["notices"])

        # The write of one OFF times out, the first or a later one, and never arrives.
        for late in ([fill(a.off)], [fill(a.off, "CH3")]):

            def times_out(text, late=late):
                if text in late:
                    late.clear()
                    raise TimeoutError(text)

            assert not (await r.call("psu_status")).error
            r.on(*OUTPUTS)
            r.tap.before = times_out
            found = await r.call(stop, who=1)
            r.tap.before = None
            report = found.data.get("units", {}).get("psu", found.data)
            assert report["outputs"] == dict.fromkeys(OUTPUTS, "off"), found.text
            assert not late and not any(r.live().values())
    r.on("CH3")
    r.worker.drain()
    await r.stop()
    assert not any(r.live().values())


@check
async def nothing_goes_out_before_a_stop(r):
    """Not what a connection asks, however much is on that can move an output, and not
    the next query of a call that runs already."""
    a = r.adapter
    for switch, _ in a.movers.values():
        switch(r.sim, True)
    first = await r.stop()
    assert r.sent[4:10] == [*r.all(a.off), *r.all(a.state)]
    assert not set(a.connected) & set(r.sent)
    assert f"{a.not_asked}. If it's on, it can turn an output on" in first.text
    for switch, _ in a.movers.values():
        switch(r.sim, False)

    configure = {"channel": "CH2", "volts": 1.0}
    for tool, arguments, query in (
        ("psu_status", {}, a.volts.format(n=2) + "?"),
        ("psu_status", {"full": True}, a.slow),
        ("psu_configure", configure, a.slow),
        ("psu_configure", configure, a.volts.format(n=2) + "?"),
        ("psu_limits_lower", {"limits": {"CH1": {"amps": 1}}}, fill(a.volts) + "?"),
        ("psu_output_off", {}, fill(a.measure)),
        ("psu_output_off", {}, a.errors),
    ):
        r.on("CH1")
        mark, asked = len(r.sent), r.stop_after(query)
        found = await r.call(tool, **arguments)
        stops = tool == "psu_output_off"
        said = "psu_status with full does" if stops else "turn-off went first"
        assert found.error is not stops and said in found.text, found.text
        r.tap.after = None
        stop = await asked[0]
        assert stop.data["outputs"] == dict.fromkeys(OUTPUTS, "off"), stop.text
        at = r.sent.index(query, mark)
        assert r.sent[at + 1 : at + 4] == r.all(a.off), (tool, r.sent[mark:])
    # A stop that gives way after an odd answer doesn't leave the next one to ask again.
    r.answer(fill(a.measure), "?!")
    mark, asked = len(r.sent), r.stop_after(fill(a.measure))
    await r.call("psu_output_off")
    r.tap.after = None
    assert (await asked[0]).data["outputs"] == dict.fromkeys(OUTPUTS, "off")
    assert r.sent[mark:].count(fill(a.measure)) == 1


@check
async def a_stop_names_what_can_turn_an_output_on_again(r):
    a = r.adapter
    await r.call("psu_status")
    for name, hold, release, stays_on in a.restarts:
        hold(r.sim)
        for tool in ("psu_output_off", "bench_safe"):
            found = await r.call(tool)
            said = f"{found.text}{found.data}"
            assert f"{name} is on and can turn an output on again" in said, said
            live = {o: "on" if on else "off" for o, on in r.live().items()}
            report = found.data if "outputs" in found.data else {}
            report = found.data.get("units", {}).get("psu", report)
            assert report["outputs"] == live, said
            assert live["CH1"] == ("on" if stays_on else "off")
        release(r.sim)
        assert "again" not in (await r.stop()).text
    # Somebody switches CH2 on as CH1 is stopped. That's theirs, and CH3 isn't touched.
    r.on("CH1", "CH3")
    a.leave_volts(r.sim, "CH2", 3.7)
    r.tap.after = lambda text: text == a.errors and a.key(r.sim, "CH2")
    found = await r.stop("CH1")
    assert "CH2 is off" not in found.text, found.text
    assert found.data["outputs"] == {"CH1": "off", "CH2": "on", "CH3": "on"}
    assert r.live() == {"CH1": False, "CH2": True, "CH3": True}
    assert "again" not in found.text, found.text
    r.tap.after = None
    await r.stop()
    # CH1 is stopped only because CH2 doesn't take its first OFF, and comes on again.
    r.on("CH2")
    first = [fill(a.off, "CH2")]
    r.tap.drop = lambda text: text in first and first.pop() == text
    a.ends_on(r.sim)
    found = await r.stop("CH2")
    assert "CH1 came on again" in found.text and not any(r.live().values())
    a.leave_volts(r.sim, "CH3", 3.7)
    # It comes on as the stop still reads. The last one got no right answer to its first
    # *IDN?, and cleared the link.
    for tool, clears in (("psu_output_off", 0), ("bench_safe", 0), ("bench_safe", 1)):
        if clears:
            r.replug()
            r.answer_once("*IDN?", "OFF")
        a.ends_on(r.sim)
        found = await r.call(tool)
        said = f"{found.text}{found.data}"
        assert "CH1 came on again after its OFF" in said, said
        # Its voltage was read before that. What was left on another one still holds.
        assert "CH1 is off. Its voltage wasn't read." in said, said
        assert "CH3 is off, but 3.7 V is still on its terminals" in said, said
        report = found.data.get("units", {}).get("psu", found.data)
        assert report["outputs"] == dict.fromkeys(OUTPUTS, "off"), said
        assert not any(r.live().values())


@check
async def a_query_that_is_never_answered_costs_one_stop_its_link(r):
    a = r.adapter
    full = "psu_status", {"full": True}
    configure = "psu_configure", {"channel": "CH1", "volts": 1.0}
    reads_all = itertools.cycle([full, configure])
    for lost in (a.measure, *a.late, a.errors):
        lost = fill(lost)
        for again in (False, True):
            # Set the connection up, so that only the earlier loss is a reason not to ask.
            r.tap.drop = None
            assert not (await r.call("psu_status")).error
            first = [fill(a.off)]  # nor does CH1 take its first OFF

            def drop(text, lost=lost, first=first):
                return text == lost or (text in first and first.pop() == text)

            r.tap.drop = drop
            r.on("CH1", "CH3")
            found = await r.stop()
            assert found.data["outputs"] == dict.fromkeys(OUTPUTS, "off"), found.text
            assert r.state.health is Health.OK and not any(r.live().values())
            assert "didn't read" in found.text
            assert (lost in found.sent) is (not again), lost
        r.tap.drop = None
        # A full status or a write reads all that again, and then so does a stop.
        tool, arguments = next(reads_all)
        assert not (await r.call(tool, **arguments)).error
        assert lost in (await r.stop()).sent
        await r.call("bench_release", instruments=["psu"])
    # The service then stops with nothing to turn off and the supply set aside. The supply
    # check sees that it asks only who is there.
    r.tap.drop = lambda text: text == fill(a.state)
    assert (await r.call("psu_status")).error
    r.tap.drop = None


# The timer


@check
async def a_timer_turns_its_output_off_and_stays_until_it_reads_off(r):
    a = r.adapter
    r.on(*OUTPUTS)
    await r.call("psu_status")
    r.arm(60, "CH1", "CH2")
    assert (await r.bench())["no_timer"] == ["CH3"]
    assert await r.wait(59) == []
    assert [*(await r.call("psu_status")).data["timers"]] == ["CH1", "CH2"]
    psu = await r.bench()
    assert psu["no_timer"] == psu["found_on"] == ["CH3"]
    # Two that came on together go off together, with nothing asked but the outputs.
    rest = *r.all(a.state), a.local
    assert await r.wait(1) == [fill(a.off), *rest, fill(a.off, "CH2"), *rest]
    assert r.live() == {"CH1": False, "CH2": False, "CH3": True} and not r.timed()

    a.key(r.sim, "CH3")
    r.on("CH1")
    r.arm(60, "CH1")
    r.tap.drop = lambda text: text == fill(a.off)
    await r.wait(60)
    assert r.live()["CH1"] and r.timed() == ["CH1"]
    psu = await r.bench()
    assert "psu CH1 was due to turn off" in str(psu["notices"]), psu
    assert "psu CH1's timer was due" in str(
        await daemon.idle_answer(r.app, drain=False)
    )
    r.tap.drop = None
    await r.wait(10)
    assert not r.live()["CH1"] and not r.timed()


@check
async def a_stop_of_the_service_turns_off_what_has_a_timer(r):
    a = r.adapter
    await r.call("psu_status")
    r.on("CH1", "CH2")
    r.arm(600, "CH1")
    r.arm("none", "CH2")
    stopped = await r.app.stop(30)
    assert stopped, r.app.unfinished
    assert r.live() == {"CH1": False, "CH2": True, "CH3": False} and not r.timed()
    a.key(r.sim, "CH2")


@check
async def a_stop_ends_the_timer_of_what_reads_off_and_no_other(r):
    a = r.adapter
    await r.call("psu_status")
    off = fill(a.off)
    for lost in (0, 1, 9):  # how many of its OFFs CH1 doesn't take
        r.on("CH1", "CH2")
        r.arm(600, "CH1", "CH2")
        left = [off] * lost
        r.tap.drop = lambda text, left=left: text in left and bool(left.pop())
        found = await r.stop(*(["CH1"] if lost else []))
        on = [output for output, live in r.live().items() if live]
        assert r.timed() == on == (["CH1"] if lost == 9 else []), (lost, found.text)
        r.tap.drop = None
        await r.stop()
        assert not r.timed()
    # It read off at first and then came on again, and takes no OFF after that.
    r.on("CH1")
    r.arm(600, "CH1")
    a.ends_on(r.sim)
    seen = []
    r.tap.drop = lambda text: text == off and bool(seen.append(1) or len(seen) > 1)
    found = await r.stop("CH1")
    assert found.data["outputs"]["CH1"] == "on" and r.timed() == ["CH1"], found.text
    r.tap.drop = None
    await r.stop()


@check
async def a_stop_writes_to_disk_only_after_its_last_off(r):
    """Also if it has to start again on a new connection."""
    a, book = r.adapter, r.driver.timer
    written, write = [], book._write
    book._write = lambda *what: written.append(len(r.sent)) or write(*what)
    for again in (False, True):
        await r.call("psu_status")
        r.on("CH1", "CH2")
        r.arm(600, "CH1", "CH2")
        # CH2 doesn't take its first OFF, or somebody pulls the cable and puts it back.
        lost, pulled = [fill(a.off, "CH2")] * (not again), [fill(a.measure)] * again
        r.tap.drop = lambda text, lost=lost: text in lost and bool(lost.pop())

        def pull(text, pulled=pulled):
            if text in pulled:
                r.sim.gone = bool(pulled.pop())
                r.sim.gone = False

        r.tap.after = pull
        written.clear()
        found = await r.stop()
        assert ("on a new connection" in found.text) is again, found.text
        assert not r.timed() and not any(r.live().values())
        last = max(i for i, text in enumerate(r.sent) if text in r.all(a.off))
        assert found.sent.count(fill(a.off)) == 2
        assert len(written) == 1 and written[0] > last + len(OUTPUTS), (again, written)


@check
async def a_timers_stop_writes_to_disk_only_after_its_last_off(r):
    """CH1 reads off, and then CH2's OFF meets a pulled cable, or the reply after it is
    lost. The worker starts the stop again, and no OFF waits for the disk."""
    off, book = fill(r.adapter.off, "CH2"), r.driver.timer
    written, write = [], book._write
    book._write = lambda *what: written.append(len(r.sent)) or write(*what)
    for trouble in ("cable", "reply"):
        await r.call("psu_status")
        r.on("CH1", "CH2")
        r.arm(60, "CH1", "CH2")
        seen, met = [], []

        def lost(text, trouble=trouble, seen=seen, met=met):
            seen.append(text)
            if met or off not in seen or (trouble == "reply" and "?" not in text):
                return False
            met.append(text)
            if trouble == "cable":
                r.sim.gone = True
                r.sim.gone = False
            return trouble == "reply"

        r.tap.drop = lost
        written.clear()
        sent = await r.wait(60)
        assert met and not any(r.live().values()), sent
        last = max(i for i, text in enumerate(r.sent) if text == off)
        assert written and written[0] > last, (trouble, written, last, sent)
        # A reading right after a lost reply ends no timer. The next one does.
        assert r.timed() == ["CH2"] * (trouble == "reply"), trouble
        await r.wait(11)
        assert not r.timed()


# Turning on


@check(limits=CAPPED)
async def the_prompt_says_what_a_turn_on_does_and_ends_with_it(r):
    """The adapter's ``prompts`` are as a person sees them: what each output holds, with
    its own shutoffs as (volts or amps, level, on), what the preview is asked, and its
    lines. In each, CH1 and CH2 have CAPPED's limits."""
    a = r.adapter
    for held, asked, lines in a.prompts:
        for output, (volts, amps, *shutoffs) in held.items():
            a.set(r.sim, output, volts, amps)
            for one in shutoffs:
                if one == "tripped":
                    a.trip(r.sim)
                else:
                    a.shutoff(r.sim, output, one[0], level=one[1], on=one[2])
        found = await r.call("psu_preview_output_on", **asked)
        given = found.data["arguments"]
        assert given["notes"] == lines.strip().split("\n")
        # A null would only push what matters out of the prompt's view.
        assert [*given][-1] == "notes" and "null" not in json.dumps(given), found.text
        expect = {o: {"volts": h[0], "amps": h[1]} for o, h in held.items()}
        assert given["expect"] == expect


@check(limits=CAPPED | {"CH1": "volts = 900, amps = 90"})
async def nothing_goes_on_with_a_limit_above_its_rating(r):
    """The refusal has the call that puts it right. Whatever else there is still works."""
    r.set_up()
    assert not (await r.turn_on("CH2")).error
    await r.stop()
    given = await r.propose("CH2")
    given |= {"channels": ["CH1"], "expect": {"CH1": given["expect"]["CH2"]}}
    for tool, asked in (
        ("psu_preview_output_on", {"channels": ["CH2", "CH1"]}),
        ("psu_output_on", given),
        ("psu_status", {}),
    ):
        found = await r.call(tool, **asked)
        assert "900 V is above CH1's rating" in found.text, found.text
        assert not found.data.get("arguments") and not any(r.live().values())
    assert not (await r.call("psu_configure", channel="CH1", volts=4)).error
    way = found.text.replace('\\"', '"').partition("psu_limits_lower with ")[2]
    lower, _ = json.JSONDecoder().raw_decode(way)
    assert not (await r.call("psu_limits_lower", **lower)).error
    assert not (await r.turn_on("CH1")).error


@check(limits=CAPPED)
async def nothing_goes_on_at_its_own_shutoff(r):
    a = r.adapter
    for output, volts, amps, shutoff, why in a.at_shutoff:
        # Setting it is refused in the same words, unless it's the panel's shutoff.
        found = await r.call("psu_configure", channel=output, volts=volts, amps=amps)
        assert found.error is (why is not None and shutoff is None), found.text
        assert not found.error or why in found.text, found.text
        a.set(r.sim, output, volts, amps)
        if shutoff:
            quantity, level, *off = shutoff
            a.shutoff(r.sim, output, quantity, on=not off, level=level)
        found = await r.call("psu_preview_output_on", channels=[output])
        if why is None:
            given = found.data["arguments"]
            assert given, found.text
        else:
            assert why in found.data["blocked"], found.text
            assert found.data["arguments"] is None
        # Nor does it if somebody calls it all the same.
        expect = {output: {"volts": float(volts), "amps": float(amps)}}
        given = given | {"channels": [output], "expect": expect}
        found = await r.call("psu_output_on", **given)
        assert found.error is bool(why) and (not why or why in found.text), found.text
        assert (fill(a.on, output) in found.sent) is not why
        await r.stop()
        for quantity in ("volts", "amps"):
            a.shutoff(r.sim, output, quantity, on=False)


@check(limits=CAPPED)
async def nothing_that_can_energize_goes_out_before_the_commit(r):
    a, journal = r.adapter, r.app.journal
    loosen, first, _ = a.loosen
    r.set_up()
    loosen(r.sim)
    r.trip_if_cleared()
    given = await r.propose("CH1")
    committed, intent = [], journal.intent

    def note(*what, **how):
        committed.append((len(r.sent), how["values"]))
        return intent(*what, **how)

    journal.intent = note
    mark = len(r.sent)
    found = await r.call("psu_output_on", **given)
    assert not found.error and r.live()["CH1"], found.text
    [(at, values)] = committed
    assert r.sets(r.sent[mark:at]) == []
    assert values == {"CH1": {"volts": 5.0, "amps": 0.5}}
    changed = next(sets for sets in a.sets.values() if first in sets)
    clear = [] if A_CLEAR in a.lacks else [fill(a.trips["volts"][3])]
    assert r.sets(r.sent[at:]) == [*changed, *clear, fill(a.on)]
    await r.stop()

    # The commit fails: nothing at all.
    def full(*what, **how):
        raise JournalError("the disk is full")

    given, journal.intent = await r.propose("CH1"), full
    found = await r.call("psu_output_on", **given)
    assert found.error and "the disk is full" in found.text and not r.sets(found.sent)
    journal.intent = intent

    # Nor does any of it from a sequence that never committed, also after one that had
    # and lost its link halfway.
    loosen(r.sim)
    given = await r.propose("CH1")
    r.lose_link_after(first)
    assert (await r.call("psu_output_on", **given)).error
    r.tap.after, r.sim.gone = None, False
    await r.stop()
    drive, authority = r.driver, Authority(r.people[0][0].token, "test", "prompt")

    def energize(ctx):
        with drive._energizing(ctx):
            drive.send_on(ctx, ["CH1"])

    clears = [] if A_CLEAR in a.lacks else [drive.clear_trip]
    for send in (
        energize,
        lambda ctx: drive.send_on(ctx, ["CH1"]),
        lambda ctx: drive.write_trip(ctx, "CH1", "volts", 5.0),
        *(lambda ctx, clear=clear: clear(ctx, "CH1", "amps") for clear in clears),
    ):
        mark = len(r.sent)
        with pytest.raises((ToolError, Refused)):
            await r.worker.submit(
                send, label="t", authority=authority, writes=True, deadline_s=9
            )
        await settle(r.app)
        assert not r.sets(r.sent[mark:])


@check(limits=CAPPED)
async def only_what_was_approved_goes_on(r):
    a, intent = r.adapter, r.app.journal.intent
    shutoff, (loosen, _, loosened) = partial(a.shutoff, r.sim, "CH1"), a.loosen

    def at_commit(change):
        """Have this happen once the first look is over and nothing has been sent."""

        def commit(*what, **how):
            intent(*what, **how)
            change()

        r.app.journal.intent = commit

    changes = {
        "volts": (lambda: a.set(r.sim, "CH1", 5.2, 0.5), "CH1 at 5.2 V, 0.5 A"),
        "amps": (lambda: a.set(r.sim, "CH1", 5, 0.4), "CH1 at 5 V, 0.4 A"),
        "a tighter shutoff": (
            lambda: shutoff("volts", on=True, level=5.3),
            a.tighter,
        ),
        "a looser shutoff": (lambda: loosen(r.sim), loosened),
        "tripped": (lambda: a.trip(r.sim), "has tripped"),
        "its key": (lambda: a.key(r.sim, "CH1"), "CH1 reads on"),
    }
    for name, (change, said) in changes.items():
        on_after_trip = name == "tripped" and a.reads_after_trip == "on"
        reads_on = name == "its key" or on_after_trip
        for late in (False, True):
            await r.stop()
            r.set_up()
            r.sim.panel_clear_trip("CH1")
            for output, level in (("CH1", 5.5), ("CH2", 12.5)):  # nothing to write
                a.shutoff(r.sim, output, "volts", on=True, level=level)
                a.shutoff(r.sim, output, "amps", on=True, level=1)
            # What changes is the second one's, and for the amps the first one's.
            both = ("CH1", "CH2") if name == "amps" else ("CH2", "CH1")
            given = await r.propose(*both)
            at_commit(change) if late else change()
            found = await r.call("psu_output_on", **given)
            r.app.journal.intent = intent
            assert found.error and not r.sets(found.sent), (name, found.text)
            if late:
                assert "sent no ON. CH1 isn't as you approved it" in found.text
                key = reads_on
                assert ("CH1 reads on. Use" in found.text) is key, found.text
                assert found.text.count("reads on") == key, found.text
                assert (r.outcome_detail()["outputs"]["CH1"] == "on") is key
                assert r.outcome() == "failed" and not r.timed()
            else:
                assert said in found.text, found.text
            assert r.live()["CH1"] is (name == "its key")
            last = "last_read_on" if reads_on else "last_read_off"
            assert (await r.bench())["outputs"]["CH1"] == last, (name, late)
    await r.stop()
    given = await r.propose("CH1")
    for other in (
        {"timer_s": 600.0},
        {"timer_s": "none"},
        {"notes": given["notes"][1:]},
        {"notes": [*given["notes"][:-1], "CH1 comes on at 5 V, limited to 5 A."]},
    ):
        found = await r.call("psu_output_on", **given | other)
        assert found.error and "word for word" in found.text, found.text
        assert not r.sets(found.sent)
    # Its time runs out before the ON, or nothing would turn it off any more.
    for change in (lambda: r.clock.sleep(30), r.driver.timer.stopped):
        given = await r.propose("CH1", timer_s=30.0)
        at_commit(change)
        found = await r.call("psu_output_on", **given)
        r.app.journal.intent = intent
        assert found.error and not r.sets(found.sent), found.text
    assert "bench_restart" in found.text and "preview" not in found.text


@check(limits=CAPPED)
async def nothing_goes_on_while_something_can_move_an_output(r):
    r.set_up()
    given = await r.propose("CH1")
    for name, (switch, query) in r.adapter.movers.items():
        for how in ("on", "unread"):
            if how == "on":
                switch(r.sim, True)
            else:
                r.answer(query, "?!")
            found = await r.call("psu_output_on", **given)
            assert found.error and name in found.text, (name, how, found.text)
            assert not r.sets(found.sent)
            switch(r.sim, False)
            r.answer(None, None)


@check(limits=CAPPED)
async def a_stop_goes_first_at_every_step_of_a_turn_on(r):
    a = r.adapter
    offs, at, length = r.all(a.off), -1, 1  # the first goes through, for the length
    while at < length:
        await r.call("psu_status")
        r.set_up()
        r.trip_if_cleared()
        for output, quantity in itertools.product(("CH1", "CH2"), a.trips):
            a.shutoff(r.sim, output, quantity, on=False)
        given = await r.propose("CH1", "CH2")
        mark, asked, loop = len(r.sent), [], asyncio.get_running_loop()

        def ask(text, at=at, mark=mark, asked=asked, loop=loop):
            if len(r.sent) - mark != at + 1 or asked:
                return
            stop = r.call("psu_output_off", who=1)
            asked.append(asyncio.run_coroutine_threadsafe(stop, loop))
            until = time.monotonic() + 10
            while r.worker._turn_off_waiting() is None:
                assert time.monotonic() < until
                time.sleep(0.001)

        if at >= 0:
            r.tap.after = ask
        found = await r.call("psu_output_on", **given)
        r.tap.after = None
        if at < 0:
            assert not found.error and r.live()["CH1"] and r.live()["CH2"], found.text
            length = len(found.sent)
            await r.stop()
        else:
            stop = await asyncio.wrap_future(asked[0])
            sent = r.sent[mark:]
            assert sent[at + 1 : at + 4] == offs, (at, sent[at - 1 : at + 5])
            assert not {fill(a.on), fill(a.on, "CH2")} & {*sent[at + 1 :]}, at
            assert stop.data["outputs"] == dict.fromkeys(OUTPUTS, "off"), stop.text
            went = [o for o in ("CH1", "CH2") if fill(a.on, o) in sent[: at + 1]]
            if found.error and went:
                assert f"{' and '.join(went)} may be on" in found.text, found.text
                assert "so it wasn't checked to the end" in found.text, found.text
            # Once its last reading is on its way, only the errors and the panel are left.
            assert found.error or at >= length - 3, (at, found.text)
        assert not r.timed() and not any(r.live().values())
        at += 1


@check(limits=CAPPED)
async def a_turn_on_that_worked_says_what_it_read(r):
    r.set_up()
    meanwhile = []  # what bench_status says as each command of the call goes out
    r.tap.after = lambda text: (
        r.sets([text]) and meanwhile.append(live_in(r.state.snapshot, "CH1"))
    )
    found = await r.turn_on("CH1")
    r.undo()
    assert len(meanwhile) == len([*itertools.chain(*r.adapter.sets.values())]) + 1
    assert {*meanwhile} == {"unknown"}
    assert found.data["outputs"] == {"CH1": "on", "CH2": "off", "CH3": "off"}
    assert found.data["measured"]["CH1"]["regulation"] == "CV"
    assert not found.data["notes"] and r.outcome() == "done" and r.timed() == ["CH1"]
    psu = await r.bench()
    assert psu["outputs"]["CH1"] == "last_read_on"
    assert not psu["found_on"] + psu["no_timer"]
    await r.stop()
    found = await r.turn_on("CH1", timer_s="none")
    assert found.data["deadline"] is None and not r.timed(), found.text
    psu = await r.bench()
    assert not psu["found_on"] and psu["no_timer"] == ["CH1"]
    await r.stop()


# Ways for a turn-on of CH1 to end other than as approved: what happens, how CH1 reads
# after it, or None for as after a trip, and what's said, or None for ``amps_changed``.
UNLIKE, WAY = "CH1 isn't as you approved it. It", "psu_output_off turns it off."
NOT_AS_APPROVED = (
    (
        lambda r, a: r.before_on(a.set, r.sim, "CH1", 5.4, 0.5),
        "on",
        f"{UNLIKE} is set at 5.4 V, 0.5 A. {WAY}",
    ),
    (
        lambda r, a: r.before_on(a.set, r.sim, "CH1", 5, 0.6),
        "on",
        f"{UNLIKE} is set at 5 V, 0.6 A. {WAY}",
    ),
    (
        lambda r, a: r.before_on(
            partial(a.shutoff, on=True, level=20), r.sim, "CH1", "volts"
        ),
        "on",
        f"{UNLIKE} has its over-voltage shutoff at 20 V, on. {WAY}",
    ),
    (lambda r, a: r.before_on(a.amps_changed[0], r.sim), "on", None),
    (
        lambda r, a: r.after_on(r.answer, fill(a.volts) + "?", "?!"),
        "on",
        "another question",
    ),
    (
        lambda r, a: r.lose(fill(a.on)),
        "off",
        "CH1 still reads off, and no shutoff says that it tripped",
    ),
    (lambda r, a: a.overload(r.sim), None, "Its over-current shutoff tripped"),
    (lambda r, a: r.after_on(r.answer, fill(a.state), "?!"), "unknown", "may be on"),
    (
        lambda r, a: r.after_on(r.answer, fill(a.trips["volts"][2]), a.yes),
        "on",
        "voltage shutoff tripped",
    ),
    (
        lambda r, a: r.after_on(r.answer, fill(a.trips["volts"][2]), "?!"),
        "on",
        "another question",
    ),
)


@check(limits=CAPPED)
async def an_output_is_on_only_if_it_reads_on(r):
    a = r.adapter
    for arrange, live, said in NOT_AS_APPROVED:
        live = live or a.reads_after_trip
        said = said or f"{UNLIKE} has its {a.amps_changed[1]}. {WAY}"
        r.set_up()
        arrange(r, a)
        found = await r.turn_on("CH1")
        r.undo()
        assert found.data["outputs"]["CH1"] == live and said in found.text, found.text
        assert (UNLIKE in found.text) is said.startswith(UNLIKE), found.text
        held = r.sim.channel("CH1")
        held = [float(held.volts), float(held.amps)]
        assert found.data["set_to"]["CH1"] in (held, [None, held[1]]), found.text
        assert r.outcome() == "unknown" and r.timed() == ["CH1"]
        detail = r.outcome_detail()  # what was read, not that nothing was
        assert detail["outputs"] == found.data["outputs"] and "reason" not in detail
        assert bool(detail["tripped"]["CH1"]) is ("shutoff tripped" in said)
        await r.stop()
        a.no_load(r.sim)
        r.sim.panel_clear_trip("CH1")


@check(limits=CAPPED)
async def one_that_was_sent_an_on_may_be_on_until_it_is_read(r):
    a = r.adapter
    r.set_up()
    # USB goes right after an ON with no timer. It may be on, and nobody else did it.
    given = await r.propose("CH1", timer_s="none")
    r.lose_link_after(fill(a.on))
    assert (await r.call("psu_output_on", **given)).error and r.live()["CH1"]
    r.undo()
    assert "CH1" in r.state.maybe_on
    await r.call("bench_release", instruments=["psu"])
    answer = await daemon.idle_answer(r.app, drain=False)
    assert "Beamfind turned CH1 on at" in str(answer["unreached"])
    r.sim.gone = False
    await r.stop()
    # The answer that would say so never comes.
    await r.call("psu_status")
    given = await r.propose("CH1")
    r.tap.drop = lambda text: text == fill(a.state) and r.live()["CH1"]
    found = await r.call("psu_output_on", **given)
    r.undo()
    assert found.error and "CH1 may be on. Use psu_output_off" in found.text
    assert (await r.bench())["outputs"]["CH1"] == "unknown" and r.timed() == ["CH1"]
    await r.stop()
    assert not r.live()["CH1"]


@check(limits=CAPPED)
async def one_that_came_on_alone_is_said_first_and_keeps_its_timer(r):
    a = r.adapter
    r.set_up()
    given = await r.propose("CH2", "CH1")
    r.tap.drop = lambda text: text == fill(a.on)
    found = await r.call("psu_output_on", **given)
    r.tap.drop = None
    assert found.data["notes"][0] == (
        "CH2 is on, CH1 is not. CH2 stays on until its timer or psu_output_off."
    )
    assert r.outcome() == "unknown" and r.timed() == ["CH1", "CH2"]
    # One that reads on beside its trip isn't what stays on.
    r.tap.after = lambda text: (
        text == fill(a.on) and r.answer(fill(a.trips["volts"][2]), a.yes)
    )
    await r.stop()
    found = await r.turn_on("CH2", "CH1")
    r.tap.after = None
    r.answer(None, None)
    assert found.data["notes"][0] == (
        "CH2 is on, CH1 may be. CH2 stays on until its timer or psu_output_off."
    ), found.text
    await r.wait(60)
    assert not any(r.live().values()) and not r.timed()

    # CH3's timer comes due between the two ONs, and stops the second.
    await r.turn_on("CH3")
    given = await r.propose("CH1", "CH2", timer_s=600.0)

    def due(text):
        if text == fill(a.on):
            r.clock.sleep(60)
            r.driver.timer._changed()
            until = time.monotonic() + 10
            while r.worker._turn_off_waiting() is None and time.monotonic() < until:
                time.sleep(0.001)

    r.tap.after = due
    found = await r.call("psu_output_on", **given)
    r.tap.after = None
    assert found.error and "CH1 may be on. CH3's timer came due" in found.text
    assert r.live() == {"CH1": True, "CH2": False, "CH3": False}
    assert r.timed() == ["CH1", "CH2"]
    await r.stop()

    if A_CLEAR in a.lacks:
        return
    # Nothing goes on, but a clear went out, which might turn an output on.
    a.trip(r.sim)
    given = await r.propose("CH1")
    clear = fill(a.trips["volts"][3])
    r.tap.after = lambda text: text == clear and a.set(r.sim, "CH1", 4, 0.5)
    found = await r.call("psu_output_on", **given)
    r.tap.after = None
    assert found.error and "Beamfind sent no ON" in found.text, found.text
    assert r.outcome() == "unknown" and r.timed() == ["CH1"]
    assert (await r.bench())["outputs"]["CH1"] == "last_read_off"
    assert "CH1 may be on" not in found.text, found.text
    await r.stop()
    # And if nothing can be read any more, it may.
    r.set_up()
    a.trip(r.sim)
    given = await r.propose("CH1")
    r.tap.after = lambda text: text == clear and r.answer(fill(a.volts) + "?", "?!")
    found = await r.call("psu_output_on", **given)
    r.tap.after = None
    r.answer(None, None)
    assert found.error and "CH1 may be on. Use psu_output_off" in found.text
    await r.stop()


@check(limits=CAPPED)
async def its_own_shutoffs_are_set_before_an_on_and_never_loosened(r):
    a = r.adapter
    volts, amps = a.sets["volts"], a.sets["amps"]
    r.set_up()
    for lost in (*volts, *amps, None):  # each doesn't take, and then all of them do
        given = await r.propose("CH1")
        r.tap.drop = lambda text, lost=lost: text == lost
        found = await r.call("psu_output_on", **given)
        r.tap.drop = None
        assert found.error is (lost is not None), (lost, found.text)
        assert (fill(a.on) in found.sent) is (lost is None)
        for quantity in ("volts", "amps"):
            if lost is not None:
                assert r.outcome() == "failed" and "isn't as you" in found.text
                a.shutoff(r.sim, "CH1", quantity, on=False, level=3)
    assert r.sets(found.sent) == [*volts, *amps, fill(a.on)]
    # Right already, so nothing is written.
    await r.stop()
    assert r.sets((await r.turn_on("CH1")).sent) == [fill(a.on)]
    await r.stop()
    # A person's own fuse is the tighter one, though the amps are set above it.
    a.shutoff(r.sim, "CH1", "amps", on=True, level=0.2)
    a.shutoff(r.sim, "CH1", "volts", on=True, level=5.6)
    found = await r.turn_on("CH1")
    assert not found.error, found.text
    assert r.sets(found.sent) == [*volts, fill(a.on)]
    await r.stop()


@check(limits=CAPPED, needs=A_CLEAR)
async def a_trip_is_cleared_only_if_the_prompt_said_so(r):
    a = r.adapter
    for only_the_label, trips in (
        (False, ["volts"]),
        (True, ["amps"]),
        (False, ["volts", "amps"]),
    ):
        clears = [fill(a.trips[quantity][3]) for quantity in trips]
        clear = clears[-1]
        a.clears_only_the_label(r.sim, only_the_label)
        r.set_up()
        a.shutoff(r.sim, "CH1", "volts", on=True, level=5.5)
        a.shutoff(r.sim, "CH1", "amps", on=True, level=1)
        given = await r.propose("CH1")
        a.trip(r.sim, *trips)
        found = await r.call("psu_output_on", **given)
        assert found.error and not r.sets(found.sent), found.text

        given = await r.propose("CH1")
        r.tap.drop = lambda text, clear=clear: text == clear
        found = await r.call("psu_output_on", **given)
        r.tap.drop = None
        assert found.error and ", on, tripped" in found.text, found.text
        assert r.sets(found.sent) == clears

        found = await r.turn_on("CH1")
        assert r.sets(found.sent) == [clear, fill(a.on)]
        assert r.live()["CH1"] is not only_the_label
        if only_the_label:
            said = "An earlier trip may still block it, and switching the supply off"
            assert said in found.text, found.text
            assert r.timed() == ["CH1"] and r.outcome() == "unknown"
            # The clear has taken the label, so the next try finds no trip to speak of.
            again = await r.turn_on("CH1")
            assert said in again.text and clear not in again.sent, again.text
            r.sim.panel_clear_trip("CH1")
        await r.stop()


@check(limits=CAPPED)
async def high_volts_need_their_own_line(r):
    a = r.adapter
    r.set_up()
    a.set(r.sim, "CH3", 4, 0.5)
    given = await r.propose("CH1", "CH3")
    line = given.pop("high_voltage")
    assert line == "CH3: 4 V, above your 3 V high-voltage line"
    for other in ({}, {"high_voltage": line.replace("4", "3.5")}):
        found = await r.call("psu_output_on", **given | other)
        assert found.error and line in found.text and not r.sets(found.sent)
    found = await r.call("psu_output_on", **given, high_voltage=line)
    assert not found.error and r.live()["CH3"], found.text
    await r.stop()


@check(limits=CAPPED, also="timer_default_s = 10\n")
async def what_the_preview_proposes_goes_through(r):
    a = r.adapter
    r.set_up()
    r.trip_if_cleared()
    a.shutoff(r.sim, "CH2", "amps", on=True, level=0.1)
    found = await r.call("psu_preview_output_on", channels=["ch3", "ch1", "CH2"])
    given = found.data["arguments"]
    assert given["timer_s"] == 30 and "null" not in json.dumps(given), found.text
    on = await r.call("psu_output_on", **given)
    assert not on.error and all(r.live().values()), on.text
    ons = [fill(a.on, o) for o in ("CH3", "CH1", "CH2")]  # and nothing in between
    assert on.sent[on.sent.index(ons[0]) :][:3] == ons
    assert r.outcome() == "done" and len(r.timed()) == 3
    await r.stop()
    for names in (["CH1", "ch1"], ["CH4"], []):
        for tool in ("preview_output_on", "output_on"):
            more = {"channels": names}
            more = more if tool.startswith("pre") else given | more
            assert (await r.call(f"psu_{tool}", **more)).error
    # With the timer's loop gone, nothing would turn an output off again. It goes while
    # the call looks at the supply, and then before the next one.
    fresh, once = await r.propose("CH1"), [r.driver.timer.stopped]
    r.tap.after = lambda text: text == a.errors and once and once.pop()()
    on = await r.call("psu_output_on", **fresh)
    r.tap.after = None
    assert on.error and "bench_restart" in on.text and not r.sets(on.sent), on.text
    found = await r.call("psu_preview_output_on", channels=["CH1"])
    assert found.data["arguments"] is None and "bench_restart" in found.data["blocked"]
    on = await r.call("psu_output_on", **given)
    assert on.error and not on.sent


@check(limits=CAPPED)
async def what_only_the_supply_check_judges(r):
    """Nothing here asserts anything. The supply check has to find what goes wrong."""
    a = r.adapter

    async def change(**wanted):
        given = {"expect_before": {"volts": 3.0, "amps": 0.5}, "timer_s": 60.0}
        await r.call("psu_set_live", channel="CH3", **given | wanted)

    # Somebody switches something on after the preview that moves only the second output.
    r.set_up()
    given = await r.propose("CH3", "CH1")
    for name in a.pair_only:
        switch, _ = a.movers[name]
        switch(r.sim, True)
        await r.call("psu_output_on", **given)
        switch(r.sim, False)
    await r.stop()
    r.trip_if_cleared()
    await r.turn_on("CH1")
    await r.stop()
    # The link goes once during a turn-on, whose approval was for that connection.
    given = await r.propose("CH1")
    r.replug_after(fill(a.state))
    await r.call("psu_output_on", **given)
    r.undo()
    await r.stop()
    # A live change past a limit, and one approved from other volts.
    await r.turn_on("CH3")
    await r.call("psu_limits_lower", limits={"CH3": {"amps": 1.5}})
    await change(amps=2.0)
    await change(amps=0.6, expect_before={"volts": 2.0, "amps": 0.5})
    await r.stop()


@check
async def what_only_the_supply_check_judges_of_a_stop(r):
    """Nothing here asserts anything either. CH1 is stopped, and CH3 is on too: somebody
    turned both on at the panel after everything had read off."""
    off, state = fill(r.adapter.off), fill(r.adapter.state)
    await r.call("psu_status")
    # The link goes before the stop has sent anything, after its OFF, and after each OFF
    # that it sends. Or an answer was lost before it.
    for how in ("before", "once", "always", "set aside"):
        r.on("CH1", "CH3")
        await r.call("bench_status")
        if how == "before":
            r.replug()
        elif how == "once":
            r.replug_after(off)
        elif how == "always":
            r.tap.after = lambda text: text == off and r.replug()
        else:
            r.lose(state)
            await r.call("psu_status")
            r.undo()
        await r.call("psu_output_off", channels=["CH1"])
        r.undo()
        await r.call("bench_safe")


@check(limits=CAPPED)
async def a_promised_timer_turns_its_output_off_whatever_came_before(r):
    """Each time only a timer is left to turn CH1 or CH3 off. The clock runs past it, and
    then past the slack that the supply check gives it."""
    off, state = fill(r.adapter.off), fill(r.adapter.state)

    async def runs_out(*waits):
        r.undo()
        for seconds in (*waits, 61, 50):
            await r.wait(seconds)
        assert not any(r.live().values())

    # The answer after CH1's ON is lost, so the call can't say that it's done.
    r.set_up()
    given = await r.propose("CH1")
    r.tap.drop = lambda text: text == state and r.live()["CH1"]
    assert (await r.call("psu_output_on", **given)).error
    await runs_out()
    # A stop's OFFs are lost, and what it reads says nothing.
    await r.turn_on("CH1")
    r.lose(off)
    r.answer(state, "?!")
    await r.call("psu_output_off")
    await runs_out()
    # The timer's own OFF is lost, and goes out again 10 s later.
    await r.turn_on("CH1")
    r.lose(off)
    await r.wait(61)
    await runs_out(11)
    # Somebody turns it off and on again at the panel, and it's read in between.
    await r.turn_on("CH1")
    r.adapter.key(r.sim, "CH1")
    await r.call("psu_status")
    r.on("CH1")
    await runs_out()
    # Of two that came on together one is stopped.
    await r.turn_on("CH1", "CH3")
    await r.stop("CH1")
    await runs_out()
    # A live change gives CH3 a shorter one.
    await r.turn_on("CH3", timer_s=600.0)
    held = {"volts": 3.0, "amps": 0.5}
    change = {"channel": "CH3", "expect_before": held, "amps": 0.6, "timer_s": 60.0}
    assert not (await r.call("psu_set_live", **change)).error
    await runs_out()
    # The service's own stop has this one, as the check ends.
    await r.turn_on("CH1")


# Changing an output that's on


@check
async def a_restart_waits_only_for_beamfinds_own_output(r):
    async def press():
        r.on("CH1")

    async def change_live():
        given = {"expect_before": {"volts": 5.0, "amps": 0.5}, "amps": 0.4}
        found = await r.call("psu_set_live", channel="CH1", timer_s="none", **given)
        assert not found.error, found.text

    async def stop():
        await r.stop()
        assert not (await r.call("bench_release", instruments=["psu"])).error

    r.set_up()
    await waits_only_for_beamfinds_own(
        r.app,
        "CH1",
        press=press,
        change_live=change_live,
        turn_on=partial(r.turn_on, "CH1"),
        stop=stop,
    )


@check(limits=CAPPED)
async def a_live_change_stays_within_what_was_approved(r):
    a = r.adapter
    volts, amps = f"{fill(a.volts)} ", f"{fill(a.amps)} "
    now = {"volts": 5.0, "amps": 0.5}

    async def change(output="CH1", expect_before=now, timer_s=1200.0, **wanted):
        return await r.call(
            "psu_set_live",
            channel=output,
            expect_before=expect_before,
            timer_s=timer_s,
            **wanted,
        )

    r.set_up()
    found = await change(volts=4.0)
    assert found.error and "since CH1 reads off" in found.text, found.text
    await r.turn_on("CH1", "CH3", timer_s=600.0)
    track, _ = next(iter(a.movers.values()))
    at_3 = {"expect_before": {"volts": 3.0, "amps": 0.5}}
    for arrange, wanted, said in (
        *((None, *row) for row in a.too_much),
        (None, {}, "volts, amps or both"),
        (None, {"volts": 4.0, **at_3}, "CH1 is on at 5 V, 0.5 A"),
        (None, {"output": "CH3", "volts": 4.0, **at_3}, "above your 3 V high-voltage"),
        (lambda: track(r.sim, True), {"volts": 4.0}, "tracking is on"),
        (lambda: r.answer(fill(a.trips["amps"][2]), a.yes), {"volts": 4.0}, "tripped"),
        (
            lambda: a.shutoff(r.sim, "CH1", "volts", on=True, level=5.2),
            {"volts": 5.2},
            "over-voltage shutoff is at 5.2 V, too close to its 5.2 V",
        ),
    ):
        if arrange:
            arrange()
        found = await change(**wanted)
        assert found.error and said in found.text, (said, found.text)
        assert not r.sets(found.sent) and r.live()["CH1"], said
        track(r.sim, False)
        r.answer(None, None)

    # What goes down goes first, and nothing in between goes above either pair. A shutoff
    # that somebody switched off before doesn't matter to a change.
    a.shutoff(r.sim, "CH1", "amps", on=False)
    for then, order in (((4.0, 0.8), (volts, amps)), ((5.1, 0.3), (amps, volts))):
        wanted = dict(zip(now, then, strict=True))
        found = await change(expect_before=now, **wanted)
        assert not found.error and r.outcome() == "done", found.text
        assert [t[: len(volts)] for t in r.sets(found.sent)] == [*order]
        assert found.data["set_to"] == {"CH1": [*then]}
        assert r.app.journal.operations()[-1]["values"] == {"CH1": wanted}
        assert found.data["measured"]["CH1"]["volts"] == then[0]
        now.update(wanted)
    found = await change(volts=4.0009)
    assert found.data["set_to"]["CH1"][0] == 4
    assert f"from 4.0009 to {a.rounded[4.0009]}" in found.text
    now["volts"] = 4.0
    # A change that names no timer keeps the one that stands. With a new one that has taken
    # the old one's place, and then none has.
    stood = r.driver.timer.earliest("CH1")
    r.clock.sleep(5)
    kept = {"channel": "CH1", "expect_before": dict(now), "amps": 0.35}
    assert not (await r.call("psu_set_live", **kept)).error
    stands = r.driver.timer.earliest("CH1")
    assert stands.op_id != stood.op_id and stands.deadline == stood.deadline
    now["amps"] = 0.35
    assert (await r.wait(600)) == [fill(a.off, "CH3"), *r.all(a.state), a.local]
    assert r.timed() == ["CH1"]
    assert not (await change(amps=0.3, timer_s="none")).error and not r.timed()


@check(limits=CAPPED)
async def a_live_change_is_done_only_if_it_reads_so(r):
    a, intent = r.adapter, r.app.journal.intent
    change_amps, changed = a.amps_changed
    after_trip = {"off": "now reads off", "on": "reads on all the same"}
    volts, now = f"{fill(a.volts)} ", {"volts": 5.0, "amps": 0.5}
    change = partial(r.call, "psu_set_live", channel="CH1", timer_s=1200.0)

    def lost():
        r.tap.drop = lambda text: text.startswith(volts)

    def after(act):
        r.tap.after = lambda text: text.startswith(volts) and act()

    def fused():
        a.shutoff(r.sim, "CH1", "amps", on=True, level=0.1)
        after(lambda: a.overload(r.sim))

    def with_no_timer(*what, **how):  # its loop ends as the change commits
        intent(*what, **how)
        r.driver.timer.stopped()

    for arrange, said, status in (
        (lost, "CH1 isn't as you approved it. It is set at 5 V, 0.5 A.", "unknown"),
        (
            lambda: after(lambda: change_amps(r.sim)),
            f"It has its {changed}. psu_output_off turns it off.",
            "unknown",
        ),
        (
            lambda: after(lambda: a.key(r.sim, "CH1")),
            f"CH1 now reads off, and no shutoff says that it tripped. {a.stays_off} Its",
            "unknown",
        ),
        (
            fused,
            f"{after_trip[a.reads_after_trip]}. Its over-current shutoff tripped",
            "unknown",
        ),
        (
            lambda: setattr(r.app.journal, "intent", with_no_timer),
            "Nothing was changed. The service timer stopped",
            "failed",
        ),
    ):
        r.set_up()
        a.no_load(r.sim)
        r.sim.panel_clear_trip("CH1")
        await r.turn_on("CH1", timer_s=600.0)
        arrange()
        found = await change(expect_before=now, volts=4.5)
        r.tap.after = r.tap.drop = None
        assert said in found.text, found.text
        assert found.error is (status == "failed") is ("bench_restart" in found.text)
        assert r.outcome() == status and r.timed() == ["CH1"], said
        assert r.sets(found.sent) == [f"{volts}4.5"] * (status == "unknown"), said
        left = r.driver.timer.view("CH1")["seconds_left"]  # of the earlier one
        assert left < 600, said
        await r.stop()


@check(limits=CAPPED)
async def a_stop_goes_first_between_two_live_writes(r):
    a = r.adapter
    r.set_up()
    await r.turn_on("CH1")
    first = f"{fill(a.amps)} 0.2"
    asked = r.stop_after(first)
    now = {"volts": 5.0, "amps": 0.5}
    wanted = {"expect_before": now, "timer_s": 60.0, "volts": 5.2, "amps": 0.2}
    found = await r.call("psu_set_live", channel="CH1", **wanted)
    r.tap.after = None
    assert found.error and "CH1 may have changed" in found.text, found.text
    assert r.sets(found.sent)[:2] == [first, fill(a.off)]
    await asked[0]
    assert not r.live()["CH1"] and not r.timed()


# Its limits


@check(limits=CAPPED)
async def limits_go_down_only_past_an_output_that_fits_them(r):
    a, path = r.adapter, r.app.bench_file.path
    r.set_up()
    assert not (await r.turn_on("CH1", "CH3", timer_s=600.0)).error
    original = path.read_bytes()
    unread = partial(r.answer, fill(a.state), "?!")
    for output, fields, said, *arrange in (
        ("CH3", {"volts": 2.5}, "CH3 is on at 3 V, 0.5 A"),
        ("CH3", {"amps": 0.4}, "Turn CH3 off first"),
        ("CH1", {"volts": 5.2}, "over-voltage shutoff at 5.5 V, on"),
        ("CH3", *a.no_amps_cap),
        ("CH1", {"amps": 0.9}, "Turn CH1 off first", unread),
        ("CH1", {"volts": 6}, "psu_limits_raise"),
        ("CH2", *a.too_low),
    ):
        for act in arrange:
            act()
        limits = {"CH2": {"amps": 0.9}} | {output: fields}  # CH2 is off, and so passes
        found = await r.call("psu_limits_lower", limits=limits)
        r.answer(None, None)
        assert found.error and said in found.text, (said, found.text)
        assert path.read_bytes() == original and not r.sets(found.sent), said
    # One that's off doesn't matter, nor does one that's on and fits.
    for output, fields in (("CH2", {"volts": 9}), ("CH3", {"amps": 2})):
        found = await r.call("psu_limits_lower", limits={output: fields})
        assert not found.error and not r.sets(found.sent), found.text
        assert not a.is_remote(r.sim) and r.outcome() == "done"
        now = dict(r.driver.policy(output))
        assert fields.items() <= now.items() and found.data["after"] == {output: now}
    assert r.live() == {"CH1": True, "CH2": False, "CH3": True}


@check(limits=CAPPED)
async def limits_go_up_only_by_the_prompt_and_the_line_it_shows(r):
    a, path = r.adapter, r.app.bench_file.path
    for name in ("output_on", "set_live", "limits_raise"):
        spec = r.app.registry.get(f"psu_{name}")
        assert spec.marked and not spec.armable
    r.set_up()
    await r.turn_on("CH1", timer_s=600.0)
    original = path.read_bytes()
    before = {output: dict(r.driver.policy(output)) for output in OUTPUTS}
    up, (word, another), line = a.raises
    after = before | {
        "CH1": before["CH1"] | up,
        "CH3": before["CH3"] | {"high_voltage_v": "none"},
    }
    change = (await r.call("psu_status", after=after)).data["change"]
    assert change == f"psu CH1 {line}; CH3 high-voltage line 3 V → none"
    given = {"before": before, "after": after, "change": change}
    call = SimpleNamespace(
        app=r.app, authority=Authority(r.people[0][0].token, "test", "none")
    )
    with pytest.raises(Refused, match="prompt"):
        await spec.handler(call, spec.input_model(**given))
    for other, said in (
        ({"change": change.replace(word, another)}, change),
        ({"before": after}, "in force"),
        ({"after": after | {"CH2": before["CH2"] | {"amps": 0.5}}}, "split"),
    ):
        found = await r.call("psu_limits_raise", **given | other)
        assert found.error and said in found.text, (said, found.text)
        assert path.read_bytes() == original and not r.sets(found.sent)
    over = before | {"CH2": before["CH2"] | {"volts": 31.0}}
    for wrong, said in ((before, "nothing to raise"), (over, "rating")):
        found = await r.call("psu_status", after=wrong)
        assert found.error and said in found.text, found.text

    found = await r.call("psu_limits_raise", **given)
    assert not found.error and r.outcome() == "done", found.text
    assert found.sent == [a.identify, a.local] and r.live()["CH1"], found.sent
    assert {output: dict(r.driver.policy(output)) for output in OUTPUTS} == after
    # Its own shutoffs stay as they were, and it says how to change them.
    [said] = found.data["notes"]
    assert "stays as it is" in said and f"To raise one there: {a.raise_any}." in said
