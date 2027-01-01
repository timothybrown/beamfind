"""The load's service timer, and what a clean stop of the service does to its input."""

import asyncio
import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

from beamfind.app import CLEAN_STOP_LABEL, App
from beamfind.config import BenchConfig, ChannelLimit, load_bench
from beamfind.effects import Effect
from beamfind.generator import live as generator_timer
from beamfind.instruments.base import ToolError
from beamfind.service_timer import TIMER_LABEL, TimerBook
from beamfind.sim.keithley2230 import Sim2230
from beamfind.workers import Authority, Health
from tests.generator.test_timer import turn_on as start_timer
from tests.instruments.test_owon_oel import ADAPTER
from tests.load.conformance import Rig, Tap
from tests.test_benchfile import write_bench
from tests.test_generator_grants import SleepingClock
from tests.test_server import (
    FIXTURE,
    connected,
    new_session,
    open_connection,
    settle,
    text,
    wait_for,
)

pytestmark = pytest.mark.anyio

DRAIN_S = 20
IDENTIFY, REMOTE, LOCAL = ADAPTER.identify, ADAPTER.remote, ADAPTER.local
ASK, OFF, MEASURE = ADAPTER.input, ADAPTER.off, ADAPTER.measure
ON = "INP 1"


class Bench(Rig):
    """One run of the service, on a simulated load that outlasts it."""

    def __init__(self, units, state_dir, clock, sim, sims, sessions):
        self.adapter = ADAPTER
        self.clock = clock
        self.sim = sim or ADAPTER.make_sim(clock=clock.monotonic, serial="1234567")
        self.tap = Tap(self.sim)
        self.app = App(
            BenchConfig(units=units, state_dir=state_dir),
            simulate=True,
            sims={"load": self.tap, **sims},
            monotonic=clock.monotonic,
            boot=clock.boot,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )
        self.session, self.other = sessions
        self.observe()

    @property
    def book(self):
        return self.driver.timer

    @property
    def pending(self):
        return self.book.pending_op("INPUT")

    @property
    def ended(self):
        """The operations whose timers a verified turn-off ended, as saved."""
        if not self.book.path.exists():
            return []
        return [e["op_id"] for e in json.loads(self.book.path.read_text())["ended"]]

    async def input_on(self, timer_s=600):
        op_id = (await super().input_on(timer_s=timer_s))["op_id"]
        assert self.state.remote == "held"
        return op_id

    async def input_on_in_flight(self, once_sent, timer_s=600):
        """A turn-on that waits in ``once_sent`` after its INP 1 went out."""
        driver, book = self.driver, self.book

        def sequence(ctx):
            op_id, status = None, "unknown"
            try:
                with driver.write_sequence(ctx):
                    plan = book.plan(["INPUT"], timer_s)
                    op_id = ctx.commit(
                        Effect.ENERGIZE,
                        {"timer_s": timer_s, **plan.detail()},
                        {"INPUT": ChannelLimit(volts=5, amps=0.5)},
                        timer_s=timer_s,
                    )
                    book.begin(op_id, plan)
                    # The family lets this out only for the class's own turn-on.
                    with patch.object(driver, "check_wire", lambda form, args: None):
                        ctx.send("input", {"state": 1})
                    once_sent()
                    live, _ = driver._ask(ctx)
                    status = "done" if live == "on" else "unknown"
                    ctx.set_outcome(status, {"outputs": {"INPUT": live}})
                return op_id
            finally:
                if op_id is not None:
                    book.settle(op_id, status)

        op_id = await self.worker.submit(
            sequence,
            label="load_input_on",
            authority=Authority(self.session.token, self.session.label, "prompt"),
            writes=True,
            deadline_s=30,
        )
        await settle(self.app)
        assert self.sim.input_on and self.state.remote == "held"
        return op_id

    def journal_input_on(self, op_id, timer_s, **more):
        """The journal's record of an input-on by a run that then crashed: this
        run's own timer doesn't know of it, so its stop leaves the input alone."""
        plan = self.book.plan(["INPUT"], timer_s)
        self.app.journal.intent(
            op_id,
            session=None,
            label="load_input_on",
            unit="load",
            generation=1,
            effect=Effect.ENERGIZE,
            route="prompt",
            grant_id=None,
            channels=["INPUT"],
            values={},
            detail=plan.detail() | more,
        )
        self.app.journal.outcome(op_id, "done", {})

    def last_unasked(self):
        """The newest change to a circuit that no session asked for."""
        running, sent = self.app.stimulus_snapshot("observer", "scope", 0)
        assert running == []
        return (sent[0][0], sent[0][2]) if sent else None

    def panel_way(self):
        """Whether a notice says how to turn the input off at the panel."""
        return any(ADAPTER.panel_stop in notice for notice in self.state.notices)

    def found_on(self):
        """Whether people are told that Beamfind didn't turn the input on."""
        return any(
            "INPUT is on, and Beamfind didn't" in notice
            for notice in self.state.notices
        )

    async def ends(self):
        await wait_for(lambda: self.pending is None)
        await settle(self.app)

    def show_the_timer(self):
        """List the timer's own steps among the commands."""
        sent = self.sent

        def shown(step, method):
            def call(*args):
                sent.append(step)
                return method(*args)

            return call

        steps = {"before_off": "mark", "verified_off": "end", "_write": "save"}
        for name, step in steps.items():
            setattr(self.book, name, shown(step, getattr(self.book, name)))


@pytest.fixture
def clock():
    return SleepingClock()


@pytest.fixture
def bench(tmp_path, clock):
    load = load_bench(write_bench(tmp_path, ADAPTER.bench)).units["load"]
    sessions = new_session(), new_session("session B")  # they outlast it too

    def make(sim=None, *, units=None, sims=None):
        units = {"load": load, **(units or {})}
        return Bench(units, tmp_path, clock, sim, sims or {}, sessions)

    return make


@asynccontextmanager
async def serving(r):
    """Run the service. A test that hasn't stopped it gets a clean stop."""
    await r.app.start()
    try:
        for info in (r.session, r.other):
            await open_connection(r.app, info)
        await settle(r.app)
        yield r
        await settle(r.app)
    finally:
        for worker in r.app.workers.values():
            drain_in_real_time(worker, r.clock)
        stopped_before = r.app.draining
        stopped = await r.app.stop(DRAIN_S)
    assert stopped or stopped_before, r.app.unfinished
    r.judge()


def drain_in_real_time(worker, clock, first=lambda: None):
    """Let ``worker`` exit between the polls of a stop, which count fake time."""

    def poll(seconds):
        first()
        if not worker._exited.wait(seconds):
            clock.sleep(seconds)

    worker._sleep = poll


async def stop(r):
    drain_in_real_time(r.worker, r.clock)
    return await r.app.stop(DRAIN_S)


def until(condition):
    """``wait_for`` for a thread of its own. Returns whether it held in time."""
    end = time.monotonic() + 3
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.002)
    return True


@asynccontextmanager
async def busy(r, name, meanwhile):
    """Keep one instrument busy through a whole stop. ``meanwhile`` runs as its drain
    begins."""
    worker, held, resume = r.app.workers[name], threading.Event(), threading.Event()
    first = [meanwhile]

    def hold(ctx):
        held.set()
        assert resume.wait(10)

    def poll(seconds):
        if first:
            first.pop()()
        r.clock.sleep(seconds)

    reading = asyncio.create_task(
        worker.submit(
            hold,
            label="reading",
            authority=Authority(r.session.token, r.session.label, "none"),
            writes=False,
            deadline_s=1000,
        )
    )
    await wait_for(held.is_set)
    worker._sleep = poll
    try:
        yield
    finally:
        resume.set()
    await reading


def afg_unit(unit_config):
    return unit_config(
        name="afg",
        driver="tek_afg",
        limits={"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}},
        wiring={"CH1": "scope CH1", "TRIGGER_OUT": "scope CH3"},
    )


async def test_a_load_gets_a_timer_book_and_a_generator_keeps_its_own(
    bench, unit_config
):
    async with serving(bench(units={"afg": afg_unit(unit_config)})) as r:
        book, afg = r.book, r.app.drivers["afg"].timer
        assert r.app._timer_books == {"load": book, "afg": afg}
        assert type(book) is TimerBook
        assert type(afg) is generator_timer.TimerBook
        assert (book.unit, book.serial) == ("load", "1234567")
        assert (book.instrument, book.off_tool) == ("load", "load_input_off")
        assert (afg.instrument, afg.off_tool) == ("generator", "afg_output_off")
        assert book.clock == r.app.boot and book.connections == r.state.generation
        assert r.driver.service_timer().clean_stop is not None
        assert r.app.drivers["afg"].service_timer().clean_stop is None

        # What people are shown follows the timer.
        shown = r.state.snapshot["channels"]["INPUT"]
        assert shown == {"live": "off", "timer_on": False}
        op_id = await r.input_on(60)
        shown = r.state.snapshot["channels"]["INPUT"]
        assert shown == {"live": "on", "timer_on": True}
        assert r.state.turned_on_by == {"INPUT": op_id}
        [timer] = r.driver.busy_reasons(r.state)
        assert r.state.own_on.keys() == {"INPUT"}
        assert "timer is pending until" in timer and "load_input_off" in timer
        assert afg.pending_op("CH1") is None and not afg.busy_reasons()

        assert not (await r.tool("load_input_off")).is_error
        shown = r.state.snapshot["channels"]["INPUT"]
        assert shown == {"live": "off", "timer_on": False}
        assert r.driver.busy_reasons(r.state) == [] and r.ended == [op_id]


SHUTOFFS = ("VOLT:PROT", "CURR:PROT", "POW:PROT")


def shutoffs(sim):
    return [sim.settings[name] for name in SHUTOFFS]


@pytest.mark.parametrize(
    "by", ["load_input_off", "bench_safe", "timer", "crash", "older", "another load"]
)
async def test_a_loads_own_shutoffs_go_back_with_no_further_call(bench, clock, by):
    """To what they were, or the bench limit if that's lower: here 30 V and 2 A. An older
    version's turn-on doesn't say what they were, so it's the limit or the rating."""
    run = {"volts": 5.5, "amps": 0.11, "watts": 0.605}
    async with serving(bench()) as r:
        r.sim.set_source(5, 0.2)
        assert shutoffs(r.sim) == [155, 22, 320]
        if by in ("older", "another load"):
            serial = "1234567" if by == "older" else "7654321"
            r.journal_input_on("op-1", "none", serial=serial, levels=run)
            r.journal_input_on("op-2", "none", serial=serial, levels=run | {"volts": 9})
            r.sim.settings |= dict(zip(SHUTOFFS, run.values(), strict=True))
            r.log.note("older", levels=run)
        else:
            await r.input_on(60)
            if by == "timer":
                clock.sleep(60)
                await r.ends()
            elif by == "crash":
                r.driver.changes_due = lambda state: False
            else:
                await r.tool(by)
                assert shutoffs(r.sim) == [30, 2, 320]
    if by in ("crash", "older", "another load"):
        assert shutoffs(r.sim) == [*run.values()]
        async with serving(bench(r.sim)):
            pass
    back = {"older": [30, 2, 300], "another load": [*run.values()]}
    assert shutoffs(r.sim) == back.get(by, [30, 2, 320])
    # It's done. What somebody sets from here on is theirs, whatever it is, after a restart too.
    r.sim.settings |= dict(zip(SHUTOFFS, run.values(), strict=True))
    async with serving(bench(r.sim)):
        pass
    assert shutoffs(r.sim) == [*run.values()]


async def test_a_due_timer_turns_off_a_leased_quarantined_load(bench, clock):
    async with serving(bench()) as r:
        op_id = await r.input_on(60)
        await r.quarantine()
        assert r.sim.input_on and r.pending == op_id
        r.mark()
        r.show_the_timer()
        clock.sleep(60)
        await r.ends()
        # The emergency route: identity comes before any write.
        off = ["mark", OFF, ASK, MEASURE]
        assert r.sent == [IDENTIFY, ASK, *off, LOCAL, "end", "save"]
        assert not r.sim.input_on and r.state.health is Health.OK
        assert r.app.leases.holds_lease("load", r.session.token)
        assert r.ended == [op_id] and not r.book.notices()
        assert r.driver.busy_reasons(r.state) == []
        assert r.last_unasked() == ("load", TIMER_LABEL)

        # While the computer slept, someone took the panel back. The timer asks first,
        # and reports that only once the input has been turned off and read.
        op_id = await r.input_on(60)
        ADAPTER.take_panel(r.sim)
        saved = []
        take_back = r.app.leases.take_back

        def slow_save(*args):
            saved.append((list(r.sent), r.sim.input_on))
            return take_back(*args)

        r.mark()
        with patch.object(r.app.leases, "take_back", slow_save):
            clock.suspend(60)
            await r.ends()
        taken = [ASK, REMOTE, *off, LOCAL, "end", "save"]
        assert r.sent == taken and saved == [(taken, False)]
        assert r.worker.takeovers() == 1 and not ADAPTER.is_remote(r.sim)
        assert not r.app.leases.holds_lease("load", r.session.token)
        assert r.ended == [op_id]


async def test_an_overdue_timer_fires_at_the_first_connection_after_a_restart(
    bench, clock
):
    first = bench()
    async with serving(first):
        first.turn_on()
        first.journal_input_on("start", 60)
    sim = first.sim
    assert sim.input_on
    clock.sleep(61)

    # The load can't be reached yet. The timer tried, stays, and says so.
    sim.gone = True
    async with serving(bench(sim)) as r:
        await wait_for(lambda: r.book.next_wake() == clock.boot() + 10)
        assert r.pending == "start" and r.live == "unknown"
        [notice] = [n for n in r.state.notices if "was due to turn off" in n]
        assert "load_input_off" in notice and "tries again" in notice
        assert any("was due at" in line for line in r.driver.busy_reasons(r.state))
        sim.gone = False
        before = clock.boot()
        await r.read()
        await r.ends()
        assert clock.boot() - before < 10 and not sim.input_on
        assert r.sent[0] == IDENTIFY and r.sent.count(IDENTIFY) == 1
        assert r.sent.count(OFF) == 1 and r.ended == ["start"]
        assert not any("was due" in n for n in r.state.notices)

    # A timer that has ended never stops an input turned on at the panel.
    ADAPTER.on_off(sim)
    async with serving(bench(sim)) as again:
        assert again.pending is None and again.found_on()
    assert sim.input_on


async def test_a_pending_timer_carries_on_after_a_restart_without_its_cover(
    bench, clock
):
    first = bench()
    async with serving(first):
        first.turn_on()
        first.journal_input_on("start", 120)
        deadline = clock.boot() + 120
    clock.sleep(10)
    async with serving(bench(first.sim)) as r:
        assert r.book.clock == clock.boot and r.sim.input_on
        assert r.state.snapshot["channels"]["INPUT"] == {"live": "on", "timer_on": True}
        assert r.state.turned_on_by == {"INPUT": "start"} and not r.found_on()
        assert 0 < r.book.view("INPUT")["seconds_left"] < 110
        # Nothing may change the load under the approval the last run had.
        with pytest.raises(ToolError, match="INPUT is on"):
            await r.write()

        # An off that Beamfind only read never ends the timer, nor does a new cable.
        ADAPTER.on_off(r.sim)
        assert await r.read() == [] and r.state.turned_on_by == {}
        assert r.pending == "start"
        [reason] = r.driver.busy_reasons(r.state)
        assert "timer is pending" in reason and "load_input_off" in reason
        await r.unplug()
        ADAPTER.on_off(r.sim)
        # While the timer is pending, an input that reads on is still Beamfind's.
        assert await r.read() == ["INPUT reads on"] and not r.found_on()
        assert r.state.turned_on_by == {"INPUT": "start"}
        clock.sleep(deadline - clock.boot())
        await r.read()
        await r.ends()
        assert not r.sim.input_on and r.ended == ["start"]
        assert r.book.connections == r.state.generation > 1
        assert r.driver.busy_reasons(r.state) == []


@pytest.mark.parametrize("why", ["alone", "beside a busy one", "unplugged at first"])
async def test_a_clean_stop_turns_off_a_timed_load_whose_deadline_is_still_ahead(
    bench, clock, caplog, why
):
    caplog.set_level(logging.INFO, "beamfind.app")
    supply = load_bench(FIXTURE).units["supply"]
    sim = Sim2230(clock=clock.monotonic)
    r = bench(units={"supply": supply}, sims={"supply": sim})
    async with serving(r):
        op_id = await r.input_on(60)
        r.sim.gone = away = why == "unplugged at first"
        r.mark()
        r.show_the_timer()
        off_in_time = []

        def idle():
            return r.state.busy is None and not r.state.queued

        def meanwhile():
            # The other instrument is still busy, and uses up the whole drain.
            if away and until(idle):  # the stop's own try failed
                r.sim.gone = False
                clock.sleep(60)  # now its timer comes due
            off_in_time.append(until(lambda: r.pending is None and idle()))

        if why == "alone":
            assert await stop(r) is True, r.app.unfinished
        else:
            commands = len(sim.received)
            async with busy(r, "supply", meanwhile):
                assert await r.app.stop(100) is True, r.app.unfinished
            assert off_in_time == [True]
            # The other gets nothing but its own call's last steps.
            assert set(sim.received[commands:]) <= {"SYSTEM:ERROR?", "SYSTEM:LOCAL"}
        await wait_for(r.worker._exited.is_set)
        # The load was held in remote, so it is asked first. It gets its panel back at
        # once on a new connection, and otherwise as its worker ends. Its own shutoffs go
        # back in between, but not on a connection that only the stop has used.
        off = [ASK, "mark", OFF, ASK, MEASURE]
        levels = [*ADAPTER.levels.values()]
        back = ["POW:PROT 320", "CURR:PROT 2", "VOLT:PROT 30"]
        back = [ASK, MEASURE, *levels, *back, *levels]
        if away:
            assert r.sent == [IDENTIFY, *off, LOCAL, "end", "save"]
        else:
            assert r.sent == [*off, "end", "save", *back, ASK, LOCAL]
        assert not r.sim.input_on and not ADAPTER.is_remote(r.sim)
        assert r.pending is None and r.ended == [op_id]
        assert ("while its timer was still running" in caplog.text) != away
        assert r.last_unasked() == ("load", TIMER_LABEL if away else CLEAN_STOP_LABEL)
    async with serving(bench(r.sim)) as again:
        assert again.pending is None and again.live == "off"


async def test_a_clean_stop_catches_an_input_on_that_was_in_flight(bench):
    async with serving(bench()) as r:
        committed, resume = threading.Event(), threading.Event()

        def pause():
            committed.set()
            assert resume.wait(10)

        call = asyncio.create_task(r.input_on_in_flight(pause))
        await wait_for(committed.is_set)
        r.mark()
        stopping = asyncio.create_task(stop(r))
        try:
            # The stop waits behind the input-on, which hasn't read its input yet.
            await wait_for(lambda: r.worker.state.queued == 1)
            assert r.pending is not None and r.sent == []
        finally:
            resume.set()
        assert await stopping is True, r.app.unfinished
        with pytest.raises(AssertionError):  # by now the input is off again
            await call
        assert r.sent == [ASK, ASK, OFF, ASK, MEASURE, ASK, LOCAL]
        assert not r.sim.input_on and r.pending is None and len(r.ended) == 1


@pytest.mark.parametrize("why", ["set aside", "plugged in again"])
async def test_a_clean_stop_turns_off_a_set_aside_load(bench, why):
    async with serving(bench()) as r:
        op_id = await r.input_on(600)
        if why == "set aside":
            await r.quarantine()
        else:
            await r.unplug()
        assert r.sim.input_on and r.pending == op_id
        r.mark()
        assert await stop(r) is True, r.app.unfinished
        # Identity comes before any write, and the panel has control in the end.
        assert r.sent == [IDENTIFY, ASK, OFF, ASK, MEASURE, LOCAL]
        assert not r.sim.input_on and not ADAPTER.is_remote(r.sim)
        assert r.ended == [op_id]


LEFT_ALONE = [
    "a none timer",
    "a doubtful status",
    "a panel turn-on",
    "an unplugged load",
]
UNCONFIRMED = [
    "a lost turn-off",
    "a doubtful reply",
    "no load",
    "no load and no timer",
    "another load",
    "no time",
]


@pytest.mark.parametrize("meets", LEFT_ALONE)
async def test_a_clean_stop_turns_off_what_a_turn_on_left_on_and_no_panel_turn_on(
    bench, caplog, meets
):
    caplog.set_level(logging.INFO, "beamfind.app")
    async with serving(bench()) as r:
        if meets == "a panel turn-on":
            r.turn_on()
        elif meets in LEFT_ALONE[:2]:
            await r.input_on("none")
            if meets == "a doubtful status":
                r.tap.answers[ASK] = [ADAPTER.off_reply + ADAPTER.on_reply]
                await r.tool("load_status")
                r.tap.answers.clear()
        else:
            await r.unplug()
            r.sim.gone = True
        r.mark()
        assert await stop(r) is True, r.app.unfinished
        ours = meets in LEFT_ALONE[:2]
        assert (OFF in r.sent) is ours and (ours or r.sent == [])
        assert r.sim.input_on == (meets == "a panel turn-on")
        assert (r.last_unasked() is None) is not ours
        assert "still pending" not in caplog.text
        assert ("had no timer pending" in caplog.text) == r.sim.gone


@pytest.mark.parametrize("meets", UNCONFIRMED)
async def test_a_clean_stop_names_what_it_could_not_confirm(bench, meets):
    r = bench()
    async with serving(r):
        op_id = await r.input_on("none" if "no timer" in meets else 600)
        op_id = None if "no timer" in meets else op_id
        if meets == "a lost turn-off":
            r.tap.answers[OFF] = [b""]
        elif meets == "a doubtful reply":
            r.tap.answers[ASK] = [ADAPTER.not_off[0]]
        elif "load" in meets:
            await r.unplug()
            r.sim.gone = meets != "another load"
            r.sim.serial = "7654321"
        r.mark()
        if meets == "no time":
            async with busy(r, "load", lambda: None):
                stopped = await r.app.stop(0.1)
        else:
            stopped = await stop(r)

        assert not stopped
        [(name, why)] = r.app.unfinished.items()
        assert name == "load" and "INPUT" in why and "may still be on" in why
        assert ADAPTER.panel_stop in why and "bench_safe" in why
        if meets == "another load":
            assert set(r.sent) == {IDENTIFY}
        if meets == "no time":  # it still goes out if the worker lives to send it
            await wait_for(r.worker._exited.is_set)
            assert not r.sim.input_on and r.ended == [op_id]
            return
        assert r.pending == op_id and r.ended == []
    r.sim.gone = False
    r.sim.serial = "1234567"
    async with serving(bench(r.sim)) as again:
        assert again.pending == op_id


async def test_a_generator_is_still_left_on_at_a_clean_stop(bench, unit_config):
    async with serving(bench(units={"afg": afg_unit(unit_config)})) as r:
        afg, sim = r.app.workers["afg"], r.app.sims["afg"]
        sim.panel_channel_on_off()
        book = r.app.drivers["afg"].timer
        start_timer(book, "start", 600)
        await r.input_on(600)
        drain_in_real_time(afg, r.clock)
        assert await stop(r) is True, r.app.unfinished
        assert sim.output_on and book.pending_op("CH1") == "start"
        assert not r.sim.input_on and r.pending is None


@pytest.mark.parametrize("label", [TIMER_LABEL, "bench_safe", "load_input_off"])
async def test_a_turn_off_queued_just_before_the_drain_still_runs(bench, clock, label):
    async with serving(bench()) as r, connected(r.app, "legacy", r.session) as client:
        if label == TIMER_LABEL:
            await r.input_on(60)
        else:
            r.turn_on()  # no timer, so only the queued turn-off can turn it off
        taken, resume = threading.Event(), threading.Event()
        run = r.worker._run_item

        def before_run(item, *, queued=False):
            # The worker has picked the turn-off up but hasn't begun it.
            taken.set()
            assert resume.wait(10)
            run(item, queued=queued)

        r.worker._run_item = before_run
        r.mark()
        call = None
        if label == TIMER_LABEL:
            clock.sleep(60)
        else:
            call = asyncio.create_task(client.call_tool(label))
        try:
            await wait_for(taken.is_set)
            assert r.worker.state.queued == 1 and r.worker.state.busy is None
            if label != "load_input_off":
                # The drain's end names one that hasn't run.
                assert await r.app.stop(0) is False
                assert label in r.app.unfinished["load"]
            # It is let go only once the stop is waiting.
            drain_in_real_time(r.worker, clock, resume.set)
            stopping = asyncio.create_task(r.app.stop(DRAIN_S))
            if label == "load_input_off":  # with the stop's own turn-off behind it
                await wait_for(lambda: r.worker.state.queued == 2)
                resume.set()
            assert await stopping is True, r.app.unfinished
        finally:
            resume.set()
        assert r.sent.count(OFF) == 1 and not r.sim.input_on
        assert r.worker._exited.is_set() and r.pending is None
        if call is not None:
            result = await call
            assert not result.is_error, text(result)
            assert '"off"' in json.dumps(result.structured_content)


@pytest.mark.parametrize(
    "route", ["load_input_off", "bench_safe", "set aside", "timer"]
)
async def test_only_a_read_of_off_after_a_turn_off_ends_the_timer(bench, clock, route):
    a = ADAPTER
    async with serving(bench()) as r:

        async def turn_off():
            if route == "set aside":
                r.worker._set_health(Health.QUARANTINED, "a lost reply")
            if route != "timer":
                return await r.tool("bench_safe" if route == "set aside" else route)
            attempts = r.sent.count("mark")
            clock.sleep(60)
            await wait_for(lambda: r.sent.count("mark") > attempts)
            await wait_for(lambda: r.pending is None or r.book.wait_s() > 0)
            await settle(r.app)

        r.show_the_timer()
        op_id = await r.input_on(60)
        doubtful = a.off_reply + a.on_reply  # it may have answered something else
        for reply in (a.on_reply, *a.not_off, doubtful):

            def answer(_, reply=reply):
                r.tap.answers[a.input] = [reply]

            r.tap.answers.clear()
            r.tap.after[a.off] = answer
            r.mark()
            await turn_off()
            assert OFF in r.sent and r.pending == op_id, reply
            assert "end" not in r.sent and r.ended == [] and r.panel_way(), reply
        r.tap.answers.clear()

        # Nor does a read of off if the link fails before the stop is over.
        r.tap.after[a.measure] = lambda sim: setattr(sim, "gone", True)
        r.mark()
        await turn_off()
        assert OFF in r.sent and r.pending == op_id and "end" not in r.sent
        r.sim.gone = False

        # A panel unlocked in between makes the first turn-off count for nothing. The
        # second one's own read ends the timer.
        clock.sleep(10)
        await turn_off()
        assert r.pending is None and r.ended == [op_id] and not r.panel_way()
        for info in (r.session, r.other):
            await r.tool("bench_release", info, instruments=["load"])
        op_id = await r.input_on(60)
        r.tap.after[a.input] = a.take_panel
        r.mark()
        await turn_off()
        assert r.sent.count("mark") == r.sent.count(OFF) == 2
        assert r.sent[-2:] == ["end", "save"] and r.sent.count("end") == 1
        assert r.pending is None and r.ended == [op_id] and not r.sim.input_on


@pytest.mark.parametrize("stray", [False, True])
async def test_a_stop_while_the_link_waits_holds_the_turn_on_back(
    clock, monkeypatch, bench, stray
):
    """The load needs a pause after each message, and silence after half a line that it
    said unasked. A stop accepted in either is in time."""
    sleep, stops, said = type(clock).sleep, [], []

    def pausing(self, seconds):
        sleep(self, seconds)
        if stops or r.driver.energizing != "input":
            return
        if stray and not said:
            said.append(r.tap.say(b"CH1 Output_Fault_Code 8"))
        else:
            stops.append(seconds)
            r.app.begin_safe()

    monkeypatch.setattr(type(clock), "sleep", pausing)
    r = bench()
    async with serving(r):
        result = await r.tool("load_input_on", **await r.arguments(timer_s=600))
        assert stops and result.is_error and "A stop ran" in text(result), text(result)
        assert ON not in r.tap.received and not r.sim.input_on
        assert not r.worker._transport.poisoned  # and the way for the stop is free
