"""Instrument workers: the queue, sequences and the commit gate (Design 5.2, 9.2).

Every wait in these tests is on an event or a condition the test controls (a held
command, a queue length, a later call that can only run once the earlier ones have
finished), never on a sleep that hopes the worker got there first.
"""

import asyncio
import dataclasses
import json
import logging
import math
import threading
import time
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from conftest import FakeClock, FakeDriver, FakeTransport, ScriptedDevice
from pydantic import ValidationError

from beamfind.catalog.model import Catalog
from beamfind.catalog.scpi import ParsedCommand, parse, render
from beamfind.command_tools import (
    _query_sequence,
    _set_sequence,
    check_form,
    classify,
)
from beamfind.config import ChannelLimit, UnitConfig, load_bench
from beamfind.effects import Effect
from beamfind.instruments.base import IDN_ENTRY, Identity, ModelRow, ToolError
from beamfind.journal import INTENTS, Journal, JournalError, public_id
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeadlineExceeded,
    DeviceGone,
    InstrumentRefused,
    Transport,
    TransportError,
)
from beamfind.transports.serial import (
    NO_ANSWER,
    LineFraming,
    LineSettings,
    SerialTransport,
)
from beamfind.transports.usbtmc import MIN_TIMEOUT_MS, StbMode, UsbtmcTransport
from beamfind.workers import (
    CLEANUP_S,
    TAKEN_BACK,
    Authority,
    Cancelled,
    Health,
    InstrumentWorker,
    Priority,
    Refused,
    UnitState,
    UnitUnavailable,
)

pytestmark = pytest.mark.anyio

MINI = Path(__file__).parent / "catalog" / "mini.json"
# The behavioural tests' bench file: the shipped example's supply, with a voltage
# cap asked for on every channel.
FIXTURE = Path(__file__).parent / "fixtures" / "bench.toml"

# Entries added to mini.json for these tests: an error queue for collect_errors, an
# ENERGIZE form a direct command may send, and a FORBIDDEN form a catalog forgot to
# refuse.
EXTRA_ENTRIES = [
    {
        "id": "system.error",
        "header": "SYSTem:ERRor[:NEXT]",
        "page": "2-45",
        "group": "System",
        "description": "Reads the oldest error in the queue.",
        "pattern": "SYSTem:ERRor[:NEXT]",
        "query": {
            "wire": "SYSTEM:ERROR?",
            "effect": "PASSIVE",
            "reply": "line",
            "internal": "read by the worker",
            "verified_on_bench": "test",
        },
    },
    {
        "id": "voltage.live",
        "header": "VOLTage:LIVE",
        "page": "test",
        "group": "Source",
        "description": "A test form that changes what a live output delivers.",
        "pattern": "VOLTage:LIVE",
        "set": {
            "wire": "VOLTAGE:LIVE",
            "effect": "ENERGIZE",
            "args": [
                {"name": "volts", "type": "number", "min": 0, "max": 30, "safety": True}
            ],
        },
    },
    {
        "id": "system.password",
        "header": "SYSTem:PASSword",
        "page": "test",
        "group": "System",
        "description": "A FORBIDDEN form the catalog didn't mark refused.",
        "pattern": "SYSTem:PASSword",
        "set": {"wire": "SYSTEM:PASSWORD", "effect": "FORBIDDEN"},
    },
    {
        "id": "system.local",
        "header": "SYSTem:LOCal",
        "page": "test",
        "group": "System",
        "description": "Returns the instrument to local control: a clean-up step.",
        "pattern": "SYSTem:LOCal",
        "set": {
            "wire": "SYSTEM:LOCAL",
            "effect": "CONFIGURE",
            "internal": "sent by the driver's write framing",
        },
    },
]

DEFAULT_REPLIES = {
    "INSTRUMENT:COMBINE?": "NONE",
    "SYSTEM:ERROR?": '0, "No error"',
    "VOLTAGE?": "5",
}

TOKEN_A, TOKEN_B = "token-a", "token-b"
PROMPT_A = Authority(TOKEN_A, "session A", "prompt")
PROMPT_B = Authority(TOKEN_B, "session B", "prompt")
READER = Authority(TOKEN_A, "session A", "none")
SAFE = Authority(TOKEN_A, "session A", "safe")
CH1 = {"CH1": ChannelLimit(volts=5.0, amps=0.2)}
WAIT_S = 5.0  # how long a test waits for something the worker must do


def mini_catalog(
    *, verified: frozenset[str] = frozenset(), **changes: object
) -> Catalog:
    """mini.json with EXTRA_ENTRIES, ``changes`` to its top level, and the query forms
    of the entries in ``verified`` marked as verified on the bench."""
    data = json.loads(MINI.read_text())
    data["entries"] += EXTRA_ENTRIES
    data |= changes
    for entry in data["entries"]:
        if entry["id"] in verified:
            entry["query"]["verified_on_bench"] = "test"
    return Catalog.model_validate(data)


@dataclass
class Result:
    """A sequence's result with notes, as a ToolResult has (Task 13)."""

    value: object = None
    notes: list[str] = field(default_factory=list)


class Bench:
    """A started worker around a FakeTransport (or the ``transport`` given) and a
    FakeDriver.

    Its callbacks record each call in ``calls``, in order, then run the test's hook.
    ``finished`` also records the label and stimulus time it was given, in
    ``stimuli``, and ``admit`` the label, in ``admitted``. Given ``clock``, the
    worker's wall clock is ``clock.wall``.
    """

    def __init__(
        self,
        journal_dir: Path,
        unit: UnitConfig,
        *,
        catalog: Catalog | None = None,
        clock: FakeClock | None = None,
        driver: FakeDriver | None = None,
        replies: dict[str, str] | None = None,
        transport: Transport | None = None,
        admit=None,
        authorize=None,
        finished=None,
    ) -> None:
        self.catalog = catalog or mini_catalog()
        self.calls: list[tuple] = []
        self.timers: list[float | None] = []  # each authorize's timer_s
        self.stimuli: list[tuple[str, float | None]] = []  # each finished's
        self.admitted: list[str] = []  # the label each admit was given
        self.transport = transport or FakeTransport(
            DEFAULT_REPLIES | (replies or {}),
            clock=clock.monotonic if clock else None,
        )
        self.driver = driver or FakeDriver()
        self.journal_dir = journal_dir
        self.journal = Journal(journal_dir)
        self._hooks = {"admit": admit, "authorize": authorize, "finished": finished}
        timing = (
            {"clock": clock.monotonic, "sleep": clock.sleep, "wall": clock.wall}
            if clock
            else {}
        )
        self.worker = InstrumentWorker(
            unit,
            self.driver,
            lambda: self.transport,
            self.catalog,
            self.journal,
            admit=self._admit,
            authorize=self._authorize,
            finished=self._finished,
            on_generation=self._on_generation,
            kernel_log=lambda usb_path, since: [],  # never the real journalctl
            **timing,
        )

    def _admit(self, authority: Authority, unit: str, *, label: str) -> None:
        self.calls.append(("admit", authority.session, unit))
        self.admitted.append(label)
        if self._hooks["admit"]:
            self._hooks["admit"](authority, unit)

    def _authorize(
        self, authority, unit, generation, effect, values, *, timer_s=None
    ) -> None:
        self.calls.append(("authorize", authority, unit, generation, effect, values))
        self.timers.append(timer_s)
        if self._hooks["authorize"]:
            self._hooks["authorize"](authority, unit, generation, effect, values)

    def _finished(
        self,
        authority: Authority,
        unit: str,
        wrote: bool,
        *,
        label: str,
        stimulus_wall: float | None,
    ) -> None:
        self.calls.append(("finished", authority.session, unit, wrote))
        self.stimuli.append((label, stimulus_wall))
        if self._hooks["finished"]:
            self._hooks["finished"](authority, unit, wrote)

    def _on_generation(self, unit: str, generation: int) -> None:
        self.calls.append(("on_generation", unit, generation))

    def calls_to(self, name: str) -> list[tuple]:
        return [call for call in self.calls if call[0] == name]

    async def run(
        self,
        fn,
        *,
        authority: Authority = PROMPT_A,
        writes: bool = True,
        priority: Priority = Priority.NORMAL,
        deadline_s: float = 30.0,
        label: str = "test call",
    ):
        return await self.worker.submit(
            fn,
            label=label,
            authority=authority,
            writes=writes,
            deadline_s=deadline_s,
            priority=priority,
        )

    def start(self, fn, **options) -> asyncio.Task:
        return asyncio.create_task(self.run(fn, **options))

    async def settle(self) -> None:
        """Return once every item queued before now has finished: a JOB item runs
        after them all, on the same thread."""
        await self.run(
            lambda ctx: None, writes=False, authority=READER, priority=Priority.JOB
        )

    def events(self, kind: str) -> list[dict]:
        return [r for r in self.journal.recent_audit(1000) if r["type"] == kind]

    def commands(self) -> list[dict]:
        return self.events("command")


async def wait_for(event) -> None:
    """Wait, off the event loop, for a threading.Event the worker thread sets."""
    assert await asyncio.to_thread(event.wait, WAIT_S), "timed out"


async def wait_until(condition) -> None:
    """Wait for a condition on state the worker changes (such as a queue length)."""
    end = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.001)


@pytest.fixture
async def make_bench(tmp_path, unit_config):
    benches: list[Bench] = []

    def make(**options) -> Bench:
        journal_dir = tmp_path / f"bench{len(benches)}"
        journal_dir.mkdir()
        bench = Bench(journal_dir, unit_config(), **options)
        benches.append(bench)
        bench.worker.start()
        return bench

    yield make
    for bench in benches:
        if isinstance(bench.transport, FakeTransport):
            bench.transport.release_all()
        await bench.worker.stop(drain_s=WAIT_S)
        # stop() waits on the worker's clock, which may be fake: so no worker thread
        # outlives its test, wait for the thread itself too.
        thread = bench.worker._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, WAIT_S)
            assert not thread.is_alive()


def send_volts(volts: float):
    """A sequence that sets the voltage (a CONFIGURE write)."""
    return lambda ctx: ctx.send("source.voltage", {"volts": volts})


def energize(ctx) -> Result:
    """A sequence that passes the commit gate, then turns the output on."""
    ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
    ctx.send("output.state", {"state": True})
    return Result("on")


# Types


def test_types():
    assert [p.name for p in sorted(Priority)] == ["SAFE", "NORMAL", "JOB"]
    assert {h.name for h in Health} == {
        "OK",
        "ABSENT",
        "INITIALIZING",
        "QUARANTINED",
        "WEDGED",
    }
    state = UnitState("supply")
    assert (state.health, state.generation, state.safe_epoch) == (Health.ABSENT, 0, 0)
    assert state.turned_on_by == {} and state.notices == []
    assert UnitState("psa").notices is not state.notices
    assert Authority(None, "start-up", "none").grant_id is None
    assert Refused("no").reason == "no"


def test_unit_config_factory_is_valid(unit_config):
    unit = unit_config()
    assert isinstance(unit, UnitConfig)
    assert (unit.name, unit.driver) == ("supply", "keithley2230")
    assert unit.usb_serial == unit.instrument_serial == "1234567"
    # The tests' bench file's limits and wiring.
    fixture = load_bench(FIXTURE).units["supply"]
    assert unit.limits == fixture.limits
    assert unit.wiring == fixture.wiring
    assert unit.wiring_date == fixture.wiring_date
    assert unit_config(name="psa").name == "psa"
    with pytest.raises(ValidationError):
        unit_config(name="x")


# The queue


async def test_sequences_never_interleave(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("VOLTAGE 1")

    def two_steps(volts):
        def fn(ctx):
            ctx.send("source.voltage", {"volts": volts})
            ctx.send("source.voltage", {"volts": volts + 0.5})
            return volts

        return fn

    first = bench.start(two_steps(1))
    await wait_for(hold.reached)
    second = bench.start(two_steps(2))
    await wait_until(lambda: bench.worker.state.queued == 1)
    hold.release.set()
    assert (await first, await second) == (1, 2)
    assert bench.transport.sent == [
        "VOLTAGE 1",
        "VOLTAGE 1.5",
        "VOLTAGE 2",
        "VOLTAGE 2.5",
    ]


async def test_many_callers_never_interleave(make_bench):
    bench = make_bench()

    def two_steps(volts):
        def fn(ctx):
            ctx.send("source.voltage", {"volts": volts})
            ctx.send("source.voltage", {"volts": volts + 0.5})

        return fn

    await asyncio.gather(*(bench.start(two_steps(v)) for v in range(1, 21)))
    sent = bench.transport.sent
    assert len(sent) == 40
    for first, second in zip(sent[::2], sent[1::2]):
        assert second == first + ".5"


async def test_safe_priority_jumps_queue(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("VOLTAGE 1")
    blocker = bench.start(send_volts(1))
    await wait_for(hold.reached)
    order = []
    normal = bench.start(lambda ctx: order.append("normal"))
    await wait_until(lambda: bench.worker.state.queued == 1)
    job = bench.start(lambda ctx: order.append("job"), priority=Priority.JOB)
    await wait_until(lambda: bench.worker.state.queued == 2)
    safe = bench.start(
        lambda ctx: order.append("safe"), priority=Priority.SAFE, authority=SAFE
    )
    await wait_until(lambda: bench.worker.state.queued == 3)
    hold.release.set()
    await asyncio.gather(blocker, normal, job, safe)
    assert order == ["safe", "normal", "job"]


async def test_transport_opens_on_the_first_sequence(make_bench):
    bench = make_bench()
    assert bench.transport.opened == 0  # start() opens nothing
    await bench.run(send_volts(1))
    await bench.run(send_volts(2))
    assert bench.transport.opened == 1
    assert bench.worker.state.connected


async def test_submit_needs_a_finite_deadline_and_a_bool_writes(make_bench):
    bench = make_bench()
    for deadline_s in (0, -1, math.nan, math.inf):
        with pytest.raises(ValueError, match="deadline"):
            await bench.run(send_volts(1), deadline_s=deadline_s)
    with pytest.raises(TypeError, match="writes"):
        await bench.run(send_volts(1), writes=1)
    assert bench.transport.sent == []


# Cancellation


async def test_cancel_while_queued_never_runs(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("VOLTAGE 1")
    blocker = bench.start(send_volts(1))
    await wait_for(hold.reached)
    ran = []
    queued = bench.start(lambda ctx: ran.append("ran"), authority=PROMPT_B)
    await wait_until(lambda: bench.worker.state.queued == 1)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    hold.release.set()
    await blocker
    await bench.settle()
    assert ran == []
    assert ("admit", TOKEN_B, "supply") not in bench.calls
    [event] = bench.events("cancelled")
    assert event["session_id"] == public_id(TOKEN_B)
    assert event["unit"] == "supply"
    assert event["detail"]["stage"] == "queued"


async def test_cancel_before_commit_sends_nothing_energizing(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("VOLTAGE 5")
    raised = []

    def fn(ctx):
        ctx.send("source.voltage", {"volts": 5})  # "A"; the caller is cancelled here
        try:
            ctx.commit(Effect.ENERGIZE, {}, CH1)
        except Cancelled:
            raised.append("Cancelled")
            raise
        ctx.send("output.state", {"state": True})

    task = bench.start(fn)
    await wait_for(hold.reached)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    hold.release.set()
    await bench.settle()
    assert raised == ["Cancelled"]
    assert bench.transport.sent == ["VOLTAGE 5"]
    assert bench.journal.operations() == []
    [event] = bench.events("cancelled")
    assert event["session_id"] == public_id(TOKEN_A)
    assert event["detail"]["stage"] == "running"
    # The claim is still released, and VOLTAGE was a write.
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", True)]


async def test_check_cancelled_stops_a_sequence_between_steps(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("VOLTAGE 1")

    def fn(ctx):
        ctx.send("source.voltage", {"volts": 1})
        ctx.check_cancelled()
        ctx.send("source.voltage", {"volts": 2})

    task = bench.start(fn)
    await wait_for(hold.reached)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    hold.release.set()
    await bench.settle()
    assert bench.transport.sent == ["VOLTAGE 1"]


async def test_commit_first_then_caller_gone_still_finishes(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("OUTPUT ON")

    def fn(ctx):
        energize(ctx)
        ctx.check_cancelled()  # a committed sequence can't be cancelled
        ctx.send("source.voltage", {"volts": 5})  # its later steps still run
        return Result("on")

    task = bench.start(fn)
    await wait_for(hold.reached)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    hold.release.set()
    await bench.settle()
    assert bench.transport.sent == ["OUTPUT ON", "VOLTAGE 5"]
    [op] = bench.journal.operations()
    assert op["status"] == "done"
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", True)]
    assert bench.events("cancelled") == []


async def test_results_cross_threads_safely(make_bench):
    bench = make_bench()
    loop = asyncio.get_running_loop()
    problems = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda loop, context: problems.append(context))
    try:
        hold = bench.transport.hold("VOLTAGE 1")
        task = bench.start(lambda ctx: send_volts(1)(ctx) or Result("late"))
        await wait_for(hold.reached)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        hold.release.set()
        # The worker resolves the cancelled call's Future, then this one's, in order.
        await bench.settle()
    finally:
        loop.set_exception_handler(previous)
    assert problems == []
    assert task.cancelled()


# The commit gate


async def test_journal_failure_prevents_the_write(make_bench, monkeypatch):
    bench = make_bench()

    def failing_intent(op_id, **fields):
        raise JournalError("disk full")

    monkeypatch.setattr(bench.journal, "intent", failing_intent)
    with pytest.raises(Refused, match="couldn't journal the intent: disk full"):
        await bench.run(energize)
    assert bench.transport.sent == []
    assert bench.journal.operations() == []
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", False)]
    [event] = bench.events("refused")
    assert "disk full" in event["detail"]["reason"]


async def test_unsynced_intent_gets_a_failed_outcome(make_bench, monkeypatch):
    """The intent reached the file but its sync failed: the best-effort outcome keeps
    it from being reported as incomplete for ever."""
    bench = make_bench()
    write_intent = bench.journal.intent

    def unsynced_intent(op_id, **fields):
        write_intent(op_id, **fields)
        raise JournalError("fsync failed")

    monkeypatch.setattr(bench.journal, "intent", unsynced_intent)
    with pytest.raises(Refused, match="couldn't journal the intent: fsync failed"):
        await bench.run(energize)
    assert bench.transport.sent == []
    assert bench.journal.incomplete() == []
    [op] = bench.journal.operations()
    assert op["status"] == "failed"
    assert "fsync failed" in op["outcome_detail"]["reason"]


async def test_safe_epoch_refuses_an_older_item(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("VOLTAGE 1")
    blocker = bench.start(send_volts(1))
    await wait_for(hold.reached)
    older = bench.start(energize)
    await wait_until(lambda: bench.worker.state.queued == 1)
    assert bench.worker.begin_safe() == 1
    safe = bench.start(
        lambda ctx: ctx.send("output.state", {"state": False}),
        authority=SAFE,
        priority=Priority.SAFE,
    )
    await wait_until(lambda: bench.worker.state.queued == 2)
    hold.release.set()
    await blocker
    await safe
    with pytest.raises(Refused, match="a stop ran after this call was made"):
        await older
    assert bench.transport.sent == ["VOLTAGE 1", "OUTPUT OFF"]
    assert bench.journal.operations() == []
    [event] = bench.events("refused")
    assert event["session_id"] == public_id(TOKEN_A)


@pytest.mark.parametrize("stop", ["accepted", "waiting", "accepted at the look"])
async def test_a_stop_while_the_link_waits_holds_a_write_back(make_bench, stop):
    """A stop that ran, or a turn-off that waits, such as the service timer's. What didn't
    go out isn't listed as sent, or a turn-on would be reported as one that may be on. What
    did go out went after the link's wait, not before it."""
    sent, walls = [], []
    bench = make_bench()
    worker, link = bench.worker, bench.transport
    send, link.last_look = link.send, None

    def waiting(command, deadline):
        look, link.last_look = link.last_look, None
        if command == "VOLTAGE 2" and stop == "accepted":
            worker.begin_safe()
        elif command == "VOLTAGE 2" and stop == "waiting":
            worker._turn_off_waiting = lambda: "the timer"
        elif command == "VOLTAGE 2":  # it holds the lock that this one waits for
            worker._turn_off_waiting = lambda: worker.begin_safe() and None
        else:
            wall = worker._wall
            worker._wall = lambda: wall() + 0.6
            walls.append(worker._wall())
        if look is not None:
            look()
        send(command, deadline)

    link.send = waiting

    def fn(ctx):
        with ctx.optional_io(sent):
            ctx.send("source.voltage", {"volts": 1})
            assert ctx._write_wall >= walls[0]
            ctx.send("source.voltage", {"volts": 2})

    with pytest.raises(Refused, match="so VOLTAGE 2 wasn't sent"):
        await bench.run(fn)
    assert bench.transport.sent == ["VOLTAGE 1"]
    assert sent == [("source.voltage", {"volts": 1})]
    assert "VOLTAGE 2" not in [r["command"] for r in bench.events("command")]


async def test_set_up_and_clean_up_never_give_way_to_a_stop(make_bench):
    bench = make_bench()

    def set_up(ctx):
        bench.worker.begin_safe()
        ctx.send("source.voltage", {"volts": 1})

    def fn(ctx):
        try:
            ctx.send("source.voltage", {"volts": 2})
        finally:
            with ctx.cleanup():
                ctx.send("source.voltage", {"volts": 3})

    bench.driver.hooks["on_connect"] = set_up
    with pytest.raises(Refused, match="so VOLTAGE 2 wasn't sent"):
        await bench.run(fn)
    assert bench.transport.sent == ["VOLTAGE 1", "VOLTAGE 3"]


async def test_safe_epoch_is_the_one_the_call_was_received_with(make_bench):
    """Review round 1 of Task 19 (R46): an Authority carries each unit's bench_safe
    epoch from when the server received the call, so a call that reaches submit
    only after a bench_safe began is still refused at its commit. An epoch above the
    unit's own counts as the unit's (fail closed)."""
    bench = make_bench()
    received = dataclasses.replace(PROMPT_A, safe_epochs={"supply": 0})
    assert bench.worker.begin_safe() == 1
    with pytest.raises(Refused, match="a stop ran after this call was made"):
        await bench.run(energize, authority=received)
    assert bench.transport.sent == []
    assert bench.journal.operations() == []
    ahead = dataclasses.replace(PROMPT_A, safe_epochs={"supply": 7})
    assert bench.worker.begin_safe() == 2
    assert (await bench.run(energize, authority=ahead)).value == "on"
    # Another unit's epoch, or none, leaves the one at submit.
    other = dataclasses.replace(PROMPT_A, safe_epochs={"afg": 0})
    assert (await bench.run(energize, authority=other)).value == "on"
    assert dataclasses.replace(PROMPT_A, safe_epochs={"supply": 0}) == PROMPT_A


# The second check, once the intent is written (final review F4): the intent is
# synced outside the item's lock, so a bench_safe, a drain, a caller going away or
# a grant ending can land during the sync. The commit checks everything again after
# it, under the lock, and a refusal there journals the intent's outcome as failed.

AFTER_INTENT = "refused after the intent was written; nothing was sent"


def slow_intent(bench: Bench, monkeypatch) -> tuple[threading.Event, threading.Event]:
    """Hold each intent open, as a slow sync would: (writing, release). The intent
    is written once the test releases it."""
    writing, release = threading.Event(), threading.Event()
    write_intent = bench.journal.intent

    def held(op_id, **fields):
        writing.set()
        release.wait(WAIT_S)
        write_intent(op_id, **fields)

    monkeypatch.setattr(bench.journal, "intent", held)
    return writing, release


def failed_after_intent(bench: Bench, reason: str) -> dict:
    """The one operation was journaled, then failed with nothing sent: it."""
    [op] = bench.journal.operations()
    assert op["status"] == "failed"
    assert op["outcome_detail"] == {"reason": f"{AFTER_INTENT}: {reason}"}
    assert bench.journal.incomplete() == []
    return op


async def test_the_commit_checks_again_once_the_intent_is_written(
    make_bench, monkeypatch
):
    """The normal path: while the intent is synced, the item is committing (not
    yet committed) and its lock is free; then every check runs again, authorize
    too, and the call goes ahead."""
    bench = make_bench()
    writing, release = slow_intent(bench, monkeypatch)
    task = bench.start(energize)
    await wait_for(writing)
    item = bench.worker._current
    assert item.state == "committing"
    assert item.lock.acquire(blocking=False)  # not held during the sync
    item.lock.release()
    release.set()
    assert (await task).value == "on"
    assert len(bench.calls_to("authorize")) == 2
    assert bench.transport.sent == ["OUTPUT ON"]
    [op] = bench.journal.operations()
    assert op["status"] == "done"


async def test_bench_safe_during_the_intent_refuses_the_commit(make_bench, monkeypatch):
    """F4 (Sol's C5): bench_safe begins while an approved call's intent is synced.
    The second check refuses the call, with nothing sent; bench_safe's item runs
    after it."""
    bench = make_bench()
    writing, release = slow_intent(bench, monkeypatch)
    task = bench.start(energize)
    await wait_for(writing)
    assert bench.worker.begin_safe() == 1
    safe = bench.start(
        lambda ctx: ctx.send("output.state", {"state": False}),
        authority=SAFE,
        priority=Priority.SAFE,
    )
    await wait_until(lambda: bench.worker.state.queued == 1)
    release.set()
    with pytest.raises(Refused, match="a stop ran after this call was made"):
        await task
    await safe
    assert bench.transport.sent == ["OUTPUT OFF"]
    op = failed_after_intent(bench, "a stop ran after this call was made")
    [event] = bench.events("refused")
    assert event["detail"]["reason"] == "a stop ran after this call was made"
    # Backlog 2's M2: the refusal's audit event names the operation it refused.
    assert event["op_id"] == op["op_id"]


async def test_a_stop_that_finds_an_intent_being_written_says_so(
    make_bench, monkeypatch, caplog
):
    """Backlog 2's M1: stop() returns True for a call still writing its intent when
    the drain ends (it hasn't committed, and its commit refuses), but logs one
    warning saying so: if the process ends first, the next start lists that intent
    as unfinished, and the service log says why. The call wrote before its commit
    (as output_on's preparation writes caps and timers, the master off),
    so the warning says only that the write its intent gates was never sent, not
    that nothing was (backlog 3's review, Minor 4). Nor does it say those writes
    stand: the refused call's clean-up may undo some of them, once its intent write
    resumes (Sol's check of the R82 cleanup)."""
    clock = FakeClock()
    bench = make_bench(clock=clock)
    writing, release = slow_intent(bench, monkeypatch)

    def prepared_then_energized(ctx) -> Result:
        send_volts(1)(ctx)  # the preparation's write, before the commit
        return energize(ctx)

    task = bench.start(prepared_then_energized, label="supply_output_on")
    await wait_for(writing)
    with caplog.at_level(logging.WARNING, logger="beamfind.workers"):
        assert await bench.worker.stop(drain_s=0.2) is True
    [warning] = [r for r in caplog.records if "writing its intent" in r.getMessage()]
    assert warning.levelno == logging.WARNING
    message = warning.getMessage()
    for part in (
        "supply_output_on",
        "OUTPUT ON) was never sent",
        "may already have been sent",
        "may undo",
        "unfinished",
    ):
        assert part in message, part
    assert "nothing was sent" not in message
    assert "stand" not in message
    release.set()
    with pytest.raises(Refused, match="the service is restarting"):
        await task
    assert bench.transport.sent == ["VOLTAGE 1"]  # the gated OUTPUT ON never went


async def test_a_failure_making_the_op_id_strands_nothing(make_bench, monkeypatch):
    """Backlog 2's M3: the op ID is made inside the commit's guarded step, so a
    failure there puts the item back to running, and it ends finished, never left
    committing."""
    bench = make_bench()

    def broken() -> str:
        raise RuntimeError("no op ID")

    monkeypatch.setattr(bench.journal, "new_op_id", broken)
    items = []

    def fn(ctx):
        items.append(ctx._item)
        return energize(ctx)

    with pytest.raises(RuntimeError, match="no op ID"):
        await bench.run(fn)
    [item] = items
    assert item.state == "finished"
    assert item.op_id is None
    assert bench.transport.sent == []
    assert bench.journal.operations() == []


async def test_a_drain_during_the_intent_refuses_the_commit(make_bench, monkeypatch):
    """F4: stop() finds the call writing its intent, which isn't committed: it
    returns True without waiting for the sync, and the second check refuses the
    call, the service draining."""
    clock = FakeClock()
    bench = make_bench(clock=clock)
    writing, release = slow_intent(bench, monkeypatch)
    task = bench.start(energize)
    await wait_for(writing)
    assert await bench.worker.stop(drain_s=0.2) is True
    assert bench.worker.unfinished is None
    release.set()
    with pytest.raises(Refused, match="the service is restarting"):
        await task
    assert bench.transport.sent == []
    failed_after_intent(bench, "the service is restarting")


async def test_a_caller_gone_during_the_intent_refuses_the_commit(
    make_bench, monkeypatch
):
    """F4: the caller goes away while its call's intent is synced. The cancel
    doesn't wait for the sync (F16), and the second check stops the call with
    nothing sent."""
    bench = make_bench()
    writing, release = slow_intent(bench, monkeypatch)
    raised = []

    def fn(ctx):
        try:
            return energize(ctx)
        except Cancelled:
            raised.append("Cancelled")
            raise

    task = bench.start(fn)
    await wait_for(writing)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < WAIT_S / 2  # it didn't wait for the sync
    release.set()
    await bench.settle()
    assert raised == ["Cancelled"]
    assert bench.transport.sent == []
    op = failed_after_intent(
        bench, "the caller went away before the point of no return"
    )
    [event] = bench.events("cancelled")
    assert event["detail"]["stage"] == "running"
    assert event["op_id"] == op["op_id"]  # backlog 2's M2


async def test_a_grant_ending_during_the_intent_refuses_the_commit(
    make_bench, monkeypatch
):
    """F4: the arming grant expires while the call's intent is synced: authorize,
    run again in the second check, refuses the call with nothing sent."""
    expired = threading.Event()

    def authorize(*args):
        if expired.is_set():
            raise Refused("the grant expired")

    bench = make_bench(authorize=authorize)
    writing, release = slow_intent(bench, monkeypatch)
    armed = Authority(TOKEN_A, "session A", "arming", "grant-1")
    task = bench.start(energize, authority=armed)
    await wait_for(writing)
    expired.set()
    release.set()
    with pytest.raises(Refused, match="the grant expired"):
        await task
    assert len(bench.calls_to("authorize")) == 2
    assert bench.transport.sent == []
    failed_after_intent(bench, "the grant expired")


async def test_authorize_gets_actual_values_and_generation(make_bench):
    bench = make_bench()
    await bench.settle()  # opened: the first connection is generation 1
    bench.worker.state.generation = 3
    values = {"CH1": ChannelLimit(volts=5.0004, amps=0.2)}
    await bench.run(lambda ctx: ctx.commit(Effect.ENERGIZE, {}, values))
    # Before the intent and again after it (F4).
    call = ("authorize", PROMPT_A, "supply", 3, Effect.ENERGIZE, values)
    assert bench.calls_to("authorize") == [call, call]
    [op] = bench.journal.operations()
    assert op["generation"] == 3
    assert bench.timers == [None, None]


async def test_authorize_gets_the_calls_timer(make_bench):
    """Ruling R76 (D2(a)): the commit hands authorize the output timer the call
    arms, so an armed call's can be held within its grant."""
    bench = make_bench()
    values = {"CH1": ChannelLimit(volts=5.0, amps=0.2)}
    await bench.run(lambda ctx: ctx.commit(Effect.ENERGIZE, {}, values, timer_s=60))
    assert bench.timers == [60, 60]  # before the intent and after it (F4)


async def test_intent_carries_values_and_channels(make_bench):
    bench = make_bench()
    values = {
        "CH2": ChannelLimit(volts=3.3, amps=0.05),
        "CH1": ChannelLimit(volts=5.0, amps=0.2),
    }
    armed = Authority(TOKEN_A, "session A", "arming", "grant-1")
    op_id = await bench.run(
        lambda ctx: ctx.commit(Effect.ENERGIZE, {"expect": "both"}, values),
        authority=armed,
    )
    [op] = bench.journal.operations()
    assert op["op_id"] == op_id
    assert op["channels"] == ["CH1", "CH2"]
    assert op["values"] == {
        "CH1": {"volts": 5.0, "amps": 0.2},
        "CH2": {"volts": 3.3, "amps": 0.05},
    }
    assert (op["route"], op["grant_id"], op["label"]) == (
        "arming",
        "grant-1",
        "session A",
    )
    assert op["session_id"] == public_id(TOKEN_A)
    assert (op["unit"], op["effect"], op["detail"]) == (
        "supply",
        "ENERGIZE",
        {"expect": "both"},
    )
    assert op["status"] == "done"


async def test_commit_clears_off_verified_and_sets_the_op_id(make_bench):
    bench = make_bench()
    seen = []

    def fn(ctx):
        assert ctx.op_id is None
        ctx.unit.off_verified = True  # as a driver does after reading every output off
        op_id = ctx.commit(Effect.ENERGIZE, {}, CH1)
        seen.append((op_id, ctx.op_id, ctx.unit.off_verified))
        ctx.send("output.state", {"state": True})

    await bench.run(fn)
    [(op_id, ctx_op_id, off_verified)] = seen
    assert op_id == ctx_op_id and off_verified is False
    # Commands after the commit are audited with the op ID.
    [command] = bench.commands()
    assert (command["command"], command["op_id"]) == ("OUTPUT ON", op_id)


async def test_off_verified_resets_when_a_sequence_starts(make_bench):
    bench = make_bench()
    bench.worker.state.off_verified = True
    seen = await bench.run(
        lambda ctx: ctx.unit.off_verified, writes=False, authority=READER
    )
    assert seen is False


async def test_set_outcome_is_journaled(make_bench):
    bench = make_bench()

    def readback_failed(ctx):
        ctx.commit(Effect.ENERGIZE, {}, CH1)
        ctx.set_outcome("failed", {"master": "off"})
        return Result()

    def raised_after_done(ctx):
        ctx.commit(Effect.ENERGIZE, {}, CH1)
        ctx.set_outcome("done")
        raise RuntimeError("readback lost")

    await bench.run(readback_failed)
    with pytest.raises(RuntimeError, match="readback lost"):
        await bench.run(raised_after_done)
    first, second = bench.journal.operations()
    assert (first["status"], first["outcome_detail"]) == ("failed", {"master": "off"})
    assert second["status"] == "unknown"
    assert "readback lost" in second["outcome_detail"]["error"]


async def test_set_outcome_checks_its_status(make_bench):
    bench = make_bench()
    with pytest.raises(ValueError, match="bogus"):
        await bench.run(lambda ctx: ctx.set_outcome("bogus"))


async def test_authorize_refusal_stops_before_write(make_bench):
    def authorize(*args):
        raise PermissionError("the grant has expired")

    bench = make_bench(authorize=authorize)
    with pytest.raises(Refused, match="the grant has expired"):
        await bench.run(energize)
    assert bench.transport.sent == []
    assert bench.journal.operations() == []
    [event] = bench.events("refused")
    assert event["session_id"] == public_id(TOKEN_A)
    assert event["detail"]["reason"] == "the grant has expired"


async def test_commit_refuses_read_only_safe_and_repeated_commits(make_bench):
    bench = make_bench()
    with pytest.raises(Refused, match="read-only"):
        await bench.run(energize, writes=False, authority=READER)
    with pytest.raises(Refused, match="bench_safe"):
        await bench.run(energize, authority=SAFE, priority=Priority.SAFE)
    assert bench.journal.operations() == []

    def twice(ctx):
        ctx.commit(Effect.ENERGIZE, {}, CH1)
        ctx.commit(Effect.ENERGIZE, {}, CH1)
        ctx.send("output.state", {"state": True})

    with pytest.raises(Refused, match="already"):
        await bench.run(twice)
    [op] = bench.journal.operations()
    assert op["status"] == "unknown"  # it raised after its commit
    assert bench.transport.sent == []


async def test_commit_values_must_be_channel_limits(make_bench):
    bench = make_bench()
    with pytest.raises(TypeError, match="ChannelLimit"):
        await bench.run(
            lambda ctx: ctx.commit(
                Effect.ENERGIZE, {}, {"CH1": {"volts": 5, "amps": 1}}
            )
        )
    assert bench.journal.operations() == []


async def test_an_intent_that_fails_to_format_leaves_the_item_running(make_bench):
    """Sol's review of Task 8 (Minor 3): a value that passes authorize but can't be
    written into the intent puts the item back to running, so the sequence can still
    commit (backlog 2's M3)."""
    bench = make_bench()
    states = []

    def sequence(ctx):
        malformed = {"CH1": ChannelLimit.model_construct(volts=1.0)}
        try:
            ctx.commit(Effect.ENERGIZE, {}, malformed)
        except AttributeError:
            states.append(ctx._item.state.name)
        return ctx.commit(Effect.ENERGIZE, {}, CH1)

    op_id = await bench.run(sequence)
    assert states == ["RUNNING"]
    assert isinstance(op_id, str)


async def test_channel_names_that_fail_to_sort_leave_the_item_running(make_bench):
    """Sol's re-review (Minor 3): the intent's channel names are sorted inside the
    guarded step, so names that can't be sorted put the item back to running."""
    bench = make_bench()
    states = []

    def sequence(ctx):
        mixed = {**CH1, 1: ChannelLimit(volts=1.0, amps=0.1)}
        with pytest.raises(TypeError, match="not supported"):
            ctx.commit(Effect.ENERGIZE, {}, mixed)
        states.append(ctx._item.state.name)
        return ctx.commit(Effect.ENERGIZE, {}, CH1)

    op_id = await bench.run(sequence)
    assert states == ["RUNNING"]
    assert isinstance(op_id, str)


# Admission and finishing


class LeaseHeld(Exception):
    pass


async def test_admit_runs_at_dequeue_and_its_exception_reaches_the_caller(make_bench):
    def admit(authority, unit):
        if authority.session == TOKEN_B:
            raise LeaseHeld("supply is leased to session A until 10:42")

    bench = make_bench(admit=admit)
    hold = bench.transport.hold("VOLTAGE 1")
    blocker = bench.start(send_volts(1), writes=False, authority=READER)
    await wait_for(hold.reached)
    ran = []
    task = bench.start(lambda ctx: ran.append("ran"), authority=PROMPT_B)
    await wait_until(lambda: bench.worker.state.queued == 1)
    assert bench.calls_to("admit") == []  # not when it was submitted
    hold.release.set()
    with pytest.raises(LeaseHeld, match="leased to session A"):
        await task
    await blocker
    assert ran == []
    assert bench.calls_to("admit") == [("admit", TOKEN_B, "supply")]
    assert bench.calls_to("finished") == []  # nothing was claimed
    [event] = bench.events("refused")
    assert event["session_id"] == public_id(TOKEN_B)
    assert event["detail"]["stage"] == "admission"


async def test_read_only_items_skip_admit_and_finished(make_bench):
    bench = make_bench()
    assert (
        await bench.run(lambda ctx: ctx.query("instrument.combine"), writes=False)
        == "NONE"
    )
    assert bench.calls_to("admit") == bench.calls_to("finished") == []


async def test_finished_runs_before_the_next_dequeue(make_bench):
    leases = {}

    def admit(authority, unit):
        holder = leases.get(unit)
        if holder not in (None, authority.session):
            raise LeaseHeld(f"{unit} is leased to {holder}")

    def finished(authority, unit, wrote):
        if wrote:
            leases[unit] = authority.session

    bench = make_bench(admit=admit, finished=finished)
    hold = bench.transport.hold("VOLTAGE 1")
    first = bench.start(send_volts(1), authority=PROMPT_A)
    await wait_for(hold.reached)
    second = bench.start(send_volts(2), authority=PROMPT_B)
    await wait_until(lambda: bench.worker.state.queued == 1)
    hold.release.set()
    await first
    with pytest.raises(LeaseHeld, match=f"leased to {TOKEN_A}"):
        await second
    assert [c for c in bench.calls if c[0] in ("admit", "finished")] == [
        ("admit", TOKEN_A, "supply"),
        ("finished", TOKEN_A, "supply", True),
        ("admit", TOKEN_B, "supply"),
    ]
    assert bench.transport.sent == ["VOLTAGE 1"]


async def test_wrote_is_false_without_a_set_form(make_bench):
    bench = make_bench()
    await bench.run(lambda ctx: ctx.query("instrument.combine"))
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", False)]


# Deadlines


async def test_deadline_counts_from_dequeue(make_bench):
    clock = FakeClock()
    bench = make_bench(clock=clock)
    hold = bench.transport.hold("VOLTAGE 1")
    blocker = bench.start(send_volts(1))
    await wait_for(hold.reached)
    deadlines = []

    def later(ctx):
        deadlines.append(ctx.deadline)
        ctx.send("source.voltage", {"volts": 2})
        return ctx.remaining_s()

    task = bench.start(later, deadline_s=10)
    await wait_until(lambda: bench.worker.state.queued == 1)
    clock.now += 100  # it waits in the queue far longer than its deadline
    dequeued_at = clock.now
    hold.release.set()
    assert await task == 10
    await blocker
    assert deadlines == [dequeued_at + 10]
    assert bench.transport.sent == ["VOLTAGE 1", "VOLTAGE 2"]


async def test_deadline_passed_to_every_transport_call(make_bench):
    bench = make_bench(driver=FakeDriver(error_query="system.error"))
    deadlines = []

    def fn(ctx):
        deadlines.append(ctx.deadline)
        ctx.send("source.voltage", {"volts": 5})
        ctx.query("instrument.combine")
        ctx.direct(parse(bench.catalog, "VOLT 3"))
        ctx.direct(parse(bench.catalog, "VOLT?"))

    await bench.run(fn)
    calls = bench.transport.calls
    assert [(method, command) for method, command, _ in calls] == [
        ("send", "VOLTAGE 5"),
        ("send", "INSTRUMENT:COMBINE?"),
        ("receive", "INSTRUMENT:COMBINE?"),
        ("send", "VOLTAGE 3"),
        ("send", "VOLTAGE?"),
        ("receive", "VOLTAGE?"),
        ("send", "SYSTEM:ERROR?"),  # collect_errors, after the sequence
        ("receive", "SYSTEM:ERROR?"),
    ]
    assert {deadline for _, _, deadline in calls} == set(deadlines)


async def test_a_send_after_the_deadline_outside_cleanup_sends_nothing(make_bench):
    clock = FakeClock()
    bench = make_bench(clock=clock)

    def fn(ctx):
        ctx.send("source.voltage", {"volts": 1})
        clock.now += 31
        ctx.send("source.voltage", {"volts": 2})

    with pytest.raises(DeadlineExceeded):
        await bench.run(fn, deadline_s=30)
    assert bench.transport.sent == ["VOLTAGE 1"]
    assert [c["command"] for c in bench.commands()] == ["VOLTAGE 1"]


# Clean-up after an overrun (ruling R27)


def overrun_then_clean_up(clock: FakeClock, windows: list[float]):
    """A sequence that overruns its deadline, then returns to local in clean-up."""

    def fn(ctx):
        try:
            ctx.send("source.voltage", {"volts": 1})
            clock.now += 31
            ctx.send("source.voltage", {"volts": 2})  # DeadlineExceeded, unsent
        finally:
            with ctx.cleanup():
                windows.append(clock.now + CLEANUP_S)
                ctx.send("system.local")
                clock.now += 1  # clean-up takes time; its window doesn't restart

    return fn


async def test_cleanup_after_an_overrun_gets_a_fresh_window(make_bench):
    clock = FakeClock()
    bench = make_bench(clock=clock)
    windows = []
    with pytest.raises(DeadlineExceeded):
        await bench.run(overrun_then_clean_up(clock, windows), deadline_s=30)
    assert bench.transport.sent == ["VOLTAGE 1", "SYSTEM:LOCAL"]
    [window] = windows
    assert [c for c in bench.transport.calls if c[1] == "SYSTEM:LOCAL"] == [
        ("send", "SYSTEM:LOCAL", window)
    ]
    assert [c["command"] for c in bench.commands()] == ["VOLTAGE 1", "SYSTEM:LOCAL"]


async def test_cleanup_before_the_deadline_keeps_the_sequence_deadline(make_bench):
    bench = make_bench()
    deadlines = []

    def fn(ctx):
        deadlines.append(ctx.deadline)
        with ctx.cleanup():
            ctx.send("system.local")

    await bench.run(fn)
    assert bench.transport.calls == [("send", "SYSTEM:LOCAL", deadlines[0])]


async def test_the_cleanup_window_is_bounded(make_bench):
    clock = FakeClock()
    bench = make_bench(clock=clock)

    def fn(ctx):
        clock.now += 31
        with ctx.cleanup():
            ctx.send("system.local")  # opens the window
            clock.now += CLEANUP_S
            ctx.send("source.voltage", {"volts": 1})  # after the window: unsent

    with pytest.raises(DeadlineExceeded, match="clean-up"):
        await bench.run(fn, deadline_s=30)
    assert bench.transport.sent == ["SYSTEM:LOCAL"]


async def test_cleanup_sends_only_passive_or_configure_forms(make_bench):
    bench = make_bench()
    live = parse(bench.catalog, "VOLT 3")

    def energize_in_cleanup(ctx):
        with ctx.cleanup():
            ctx.send("output.state", {"state": False})

    def direct_in_cleanup(ctx):
        with ctx.cleanup():
            ctx.direct(live)

    def commit_in_cleanup(ctx):
        with ctx.cleanup():
            ctx.commit(Effect.ENERGIZE, {}, CH1)

    with pytest.raises(Refused, match="PASSIVE or CONFIGURE"):
        await bench.run(energize_in_cleanup)
    with pytest.raises(Refused, match="clean-up"):
        await bench.run(direct_in_cleanup)
    with pytest.raises(Refused, match="clean-up can't commit"):
        await bench.run(commit_in_cleanup)
    assert bench.transport.sent == []
    assert bench.journal.operations() == []


async def test_cleanup_is_skipped_on_a_poisoned_transport(make_bench):
    bench = make_bench(driver=FakeDriver(error_query="system.error"))
    bench.transport.fail_next("VOLTAGE 1", AmbiguousIO("write", "VOLTAGE 1", "EPIPE"))
    after = []

    def fn(ctx):
        try:
            ctx.send("source.voltage", {"volts": 1})
        finally:
            with ctx.cleanup():
                ctx.send("system.local")
                after.append("ran on")

    with pytest.raises(AmbiguousIO) as raised:  # the original error, not masked
        await bench.run(fn)
    assert bench.transport.sent == ["VOLTAGE 1"]
    assert after == []
    assert [c["command"] for c in bench.commands()] == ["VOLTAGE 1"]
    # After ambiguous I/O, recover is the only hook: no error collection.
    assert bench.driver.calls == ["identify", "on_connect", "recover"]
    assert any("clean-up skipped" in note for note in raised.value.__notes__)


async def test_collect_errors_runs_after_an_overrun(make_bench):
    clock = FakeClock()
    bench = make_bench(clock=clock, driver=FakeDriver(error_query="system.error"))
    windows = []
    with pytest.raises(DeadlineExceeded):
        await bench.run(overrun_then_clean_up(clock, windows), deadline_s=30)
    assert bench.transport.sent == ["VOLTAGE 1", "SYSTEM:LOCAL", "SYSTEM:ERROR?"]
    # One window for the sequence's clean-up and the worker's error collection.
    [window] = windows
    assert [c[2] for c in bench.transport.calls if c[1] == "SYSTEM:ERROR?"] == [
        window,
        window,
    ]
    assert bench.driver.calls == ["identify", "on_connect", "collect_errors"]


# Journal and audit truthfulness (ruling R28)


async def test_commit_after_the_deadline_journals_nothing(make_bench):
    clock = FakeClock()
    bench = make_bench(clock=clock)

    def fn(ctx):
        clock.now += 31
        return energize(ctx)

    with pytest.raises(DeadlineExceeded, match="commit"):
        await bench.run(fn, deadline_s=30)
    assert bench.journal.operations() == []
    assert bench.calls_to("authorize") == []
    assert bench.transport.sent == []


async def test_a_completed_sequence_whose_caller_left_is_not_cancelled(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("VOLTAGE 1")

    def fn(ctx):  # it never checks for cancellation
        ctx.send("source.voltage", {"volts": 1})
        ctx.send("source.voltage", {"volts": 2})

    task = bench.start(fn)
    await wait_for(hold.reached)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    hold.release.set()
    await bench.settle()
    assert bench.transport.sent == ["VOLTAGE 1", "VOLTAGE 2"]
    assert bench.events("cancelled") == []


async def test_a_send_on_a_poisoned_transport_is_not_audited_or_a_write(make_bench):
    bench = make_bench()
    refusals = []

    def fn(ctx):
        try:
            ctx.query("status.operation.instrument.enable")  # no reply: poisoned
        except AmbiguousIO:
            try:
                ctx.send("system.local")
            except TransportError as e:
                refusals.append(str(e))
            raise

    with pytest.raises(AmbiguousIO):
        await bench.run(fn)
    assert bench.transport.sent == ["STATUS:OPERATION:INSTRUMENT:ENABLE?"]
    [refusal] = refusals
    assert "recovery" in refusal and "SYSTEM:LOCAL" in refusal
    assert [c["command"] for c in bench.commands()] == [
        "STATUS:OPERATION:INSTRUMENT:ENABLE?"
    ]
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", False)]


async def test_an_unexpected_authorize_error_is_refused_and_logged(make_bench, caplog):
    def authorize(*args):
        raise TypeError("authorize() got an unexpected argument")

    bench = make_bench(authorize=authorize)
    with (
        caplog.at_level(logging.ERROR, logger="beamfind.workers"),
        pytest.raises(Refused, match="unexpected argument"),
    ):
        await bench.run(energize)
    [record] = [r for r in caplog.records if r.exc_info]
    assert record.exc_info[0] is TypeError
    assert bench.transport.sent == []


# Errors and the audit log


async def test_collect_errors_once_per_sequence(make_bench):
    driver = FakeDriver(error_query="system.error")
    bench = make_bench(
        driver=driver, replies={"SYSTEM:ERROR?": '-222, "Data out of range"'}
    )
    result = await bench.run(energize)
    assert driver.calls == ["identify", "on_connect", "collect_errors"]
    assert result.notes == ['-222, "Data out of range"']
    assert bench.transport.sent == ["OUTPUT ON", "SYSTEM:ERROR?"]
    [op] = bench.journal.operations()
    on, error_query = bench.commands()
    assert (on["command"], on["op_id"]) == ("OUTPUT ON", op["op_id"])
    assert error_query["command"] == "SYSTEM:ERROR?"
    assert error_query["reply"] == '-222, "Data out of range"'
    assert error_query["op_id"] == op["op_id"]

    await bench.run(lambda ctx: ctx.query("instrument.combine"), writes=False)
    assert driver.calls == ["identify", "on_connect"] + ["collect_errors"] * 2
    assert bench.transport.sent.count("SYSTEM:ERROR?") == 2


async def test_no_error_collection_after_ambiguous_io(make_bench):
    driver = FakeDriver(error_query="system.error")
    bench = make_bench(driver=driver)
    bench.transport.fail_next("VOLTAGE 5", AmbiguousIO("write", "VOLTAGE 5", "EPIPE"))
    with pytest.raises(AmbiguousIO):
        await bench.run(send_volts(5))
    assert driver.calls == ["identify", "on_connect", "recover"]
    assert bench.transport.sent == ["VOLTAGE 5"]
    [command] = bench.commands()
    assert command["command"] == "VOLTAGE 5"
    assert "EPIPE" in command["errors"][0]
    # A failed write may still have reached the instrument.
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", True)]


async def test_contract_violation_after_commit_is_unknown(make_bench):
    bench = make_bench()
    bench.transport.fail_next("OUTPUT ON", ContractViolation("reply over its cap"))
    with pytest.raises(ContractViolation):
        await bench.run(energize)
    [op] = bench.journal.operations()
    assert op["status"] == "unknown"


async def test_query_refuses_an_unverified_form(make_bench):
    catalog = mini_catalog(
        queries_require_verification=True, verified=frozenset({"source.voltage"})
    )
    bench = make_bench(catalog=catalog)
    with pytest.raises(Refused, match=r"INSTRUMENT:COMBINE\? .*verified"):
        await bench.run(lambda ctx: ctx.query("instrument.combine"), writes=False)
    with pytest.raises(Refused, match="verified"):
        await bench.run(
            lambda ctx: ctx.direct(parse(catalog, "INST:COM?")), writes=False
        )
    assert await bench.run(lambda ctx: ctx.query("source.voltage"), writes=False) == "5"
    assert bench.transport.sent == ["VOLTAGE?"]


async def test_direct_refuses_internal_and_refused_forms(make_bench):
    bench = make_bench()
    catalog = bench.catalog
    triggered = catalog.entry("voltage.triggered")
    cases = {
        "OUTP ON": "use supply_output_on",
        "STAT:OPER:INST:EVEN?": "read by the worker",
    }
    for text, reason in cases.items():
        with pytest.raises(Refused, match=reason):
            await bench.run(lambda ctx, t=text: ctx.direct(parse(catalog, t)))
    refused = ParsedCommand(triggered, "set", triggered.set, {}, "VOLT:TRIG")
    with pytest.raises(Refused, match="triggered levels"):
        await bench.run(lambda ctx: ctx.direct(refused))
    assert bench.transport.sent == []


async def test_direct_refuses_a_command_from_another_catalog(make_bench):
    bench = make_bench()
    other = mini_catalog()  # equal, but not this worker's catalog
    with pytest.raises(Refused, match="catalog"):
        await bench.run(lambda ctx: ctx.direct(parse(other, "VOLT 3")))
    assert bench.transport.sent == []


async def test_direct_energizing_form_needs_the_commit(make_bench):
    bench = make_bench()
    live = parse(bench.catalog, "VOLT:LIVE 3")
    with pytest.raises(Refused, match="commit"):
        await bench.run(lambda ctx: ctx.direct(live))
    assert bench.transport.sent == []

    def committed(ctx):
        ctx.commit(Effect.ENERGIZE, {"command": live.text}, {})
        return ctx.direct(live)

    assert await bench.run(committed) is None
    assert bench.transport.sent == ["VOLTAGE:LIVE 3"]


@pytest.mark.parametrize("effect", [Effect.ENERGIZE, Effect.DESTRUCTIVE])
async def test_a_marked_form_is_refused_inside_framing(make_bench, effect):
    """What a framing sends isn't the caller's write, so it doesn't count, and an
    ENERGIZE or DESTRUCTIVE form sent there would leave the call's stimulus dated
    before it, or not at all (Plan 2's arm watch). send and direct refuse one inside
    framing, even after the commit, with nothing sent; outside it, it goes."""
    bench = make_bench()
    bench.catalog.entry("voltage.live").set.effect = effect
    live = parse(bench.catalog, "VOLT:LIVE 3")

    def framed_send(ctx) -> None:
        ctx.commit(effect, {"why": "test"}, {})
        with ctx.framing():
            ctx.send("voltage.live", {"volts": 3})

    def framed_direct(ctx) -> None:
        ctx.commit(effect, {"why": "test"}, {})
        with ctx.framing():
            ctx.direct(live)

    for sequence in (framed_send, framed_direct):
        with pytest.raises(Refused) as refused:
            await bench.run(sequence)
        assert refused.value.reason == (
            f"VOLTAGE:LIVE is {effect.name}: what a framing sends isn't the caller's"
            " write, so it never sends one"
        )
    assert bench.transport.sent == []

    def committed(ctx) -> None:
        ctx.commit(effect, {"why": "test"}, {})
        ctx.send("voltage.live", {"volts": 3})

    await bench.run(committed)
    assert bench.transport.sent == ["VOLTAGE:LIVE 3"]
    assert bench.calls_to("finished")[-1][-1] is True  # it counted


async def test_the_driver_sees_each_write_of_the_callers_just_before_it_goes(
    make_bench,
):
    """``before_write``: the driver sees each set form the caller's sequence sends
    (``send``, and ``direct`` for a set), once it is rendered and just before its
    bytes go, so a command refused in rendering never reaches it; and its refusal
    stops the command with nothing written. Queries, a framing's writes and the
    worker's own (open, identify, on_connect) never reach it."""
    bench = make_bench()
    seen: list[tuple[str, list[str]]] = []

    def before_write(ctx, form):
        seen.append((form.wire, list(bench.transport.sent)))
        if form.wire == "OUTPUT":
            raise ToolError("the fake refuses OUTPUT", unit="supply")

    def on_connect(ctx):
        ctx.send("source.voltage", {"volts": 1})

    bench.driver.hooks["before_write"] = before_write
    bench.driver.hooks["on_connect"] = on_connect

    def fn(ctx):
        ctx.query("instrument.combine")
        with ctx.framing():
            ctx.send("source.voltage", {"volts": 2})
        ctx.send("source.voltage", {"volts": 5})
        ctx.direct(parse(bench.catalog, "VOLT 3"))

    await bench.run(fn)
    assert seen == [
        ("VOLTAGE", ["VOLTAGE 1", "INSTRUMENT:COMBINE?", "VOLTAGE 2"]),
        ("VOLTAGE", ["VOLTAGE 1", "INSTRUMENT:COMBINE?", "VOLTAGE 2", "VOLTAGE 5"]),
    ]
    del seen[:]
    sent = len(bench.transport.sent)
    # Refused in rendering (no volts): the driver never saw it.
    with pytest.raises(ValueError, match="VOLTAGE takes volts"):
        await bench.run(lambda ctx: ctx.send("source.voltage", {}))
    assert seen == []
    # Its refusal: nothing written.
    with pytest.raises(ToolError, match="the fake refuses OUTPUT"):
        await bench.run(lambda ctx: ctx.send("output.state", {"state": True}))
    assert [wire for wire, _ in seen] == ["OUTPUT"]
    assert bench.transport.sent[sent:] == []


async def test_forbidden_forms_are_never_sent(make_bench):
    bench = make_bench()
    with pytest.raises(Refused, match="forbidden"):
        await bench.run(lambda ctx: ctx.send("system.password"))
    with pytest.raises(Refused, match="forbidden"):
        await bench.run(lambda ctx: ctx.direct(parse(bench.catalog, "SYST:PASS")))
    assert bench.transport.sent == []


async def test_the_driver_checks_every_command_first_on_the_wire(make_bench):
    """Task 6 (the 2220/2230 design, §8): the driver's ``check_wire`` sees every form
    and its arguments before anything else in rendering, for a set, a query and a
    direct command alike, and its refusal (ToolError) stops the command before any
    byte is written. It sees even a FORBIDDEN form, which the worker refuses after
    it."""
    bench = make_bench()
    seen: list[tuple[str, dict]] = []

    def check_wire(form, args):
        seen.append((form.wire, dict(args)))
        if args.get("volts") == 4:
            raise ToolError("the fake refuses 4 V", unit="supply")

    bench.driver.hooks["check_wire"] = check_wire

    def fn(ctx):
        ctx.send("source.voltage", {"volts": 5})
        ctx.query("instrument.combine")
        return ctx.direct(parse(bench.catalog, "VOLT 3"))

    await bench.run(fn)
    assert seen == [
        ("VOLTAGE", {"volts": 5}),
        ("INSTRUMENT:COMBINE?", {}),
        ("VOLTAGE", {"volts": 3.0}),
    ]
    assert bench.transport.sent == ["VOLTAGE 5", "INSTRUMENT:COMBINE?", "VOLTAGE 3"]
    del seen[:]
    for refused in (
        lambda ctx: ctx.send("source.voltage", {"volts": 4}),
        lambda ctx: ctx.direct(parse(bench.catalog, "VOLT 4")),
    ):
        with pytest.raises(ToolError, match="the fake refuses 4 V"):
            await bench.run(refused)
    with pytest.raises(Refused, match="forbidden"):
        await bench.run(lambda ctx: ctx.send("system.password"))
    assert seen == [
        ("VOLTAGE", {"volts": 4}),
        ("VOLTAGE", {"volts": 4.0}),
        ("SYSTEM:PASSWORD", {}),
    ]
    assert bench.transport.sent == ["VOLTAGE 5", "INSTRUMENT:COMBINE?", "VOLTAGE 3"]


async def test_driver_refusal_from_render_is_refused(make_bench):
    bench = make_bench()
    with pytest.raises(Refused, match="above the maximum"):
        await bench.run(send_volts(31))
    assert bench.transport.sent == []


async def test_every_command_is_audited_once(make_bench):
    bench = make_bench()

    def fn(ctx):
        ctx.send("source.voltage", {"volts": 5})
        return ctx.query("instrument.combine")

    await bench.run(fn, authority=PROMPT_B)
    first, second = bench.commands()
    assert (first["command"], first["reply"], first["errors"]) == (
        "VOLTAGE 5",
        None,
        [],
    )
    assert (second["command"], second["reply"]) == ("INSTRUMENT:COMBINE?", "NONE")
    assert first["session_id"] == second["session_id"] == public_id(TOKEN_B)
    assert first["unit"] == "supply" and first["op_id"] is None


# Journal failures never skip clean-up


async def test_audit_failure_does_not_skip_cleanup(make_bench, monkeypatch, caplog):
    bench = make_bench()

    def failing_audit(*args, **kwargs):
        raise JournalError("audit disk full")

    monkeypatch.setattr(bench.journal, "audit", failing_audit)

    def fn(ctx):
        ctx.send("source.voltage", {"volts": 5})
        ctx.send("output.state", {"state": False})  # the sequence's clean-up
        return Result()

    with caplog.at_level(logging.ERROR, logger="beamfind.workers"):
        result = await bench.run(fn)
    assert bench.transport.sent == ["VOLTAGE 5", "OUTPUT OFF"]
    assert sum("audit disk full" in note for note in result.notes) == 2
    assert "audit disk full" in caplog.text
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", True)]


async def test_event_failure_does_not_skip_finishing(make_bench, monkeypatch):
    def authorize(*args):
        raise PermissionError("not approved")

    bench = make_bench(authorize=authorize)

    def failing_event(*args, **kwargs):
        raise JournalError("audit disk full")

    monkeypatch.setattr(bench.journal, "event", failing_event)
    with pytest.raises(Refused, match="not approved") as raised:
        await bench.run(energize)
    assert any("audit disk full" in note for note in raised.value.__notes__)
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", False)]
    await bench.settle()  # the worker still serves


async def test_outcome_failure_goes_into_notes(make_bench, monkeypatch, caplog):
    bench = make_bench()

    def failing_outcome(*args, **kwargs):
        raise JournalError("journal disk full")

    monkeypatch.setattr(bench.journal, "outcome", failing_outcome)
    with caplog.at_level(logging.ERROR, logger="beamfind.workers"):
        result = await bench.run(energize)
    assert result.value == "on"
    assert any("journal disk full" in note for note in result.notes)
    assert "journal disk full" in caplog.text
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", True)]


# Draining and stopping


async def test_drain_refuses_new_and_cancels_queued(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("VOLTAGE 1")

    def prepare_then_energize(ctx):
        ctx.send("source.voltage", {"volts": 1})
        return energize(ctx)

    running = bench.start(prepare_then_energize)
    await wait_for(hold.reached)
    ran = []
    queued = bench.start(lambda ctx: ran.append("ran"))
    await wait_until(lambda: bench.worker.state.queued == 1)
    bench.worker.drain()
    assert bench.worker.draining
    with pytest.raises(UnitUnavailable, match="the service is restarting") as raised:
        await queued
    assert raised.value.state is bench.worker.state
    with pytest.raises(UnitUnavailable, match="the service is restarting"):
        await bench.run(send_volts(2))
    hold.release.set()
    with pytest.raises(Refused, match="the service is restarting"):
        await running
    assert ran == []
    assert bench.transport.sent == ["VOLTAGE 1"]
    assert bench.journal.operations() == []


async def test_drain_lets_a_committed_item_finish(make_bench):
    bench = make_bench()
    hold = bench.transport.hold("OUTPUT ON")

    def fn(ctx):
        energize(ctx)
        ctx.send("source.voltage", {"volts": 5})
        return Result("on")

    task = bench.start(fn)
    await wait_for(hold.reached)
    bench.worker.drain()
    hold.release.set()
    assert (await task).value == "on"
    assert bench.transport.sent == ["OUTPUT ON", "VOLTAGE 5"]
    [op] = bench.journal.operations()
    assert op["status"] == "done"
    assert await bench.worker.stop(drain_s=WAIT_S) is True


async def test_stop_reports_a_stuck_item_unknown(make_bench):
    clock = FakeClock()
    bench = make_bench(clock=clock)
    hold = bench.transport.hold("OUTPUT ON")
    task = bench.start(energize)
    await wait_for(hold.reached)
    assert await bench.worker.stop(drain_s=0.2) is False
    [op] = bench.journal.operations()
    assert op["status"] == "unknown"
    assert op["outcome_detail"] == {"reason": "the service stopped during the call"}
    with pytest.raises(UnitUnavailable, match="the service stopped during the call"):
        await task
    # When the stuck call does finish, its outcome isn't journaled a second time.
    hold.release.set()
    await wait_until(lambda: bench.calls_to("finished"))
    records = (bench.journal_dir / INTENTS).read_text().splitlines()
    assert [json.loads(r)["type"] for r in records] == ["intent", "outcome"]
    assert bench.journal.operations()[0]["status"] == "unknown"


async def test_stop_with_nothing_running_is_true(make_bench):
    bench = make_bench()
    await bench.run(energize)
    assert await bench.worker.stop(drain_s=WAIT_S) is True
    with pytest.raises(UnitUnavailable, match="the service is restarting"):
        await bench.run(energize)


async def test_stop_while_collecting_errors_after_the_outcome_is_true(make_bench):
    """The sequence has returned and its outcome is journaled; only the error queue
    read is still in flight, so no committed sequence was left running."""
    clock = FakeClock()
    bench = make_bench(clock=clock, driver=FakeDriver(error_query="system.error"))
    hold = bench.transport.hold("SYSTEM:ERROR?")
    task = bench.start(energize)
    await wait_for(hold.reached)
    assert await bench.worker.stop(drain_s=0.2) is True
    [op] = bench.journal.operations()
    assert op["status"] == "done"
    hold.release.set()
    assert (await task).value == "on"


class CommittingDriver(FakeDriver):
    def collect_errors(self, ctx) -> list[str]:
        ctx.commit(Effect.ENERGIZE, {}, CH1)
        return []


async def test_collecting_errors_cannot_commit(make_bench):
    bench = make_bench(driver=CommittingDriver())
    result = await bench.run(lambda ctx: Result("read"))
    assert any("clean-up can't commit" in note for note in result.notes)
    assert bench.journal.operations() == []


async def test_a_second_stop_still_reports_the_stuck_item(make_bench):
    clock = FakeClock()
    bench = make_bench(clock=clock)
    hold = bench.transport.hold("OUTPUT ON")
    task = bench.start(energize)
    await wait_for(hold.reached)
    assert await bench.worker.stop(drain_s=0.2) is False
    # Why, for App.stop and the daemon (Task 22): the operation, journaled unknown.
    [op] = bench.journal.operations()
    first = bench.worker.unfinished
    assert "journaled as unknown" in first
    assert op["op_id"] in first
    assert await bench.worker.stop(drain_s=0.2) is False
    assert bench.worker.unfinished == first
    with pytest.raises(UnitUnavailable):
        await task
    records = (bench.journal_dir / INTENTS).read_text().splitlines()
    assert [json.loads(r)["type"] for r in records] == ["intent", "outcome"]
    hold.release.set()
    await wait_for(bench.worker._exited)
    assert await bench.worker.stop(drain_s=0.2) is True
    assert bench.worker.unfinished is None


async def test_stop_says_when_it_couldnt_journal_the_unknown_outcome(
    make_bench, monkeypatch
):
    """A committed item still running at the drain's end whose unknown outcome
    can't be journaled: stop is False, and its reason doesn't claim it was."""
    clock = FakeClock()
    bench = make_bench(clock=clock)
    hold = bench.transport.hold("OUTPUT ON")
    task = bench.start(energize)
    await wait_for(hold.reached)

    def failing(op_id, status, detail):
        raise JournalError("the disk is full")

    monkeypatch.setattr(bench.journal, "outcome", failing)
    assert await bench.worker.stop(drain_s=0.2) is False
    assert "isn't journaled" in bench.worker.unfinished
    assert "the disk is full" in bench.worker.unfinished
    assert "journaled as unknown" not in bench.worker.unfinished
    with pytest.raises(UnitUnavailable):
        await task


async def test_stop_does_not_wait_past_the_drain_on_a_held_commit(
    make_bench, monkeypatch, caplog
):
    """A commit whose authorize hangs holds the item's lock; stop() gives up on it
    when the drain time is over, says so, and returns False. (The intent's sync no
    longer holds the lock: F4.)"""
    clock = FakeClock()
    authorizing, release = threading.Event(), threading.Event()

    def hung_authorize(*args):
        authorizing.set()
        release.wait(WAIT_S)

    bench = make_bench(clock=clock, authorize=hung_authorize)
    task = bench.start(energize)
    await wait_for(authorizing)
    started = time.monotonic()
    with caplog.at_level(logging.ERROR, logger="beamfind.workers"):
        assert await bench.worker.stop(drain_s=0.2) is False
    assert time.monotonic() - started < WAIT_S / 2  # it didn't wait for the lock
    assert "couldn't check" in caplog.text
    # Nothing is journaled for it, and its reason doesn't claim otherwise (Task 22).
    assert "couldn't check" in bench.worker.unfinished
    assert "journaled as unknown" not in bench.worker.unfinished
    with pytest.raises(UnitUnavailable, match="couldn't check"):
        await task
    release.set()


# Forms that answer, binary replies and raw learn strings (Plan 2, Task 2)

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) + b"IEND\xaeB`\x82"
LEARN = '*RST;:ACQ:STATE 0;:CH1:LAB "a;b"'

# Entries beside mini.json's for these tests: the identity query; a set form that
# answers with a screen image (a request); a query answered by a preamble and then a
# block (binary), and one by a block alone; a raw form for a learn string; and a
# line query with the default 2 s read deadline.
ANSWER_ENTRIES = [
    {
        "id": IDN_ENTRY,
        "header": "*IDN?",
        "page": "test",
        "group": "Status",
        "description": "Reads the identification.",
        "pattern": "*IDN",
        "query": {
            "wire": "*IDN?",
            "effect": "PASSIVE",
            "reply": "line",
            "verified_on_bench": "test",
        },
    },
    {
        "id": "image.capture",
        "header": "HARDCopy",
        "page": "test",
        "group": "Hard Copy",
        "description": "A test form: starts a screen image and answers with it.",
        "pattern": "HARDCopy",
        "set": {
            "wire": "HARDCOPY",
            "effect": "CONFIGURE",
            "args": [{"name": "value", "type": "enum", "values": ["STARt"]}],
            "reply": "binary",
            "max_bytes": 1048576,
            "deadline_s": 10.0,
            "internal": "scope_screenshot reads the screen",
            "verified_on_bench": "test",
        },
    },
    {
        "id": "waveform",
        "header": "WAVFrm?",
        "page": "test",
        "group": "Waveform Transfer",
        "description": "A test form: the preamble, then the curve as a block.",
        "pattern": "WAVFrm",
        "query": {
            "wire": "WAVFRM?",
            "effect": "PASSIVE",
            "reply": "binary",
            "max_bytes": 4096,
            "deadline_s": 30.0,
            "internal": "scope_capture reads the waveform",
            "verified_on_bench": "test",
        },
    },
    {
        "id": "curve",
        "header": "CURVe?",
        "page": "test",
        "group": "Waveform Transfer",
        "description": "A test form: the curve alone, as a block.",
        "pattern": "CURVe",
        "query": {
            "wire": "CURVE?",
            "effect": "PASSIVE",
            "reply": "block",
            "internal": "scope_capture reads the waveform",
            "verified_on_bench": "test",
        },
    },
    {
        "id": "setup.restore",
        "header": "SETUp:RESTore",
        "page": "test",
        "group": "Save and Recall",
        "description": "A test form: sends a saved learn string back as it is.",
        "pattern": "SETUp:RESTore",
        "set": {
            "wire": "SETUP:RESTORE",
            "effect": "CONFIGURE",
            "raw": True,
            "args": [{"name": "text", "type": "string", "max_len": 65536}],
            "internal": "scope_setup_restore sends a checked learn string",
        },
    },
    {
        "id": "slow.reading",
        "header": "SLOW:READing?",
        "page": "test",
        "group": "Measurement",
        "description": "A test form: a reading with the default read deadline.",
        "pattern": "SLOW:READing",
        "query": {
            "wire": "SLOW:READING?",
            "effect": "PASSIVE",
            "reply": "line",
            "verified_on_bench": "test",
        },
    },
]


def answer_catalog(entries: list[dict] = ANSWER_ENTRIES, **changes: object) -> Catalog:
    """mini.json with EXTRA_ENTRIES and ``entries``, sending only verified queries."""
    data = json.loads(MINI.read_text())
    data["entries"] += EXTRA_ENTRIES + json.loads(json.dumps(entries))
    data |= {"queries_require_verification": True} | changes
    return Catalog.model_validate(data)


def scripted_bench(
    make_bench, script: dict, catalog: Catalog | None = None
) -> tuple[Bench, ScriptedDevice, FakeClock]:
    """A bench on ``catalog`` (by default ``answer_catalog()``) whose worker drives a
    real UsbtmcTransport over a SimKernelPort around a ScriptedDevice, all on one
    fake clock."""
    clock = FakeClock()
    device = ScriptedDevice(script, clock=clock.monotonic)
    transport = UsbtmcTransport(
        lambda: SimKernelPort(device, clock=clock.monotonic, sleep=clock.sleep),
        StbMode.NONE,
        usb_path="1-8.4",
        node="/dev/usbtmc1",
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    bench = make_bench(
        catalog=catalog or answer_catalog(), clock=clock, transport=transport
    )
    return bench, device, clock


def capture(ctx) -> bytes:
    return ctx.request("image.capture", {"value": "START"})


async def outcome(bench: Bench, sequence, **options) -> str:
    """How a call ended: "returned", or its error's type and message. The tests the
    safety mutants run (tools/safety_mutants.py) assert first on what was sent, so
    a broken gate fails them at that assertion, not on what the gate let through."""
    try:
        await bench.run(sequence, **options)
    except Exception as e:  # noqa: BLE001 - the test asserts on it
        return f"{type(e).__name__}: {e}"
    return "returned"


async def test_request_reads_binary_reply(make_bench):
    """HARDCopy START answers with a PNG, here in two transfers: request returns
    every byte up to the end of the message, without its one trailing LF."""
    reply = PNG + b"\n"
    bench, device, _ = scripted_bench(
        make_bench,
        {b"HARDCOPY START\n": [(reply[:100], False), (reply[100:], True)]},
    )
    assert await bench.run(capture) == PNG
    assert device.received == [b"HARDCOPY START\n"]
    [command] = bench.commands()
    assert command["command"] == "HARDCOPY START"
    assert command["reply"] == PNG.decode("latin-1") + "\n"
    assert command["errors"] == []


async def test_query_bytes_returns_block_payload(make_bench):
    bench, device, _ = scripted_bench(
        make_bench, {b"CURVE?\n": [(b"#3005abcde\n", True)]}
    )
    assert await bench.run(lambda ctx: ctx.query_bytes("curve"), writes=False) == (
        b"abcde"
    )
    assert device.received == [b"CURVE?\n"]


async def test_query_bytes_returns_a_binary_reply_without_its_lf(make_bench):
    """WAVFrm? answers with its preamble and then a block: every byte comes back but
    the one LF that ends the message, even when the payload ends in LFs too."""
    body = b'1;8;BIN;RI;MSB;"Ch1, DC coupling";#14ab\n\n'
    bench, _, _ = scripted_bench(make_bench, {b"WAVFRM?\n": [(body + b"\n", True)]})
    assert await bench.run(lambda ctx: ctx.query_bytes("waveform"), writes=False) == (
        body
    )


async def test_a_request_answered_by_a_line_or_a_block(make_bench):
    """A request returns its reply as query_bytes does: a line without its LF, a
    block's payload."""
    for reply, wire, got in (
        ("line", b"PNG\n", b"PNG"),
        ("block", b"#14ab\n\n", b"ab\n\n"),
    ):
        entries = json.loads(json.dumps(ANSWER_ENTRIES))
        [image] = [e for e in entries if e["id"] == "image.capture"]
        image["set"]["reply"] = reply
        script = {b"HARDCOPY START\n": [(wire, True)]}
        bench, _, _ = scripted_bench(make_bench, script, answer_catalog(entries))
        assert await bench.run(capture) == got, reply


async def test_unverified_request_is_refused(make_bench):
    """Where the catalog sends only verified queries, a form that answers is sent
    only once the bench has verified it (here its verification is lost after the
    catalog loaded, which loading would refuse). Mutant Q's regression."""
    replies = {"HARDCOPY START": "PNG", "WAVFRM?": "#11a"}
    bench = make_bench(catalog=answer_catalog(), replies=replies)
    bench.catalog.entry("image.capture").set.verified_on_bench = None
    bench.catalog.entry("waveform").query.verified_on_bench = None
    whys = [
        await outcome(bench, capture),
        await outcome(bench, lambda ctx: ctx.query_bytes("waveform"), writes=False),
    ]
    unverified_sent = bench.transport.sent
    assert unverified_sent == []
    assert whys == [
        f"Refused: {wire} isn't verified on the bench, and mini's catalog sends only"
        " verified queries and forms that answer"
        for wire in ("HARDCOPY", "WAVFRM?")
    ]


async def test_a_blank_bench_record_is_unverified(make_bench):
    """A record left blank (which loading refuses: here blanked after the catalog
    loaded) doesn't verify a form: query, query_bytes, request and direct each
    refuse, with nothing sent (fix round 1)."""
    bench = make_bench(catalog=answer_catalog())
    catalog = bench.catalog
    catalog.entry("image.capture").set.verified_on_bench = "   "
    catalog.entry("waveform").query.verified_on_bench = ""
    catalog.entry("slow.reading").query.verified_on_bench = "\t"
    reading = parse(catalog, "SLOW:READ?")
    for sequence, wire in (
        (capture, "HARDCOPY"),
        (lambda ctx: ctx.query_bytes("waveform"), "WAVFRM?"),
        (lambda ctx: ctx.query("slow.reading"), "SLOW:READING?"),
        (lambda ctx: ctx.direct(reading), "SLOW:READING?"),
    ):
        with pytest.raises(Refused) as refused:
            await bench.run(sequence)
        assert refused.value.reason == (
            f"{wire} isn't verified on the bench, and mini's catalog sends only"
            " verified queries and forms that answer"
        )
    assert bench.transport.sent == []


async def test_request_refuses_an_energizing_form(make_bench):
    """A request isn't the caller's write, so request refuses a form that energizes
    (which loading refuses too: here one became ENERGIZE after the catalog loaded)."""
    bench = make_bench(catalog=answer_catalog())
    bench.catalog.entry("image.capture").set.effect = Effect.ENERGIZE
    with pytest.raises(Refused, match="HARDCOPY is ENERGIZE: request sends only"):
        await bench.run(capture)
    assert bench.transport.sent == []


async def test_finished_gets_the_items_label_and_its_stimulus(make_bench):
    """``admit`` and ``finished`` get the item's own label, and ``finished``, on the
    worker's wall clock, the moment just before its last counted write was sent,
    whether or not it committed; None for an item that wrote nothing (Plan 2's arm
    watch)."""
    clock = FakeClock()
    bench = make_bench(clock=clock)

    def configure(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        clock.now += 5.0
        ctx.query("source.voltage")

    def output_on(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        clock.now += 2.0
        ctx.send("output.state", {"state": True})

    await bench.run(configure, label="supply_configure")
    configured = clock.wall() - 5.0
    await bench.run(lambda ctx: ctx.query("source.voltage"), label="supply_status")
    await bench.run(output_on, label="supply_output_on")
    assert bench.stimuli == [
        ("supply_configure", configured),
        ("supply_status", None),
        ("supply_output_on", clock.wall()),
    ]
    assert bench.admitted == ["supply_configure", "supply_status", "supply_output_on"]


async def test_request_is_not_a_write(make_bench):
    """A screen image changes no setting: an item that only sends a request leaves no
    automatic lease, as an item that only queries doesn't."""
    reply = PNG + b"\n"
    bench, _, _ = scripted_bench(make_bench, {b"HARDCOPY START\n": [(reply, True)]})
    assert await bench.run(capture) == PNG
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", False)]


async def test_raw_form_is_sent_verbatim_as_a_write(make_bench):
    """A learn string goes out as it is, quotes and semicolons included, and it is
    a write: it changes the settings."""
    bench = make_bench(catalog=answer_catalog())
    await bench.run(lambda ctx: ctx.send("setup.restore", {"text": LEARN}))
    assert bench.transport.sent == [LEARN]
    assert [c[0] for c in bench.transport.calls] == ["send"]  # nothing read
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", True)]


@pytest.mark.parametrize(
    "text", ["*RST\n", "*RST\n:ACQ:STATE 0", "*RST\r", ':CH1:LAB "\x7f"', "*RST é", ""]
)
async def test_raw_form_refuses_control_characters(make_bench, text):
    """A learn string with an LF, a control character or a byte above 0x7E (or none
    at all) is refused before any I/O."""
    bench = make_bench(catalog=answer_catalog())
    with pytest.raises(Refused, match="printable ASCII|the text is empty"):
        await bench.run(lambda ctx: ctx.send("setup.restore", {"text": text}))
    assert bench.transport.sent == []


@pytest.mark.parametrize("text", ["*RST;*IDN?", ':CH1:LAB "a";SET?'])
async def test_raw_form_refuses_a_query(make_bench, text):
    """A learn string holding a query (a '?' outside quotes) is refused before any
    I/O: its reply would go unread, and an *IDN? there unobserved (fix round 1)."""
    bench = make_bench(catalog=answer_catalog())
    with pytest.raises(Refused, match="can't hold a query"):
        await bench.run(lambda ctx: ctx.send("setup.restore", {"text": text}))
    assert bench.transport.sent == []


async def test_send_refuses_a_request_form(make_bench):
    """send never sends a form that answers, whose reply would be left unread: only
    request does, and reads it. Mutant S's regression."""
    bench = make_bench(catalog=answer_catalog())
    why = await outcome(
        bench, lambda ctx: ctx.send("image.capture", {"value": "START"})
    )
    request_sent = bench.transport.sent
    assert request_sent == []
    assert (
        why == "Refused: HARDCOPY answers: send it with request, which reads the reply"
    )


async def test_request_and_query_bytes_take_only_their_own_forms(make_bench):
    """request sends only a set form that answers; query_bytes only a query answered
    by a block or bare bytes (a line goes through query). Each refuses another
    before any I/O."""
    bench = make_bench(catalog=answer_catalog())
    cases = [
        (lambda ctx: ctx.request("source.voltage", {"volts": 1}), "doesn't answer"),
        (lambda ctx: ctx.request("setup.restore", {"text": "*RST"}), "doesn't answer"),
        (lambda ctx: ctx.query_bytes("slow.reading"), "a line: read it with query"),
    ]
    for sequence, reason in cases:
        with pytest.raises(Refused, match=reason):
            await bench.run(sequence)
    assert bench.transport.sent == []


async def test_query_bytes_and_request_refuse_the_identity_entry(make_bench):
    """Every *IDN? reply goes through query, where the driver observes it: neither
    byte path sends the identity entry, even if a catalog gave it a binary reply or
    a set form that answers. Mutant B's regression."""
    entries = json.loads(json.dumps(ANSWER_ENTRIES))
    [idn] = [e for e in entries if e["id"] == IDN_ENTRY]
    idn["query"]["reply"] = "binary"
    idn["set"] = {
        "wire": "*IDN",
        "effect": "PASSIVE",
        "reply": "binary",
        "internal": "a test: an identity that answers a set form",
        "verified_on_bench": "test",
    }
    # Replies, so a byte path that did send the identity entry would get one.
    replies = {"*IDN?": "Fake,Mini,1234567,1.0", "*IDN": "Fake,Mini,1234567,1.0"}
    identity_sent, whys = [], []
    for catalog in (answer_catalog(entries), answer_catalog()):
        bench = make_bench(catalog=catalog, replies=replies)
        for sequence in (
            lambda ctx: ctx.query_bytes(IDN_ENTRY),
            lambda ctx: ctx.request(IDN_ENTRY),
        ):
            whys.append(await outcome(bench, sequence, writes=False))
        identity_sent += bench.transport.sent
    assert identity_sent == []  # mutant B's catch
    refused = (
        "Refused: common.idn is read only with query, where the driver observes"
        " every identity reply"
    )
    assert whys == [refused] * 4


def timed_read(timing: dict, **options):
    """A sequence that reads slow.reading and records how long it waited, and how
    far past the sequence's deadline it ended, even when the read fails."""

    def sequence(ctx) -> str:
        start = ctx.clock()
        try:
            return ctx.query("slow.reading", **options)
        finally:
            timing["waited"] = ctx.clock() - start
            timing["past_deadline"] = ctx.clock() - ctx.deadline

    return sequence


async def test_query_deadline_override_bounds_the_read(make_bench):
    """A reply 5 s away: the form's own 2 s read gives up at 2 s, and a 30 s override
    waits for it; a reply 20 s away, in a 10 s sequence, isn't waited for past the
    sequence's deadline (give or take the kernel's 100 ms minimum timeout)."""
    five_s = {b"SLOW:READING?\n": [(b"42\n", True, 5.0)]}
    timing: dict = {}
    bench, _, _ = scripted_bench(make_bench, five_s)
    with pytest.raises(AmbiguousIO, match="SLOW:READING\\?"):
        await bench.run(timed_read(timing), writes=False)
    assert 2.0 <= timing["waited"] <= 2.1

    bench, _, _ = scripted_bench(make_bench, five_s)
    assert await bench.run(timed_read(timing, deadline_s=30.0), writes=False) == "42"
    assert 5.0 <= timing["waited"] <= 5.1

    twenty_s = {b"SLOW:READING?\n": [(b"42\n", True, 20.0)]}
    bench, _, _ = scripted_bench(make_bench, twenty_s)
    with pytest.raises(AmbiguousIO, match="SLOW:READING\\?"):
        await bench.run(
            timed_read(timing, deadline_s=30.0), writes=False, deadline_s=10.0
        )
    assert 9.9 <= timing["waited"] and timing["past_deadline"] <= 0.1


async def test_byte_reads_take_a_deadline_override(make_bench):
    """query_bytes and request take the same override: here a reply 15 s away, past
    each form's own deadline (10 s for the image, so 20 s here)."""
    reply = PNG + b"\n"
    bench, _, _ = scripted_bench(
        make_bench, {b"HARDCOPY START\n": [(reply, True, 15.0)]}
    )
    image = await bench.run(
        lambda ctx: ctx.request("image.capture", {"value": "START"}, deadline_s=20.0)
    )
    assert image == PNG
    bench, _, _ = scripted_bench(make_bench, {b"CURVE?\n": [(b"#11a", True, 15.0)]})
    curve = await bench.run(
        lambda ctx: ctx.query_bytes("curve", deadline_s=20.0), writes=False
    )
    assert curve == b"a"


@pytest.mark.parametrize("bad", [0, -1.0, math.nan, math.inf, True, "30"])
async def test_a_deadline_override_is_a_positive_number(make_bench, bad):
    bench = make_bench(catalog=answer_catalog())
    for sequence in (
        lambda ctx: ctx.query("slow.reading", deadline_s=bad),
        lambda ctx: ctx.query_bytes("curve", deadline_s=bad),
        lambda ctx: ctx.request("image.capture", {"value": "START"}, deadline_s=bad),
    ):
        with pytest.raises(ValueError, match="deadline_s is a positive number"):
            await bench.run(sequence)
    assert bench.transport.sent == []


async def test_prompt_set_form_is_an_ordinary_set(make_bench):
    """A set form answered by the meter's prompt isn't a request (agreed with the
    meter's plan): it loads without internal or verification, command_set may send
    it, and send sends it and reads nothing (the prompt is the serial transport's)."""
    entries = ANSWER_ENTRIES + [
        {
            "id": "meter.range",
            "header": "RANGE",
            "page": "test",
            "group": "Measurement",
            "description": "A test form: a meter set command answered by its prompt.",
            "pattern": "RANGe",
            "set": {
                "wire": "RANGE",
                "effect": "CONFIGURE",
                "reply": "prompt",
                "args": [{"name": "value", "type": "int", "min": 1, "max": 7}],
            },
        }
    ]
    catalog = answer_catalog(entries)
    form = catalog.entry("meter.range").set
    assert form.internal is None and form.verified_on_bench is None
    check_form("command_set", catalog, parse(catalog, "RANG 3"))  # not refused
    bench = make_bench(catalog=catalog)
    await bench.run(lambda ctx: ctx.send("meter.range", {"value": 3}))
    assert bench.transport.sent == ["RANGE 3"]
    assert [c[0] for c in bench.transport.calls] == ["send"]  # nothing read
    assert bench.calls_to("finished") == [("finished", TOKEN_A, "supply", True)]


async def test_direct_refuses_request_and_raw_forms(make_bench):
    """ctx.direct never sends a form that answers or a raw form, even one that lost
    its internal mark after the catalog loaded (which loading would refuse): a raw
    form would send the typed text as it is."""
    bench = make_bench(catalog=answer_catalog())
    catalog = bench.catalog
    for text, entry_id in (
        ("HARDCOPY START", "image.capture"),
        ('SETUP:RESTORE "OUTPUT ON"', "setup.restore"),
    ):
        parsed = parse(catalog, text)
        form = catalog.entry(entry_id).set
        with pytest.raises(Refused) as refused:
            await bench.run(lambda ctx, p=parsed: ctx.direct(p))
        assert refused.value.reason == form.internal  # its own reason, first
        form.internal = None
        with pytest.raises(Refused, match="only the driver's own sequences send it"):
            await bench.run(lambda ctx, p=parsed: ctx.direct(p))
    assert bench.transport.sent == []


# How a request's read is bounded (fix round 1)

FLOOR_S = MIN_TIMEOUT_MS / 1000  # the kernel's shortest timeout: every read's floor


def send_after(seen: dict, read):
    """A sequence that runs ``read``, records how its ambiguous I/O left things, then
    tries a write: after ambiguous I/O nothing more may be sent on the descriptor."""

    def sequence(ctx) -> None:
        try:
            seen["value"] = read(ctx)
        except AmbiguousIO as e:
            seen["ambiguous"] = str(e)
            seen["poisoned"] = ctx.transport.poisoned
            seen["past_deadline"] = ctx.clock() - ctx.deadline
        try:
            ctx.send("source.voltage", {"volts": 1})
        except TransportError as e:
            seen["send"] = str(e)

    return sequence


async def test_a_read_ends_by_the_sequences_deadline_give_or_take_the_floor(
    make_bench,
):
    """Ruled (the transport is unchanged): an override never stretches a read past
    the sequence's deadline, except by the kernel's 100 ms minimum timeout, the floor
    every read has, the 2230's included. A reply that begins 50 ms before a 10 s
    sequence's deadline and ends 30 ms after it is read whole; one whose end comes
    later is ambiguous: the transport is poisoned and nothing more is sent."""
    begins = (b"4", False, 10.0 - 0.05)
    timing: dict = {}
    script = {b"SLOW:READING?\n": [begins, (b"2\n", True, 10.0 + 0.03)]}
    bench, _, _ = scripted_bench(make_bench, script)
    read = timed_read(timing, deadline_s=30.0)
    assert await bench.run(read, writes=False, deadline_s=10.0) == "42"
    assert 0 < timing["past_deadline"] <= FLOOR_S

    seen: dict = {}
    script = {b"SLOW:READING?\n": [begins, (b"2\n", True, 10.0 + 0.2)]}
    bench, device, _ = scripted_bench(make_bench, script)
    read_late = lambda ctx: ctx.query("slow.reading", deadline_s=30.0)
    await bench.run(send_after(seen, read_late), deadline_s=10.0)
    assert "the reply didn't come in time" in seen["ambiguous"]
    assert seen["poisoned"] is True
    assert 0 < seen["past_deadline"] <= FLOOR_S
    assert "needs recovery after ambiguous I/O" in seen["send"]
    assert device.received == [b"SLOW:READING?\n"]


def capture_catalog(**changes: object) -> Catalog:
    """answer_catalog with ``changes`` to image.capture's form."""
    entries = json.loads(json.dumps(ANSWER_ENTRIES))
    [image] = [e for e in entries if e["id"] == "image.capture"]
    image["set"] |= changes
    return answer_catalog(entries)


async def test_a_request_is_read_within_its_forms_byte_cap(make_bench):
    """image.capture capped at 64 bytes: a reply of exactly 64 is read; one byte
    over, read to its end, is refused as over the cap with nothing left unread, so
    the descriptor stays usable; more than that is cut off at the cap, ambiguous,
    and nothing more is sent. (With the default 65,536-byte cap, all three would
    be read.)"""
    catalog = capture_catalog(max_bytes=64)
    bench, _, _ = scripted_bench(
        make_bench, {b"HARDCOPY START\n": [(PNG[:63] + b"\n", True)]}, catalog
    )
    assert await bench.run(capture) == PNG[:63]

    bench, device, _ = scripted_bench(
        make_bench, {b"HARDCOPY START\n": [(PNG[:64] + b"\n", True)]}, catalog
    )
    with pytest.raises(ContractViolation, match="65 bytes is over its 64-byte cap"):
        await bench.run(capture)
    assert bench.transport.poisoned is False
    assert device.received == [b"HARDCOPY START\n"]

    seen: dict = {}
    over = {b"HARDCOPY START\n": [(PNG + b"\n", True)]}
    bench, device, _ = scripted_bench(make_bench, over, catalog)
    await bench.run(send_after(seen, capture))
    assert "over 64 bytes with no end of message" in seen["ambiguous"]
    assert seen["poisoned"] is True
    assert "needs recovery after ambiguous I/O" in seen["send"]
    assert device.received == [b"HARDCOPY START\n"]


async def test_a_request_waits_its_forms_own_deadline(make_bench):
    """image.capture's form allows 10 s: with no override, a reply 5 s away (past
    the 2 s a form gets by default) is read."""
    timing: dict = {}

    def timed_capture(ctx) -> bytes:
        start = ctx.clock()
        try:
            return capture(ctx)
        finally:
            timing["waited"] = ctx.clock() - start

    reply = {b"HARDCOPY START\n": [(PNG + b"\n", True, 5.0)]}
    bench, _, _ = scripted_bench(make_bench, reply)
    assert await bench.run(timed_capture) == PNG
    assert 5.0 <= timing["waited"] <= 5.1


@pytest.mark.parametrize(
    "transfers",
    [
        [(PNG + b"\n", True, 15.0)],  # after the form's 10 s
        [(PNG[:100], False)],  # stops partway, with no end of message
        [(b"", True)],  # a zero-length transfer
    ],
    ids=["timed-out", "partway", "zero-length"],
)
async def test_after_a_failed_request_read_nothing_more_is_sent(make_bench, transfers):
    """A request whose read times out, stops partway or comes back empty leaves
    the transport poisoned: the next send in the sequence is refused, unsent."""
    seen: dict = {}
    bench, device, _ = scripted_bench(make_bench, {b"HARDCOPY START\n": transfers})
    await bench.run(send_after(seen, capture))
    assert "value" not in seen and seen["poisoned"] is True
    assert "needs recovery after ambiguous I/O" in seen["send"]
    assert device.received == [b"HARDCOPY START\n"]


@pytest.mark.parametrize("failure", ["refused", "late", "ambiguous", "gone"])
async def test_report_only_the_settings_sent_before_failure(make_bench, failure):
    clock = FakeClock()
    bench = make_bench(clock=clock)
    if failure == "ambiguous":
        bench.transport.fail_next(
            "VOLTAGE 5", AmbiguousIO("write", "VOLTAGE 5", "EPIPE")
        )
    if failure == "gone":  # it may have arrived first
        bench.transport.fail_next("VOLTAGE 5", DeviceGone("ENODEV"))
        never_left = DeviceGone("ENODEV")
        never_left.write_not_started = True
        bench.transport.fail_next("VOLTAGE 6", never_left)

    def fn(ctx):
        with ctx.report_writes_on_error():
            with ctx.framing():
                ctx.send("source.voltage", {"volts": 1})
            ctx.send("source.voltage", {"volts": 2})
            ctx.direct(parse(bench.catalog, "VOLT 3"))
            if failure == "late":
                clock.now += 31
            if failure == "refused":
                raise ToolError("refused")
            try:
                ctx.send("source.voltage", {"volts": 5})
            except DeviceGone:
                with suppress(DeviceGone), ctx.cleanup():
                    ctx.send("source.voltage", {"volts": 6})
                raise

    error = {"refused": ToolError, "late": DeadlineExceeded, "ambiguous": AmbiguousIO}
    with pytest.raises(error.get(failure, DeviceGone)) as caught:
        await bench.run(fn, deadline_s=30)
    assert "nothing was sent" not in str(caught.value)
    notes = caught.value.__notes__
    assert "Settings sent before the failure: VOLTAGE 2, VOLTAGE 3" in notes
    uncertain = failure in ("ambiguous", "gone")
    assert ("Delivery uncertain: VOLTAGE 5" in notes) == uncertain
    audited = [command["command"] for command in bench.commands()]
    assert ("VOLTAGE 5" in audited) == uncertain
    if failure == "gone":  # the report names the one that was lost
        assert caught.value.fault.command == "VOLTAGE 5" and "VOLTAGE 6" not in audited


# A serial meter's link: every line answered with a prompt (the serial transport,
# over a scripted port), and a catalog that verifies queries per profile. A fake
# driver serves two models of one family on two profiles.


@dataclass(frozen=True)
class ProfileRow(ModelRow):
    """A family's model row with the profile its catalog verifies queries by."""

    profile: str = ""


class MeterPort:
    """A SerialPort for a meter, on fake time: a line in ``lines`` gets its reply
    and prompt at once; any other line gets no answer, as a line an open panel menu
    drops. Ctrl-C gets ``=>`` unless ``ctrl_c`` is off. ``written`` keeps each
    write's bytes."""

    def __init__(self, clock: FakeClock, lines: dict[str, str], *, ctrl_c=True):
        self.clock = clock
        self.lines = lines
        self.ctrl_c = ctrl_c
        self.timeout: float | None = 0
        self.write_timeout: float | None = 0
        self.written: list[bytes] = []
        self._out = bytearray()

    @property
    def in_waiting(self) -> int:
        return len(self._out)

    def write(self, data: bytes) -> int:
        data = bytes(data)
        self.written.append(data)
        if data == b"\x03":
            if self.ctrl_c:
                self._out += b"=>\r\n"
        elif (reply := self.lines.get(data.decode().removesuffix("\r\n"))) is not None:
            self._out += reply.encode()
        return len(data)

    def read(self, size: int) -> bytes:
        if not self._out:
            self.clock.sleep(self.timeout or 0)
            return b""
        data = bytes(self._out[:size])
        del self._out[:size]
        return data

    def reset_input_buffer(self) -> None:
        self._out.clear()

    def close(self) -> None:
        pass

    def lines_sent(self) -> list[str]:
        return [data.decode().removesuffix("\r\n") for data in self.written]


METER_LINE = LineSettings(
    baud=9600,
    data_bits=8,
    parity="none",
    stop_bits=1,
    flow_control="none",
    framing=LineFraming(),
)
METER_LINES = {
    "VDC": "=>\r\n",
    "RANGE 1": "=>\r\n",
    "RANGE 5": "!>\r\n",  # out of range on this input: an execution error
    "FUNC?": "VDC\r\n=>\r\n",
    "RANGE1?": "1\r\n=>\r\n",
    "RANGE2?": "2\r\n=>\r\n",
    "COMP?": "!>\r\n",
}
EVERY_PROFILE = {"a": {"*IDN?": "test"}, "b": {"*IDN?": "test"}}


def _meter_entry(id: str, pattern: str, **forms) -> dict:
    return {
        "id": id,
        "header": pattern,
        "page": "test",
        "group": "Meter",
        "description": f"A test meter's {id}.",
        "pattern": pattern,
        **forms,
    }


def meter_catalog() -> Catalog:
    """A meter's catalog: every form answered by a prompt; RANGE{n}? verified as
    RANGE1? on both profiles and RANGE2? on profile a only; COMP? verified nowhere."""
    prompt = {"reply": "prompt", "deadline_s": 0.5}
    query = {"effect": "PASSIVE"} | prompt
    entries = [
        _meter_entry(
            IDN_ENTRY,
            "*IDN",
            query={"wire": "*IDN?", "verified_by_profile": EVERY_PROFILE} | query,
        ),
        _meter_entry(
            "function.vdc", "VDC", set={"wire": "VDC", "effect": "CONFIGURE"} | prompt
        ),
        _meter_entry(
            "range",
            "RANGE",
            set={
                "wire": "RANGE",
                "effect": "CONFIGURE",
                "args": [{"name": "code", "type": "int", "min": 1, "max": 7}],
            }
            | prompt,
        ),
        _meter_entry(
            "function",
            "FUNC",
            query={"wire": "FUNC?", "verified_on_bench": "test"} | query,
        ),
        _meter_entry(
            "range.reading",
            "RANGE<n>",
            infixes={"n": (1, 2)},
            query={
                "wire": "RANGE{n}?",
                "verified_by_profile": {
                    "a": {"RANGE1?": "test", "RANGE2?": "test"},
                    "b": {"RANGE1?": "test"},
                },
            }
            | query,
        ),
        _meter_entry(
            "compare",
            "COMP",
            query={"wire": "COMP?", "verified_by_profile": {"a": {}, "b": {}}} | query,
        ),
    ]
    return Catalog.model_validate(
        {
            "model": "meter",
            "dialect": "scpi",
            "queries_require_verification": True,
            "entries": entries,
        }
    )


class MeterDriver(FakeDriver):
    """FakeDriver for two models of one meter family, METER on profile a and
    METER45 on profile b. ``identify`` runs its hook, if any, then reads *IDN?.
    The direct tools' hooks read and refuse nothing."""

    output_bearing = False
    models = (
        ProfileRow("FAKE", "METER", None, True, frozenset({"1.0"}), profile="a"),
        ProfileRow("FAKE", "METER45", None, True, frozenset({"1.0"}), profile="b"),
    )

    def identify(self, ctx) -> Identity:
        self.calls.append("identify")
        if "identify" in self.hooks:
            self.hooks["identify"](ctx)
        return self.check_identity(ctx.query(IDN_ENTRY))

    def check_identity(self, reply: str) -> Identity:
        maker, model, serial, firmware = (part.strip() for part in reply.split(","))
        for row in self.models:
            if (maker, model, serial) == (row.idn_maker, row.idn_model, self.serial):
                return Identity(row, serial, firmware)
        raise ToolError(f"the fake meter refuses the identity {reply!r}")

    @contextmanager
    def write_sequence(self, ctx, *, turning_off: bool = False):
        yield []

    def direct_snapshot(self, ctx, parsed) -> dict:
        return {}

    def live_predicates(self, ctx, parsed) -> dict:
        return {}

    def check_limits(self, ctx, parsed) -> None:
        pass

    def before_direct(self, ctx, parsed) -> None:
        pass

    def around_direct(self, ctx, parsed):
        return nullcontext()


class SpiedSerial(SerialTransport):
    """The serial transport, recording each send's, receive's and clear's deadline."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.deadlines: list[tuple[str, float]] = []

    def send(self, command: str, deadline: float) -> None:
        self.deadlines.append(("send", deadline))
        super().send(command, deadline)

    def clear(self, deadline: float) -> None:
        self.deadlines.append(("clear", deadline))
        super().clear(deadline)

    def receive(self, contract, deadline: float) -> bytes:
        self.deadlines.append(("receive", deadline))
        return super().receive(contract, deadline)


def meter_bench(
    make_bench,
    *,
    model: str = "METER",
    ctrl_c: bool = True,
    catalog: Catalog | None = None,
    framing: LineFraming | None = None,
) -> tuple[Bench, MeterPort, FakeClock]:
    """A bench whose worker drives the serial transport over a MeterPort, on one
    fake clock, with a MeterDriver answering as ``model``, framed by ``framing``
    (the meter's own by default)."""
    clock = FakeClock()
    lines = METER_LINES | {"*IDN?": f"FAKE, {model}, 1234567, 1.0\r\n=>\r\n"}
    port = MeterPort(clock, lines, ctrl_c=ctrl_c)
    settings = METER_LINE if framing is None else replace(METER_LINE, framing=framing)
    transport = SpiedSerial(
        lambda: port, settings, clock=clock.monotonic, sleep=clock.sleep
    )
    bench = make_bench(
        catalog=catalog or meter_catalog(),
        clock=clock,
        transport=transport,
        driver=MeterDriver(),
    )
    return bench, port, clock


def direct_sequence(bench: Bench, command: str):
    """command_set's or command_query's own sequence for ``command``."""
    parsed = parse(bench.catalog, command)
    sent = render(parsed.form, parsed.args)
    if parsed.kind == "query":
        return _query_sequence(bench.driver, "supply", parsed, sent)
    return _set_sequence(bench.driver, "supply", parsed, sent, live=False)


async def test_a_set_reads_its_prompt(make_bench):
    """A set on a prompting link, typed or direct, reads its prompt before the
    next line: one line deadline bounds its send and its read, and it counts as
    the caller's write once the meter carried it out (``=>``)."""
    bench, port, clock = meter_bench(make_bench)
    transport = bench.transport
    await bench.run(lambda ctx: None, writes=False)  # opened and identified
    transport.deadlines.clear()

    def typed(ctx):
        started = clock.now
        ctx.send("function.vdc")
        return started

    started = await bench.run(typed)
    assert [kind for kind, _ in transport.deadlines] == ["send", "receive"]
    [(_, sent_by), (_, read_by)] = transport.deadlines
    assert sent_by == read_by == started + 0.5  # the form's, not the sequence's
    result = await bench.run(direct_sequence(bench, "VDC"))
    assert result.sent == "VDC" and result.reply is None
    assert port.lines_sent()[-2:] == ["VDC", "VDC"]
    # Each prompt was read: none was left to be found before the next line.
    assert transport.take_unsolicited() == []
    vdc = [c for c in bench.commands() if c["command"] == "VDC"]
    assert [(c["reply"], c["errors"]) for c in vdc] == [("", []), ("", [])]
    assert bench.calls_to("finished")[-2:] == [
        ("finished", TOKEN_A, "supply", True),
        ("finished", TOKEN_A, "supply", True),
    ]


async def test_an_instrument_refusal_leaves_the_link_usable_and_counts_no_write(
    make_bench,
):
    """A line the meter refuses (``!>``) wasn't carried out: a typed or direct set
    gets a plain refusal, nothing counts as written, and the connection stays
    usable and identified, so the next line goes out on it."""
    bench, port, _ = meter_bench(make_bench)
    with pytest.raises(Refused, match=r"supply refused 'RANGE 5' \(!>, execution"):
        await bench.run(lambda ctx: ctx.send("range", {"code": 5}))
    with pytest.raises(ToolError, match=r"by supply \(!>, execution") as refused:
        await bench.run(direct_sequence(bench, "RANGE 5"))
    assert "the link is still usable" in refused.value.next_step
    assert [c[3] for c in bench.calls_to("finished")] == [False, False]
    worker = bench.worker
    assert worker.state.health is Health.OK and not bench.transport.poisoned
    assert worker._identified and bench.driver.recovered == []
    await bench.run(lambda ctx: ctx.send("range", {"code": 1}))
    assert port.lines_sent() == ["\x03", "*IDN?", "RANGE 5", "RANGE 5", "RANGE 1"]
    assert bench.calls_to("finished")[-1] == ("finished", TOKEN_A, "supply", True)
    [audited, _] = [c for c in bench.commands() if c["command"] == "RANGE 5"]
    assert audited["reply"] is None and "execution error" in audited["errors"][0]


async def test_a_missing_prompt_counts_as_a_possible_write(make_bench):
    """A set whose prompt never comes may have run: it counts as the caller's
    write, dated just before its send, the report names its delivery uncertain,
    and nothing more is sent before recovery clears the link."""
    bench, port, clock = meter_bench(make_bench)
    await bench.run(lambda ctx: None, writes=False)
    sent_at: list[float] = []

    def lost(ctx):
        with ctx.report_writes_on_error():
            ctx.send("range", {"code": 1})
            sent_at.append(clock.wall())
            ctx.send("range", {"code": 3})  # the meter never answers this line

    with pytest.raises(AmbiguousIO) as caught:
        await bench.run(lost)
    assert "Settings sent before the failure: RANGE 1" in caught.value.__notes__
    assert "Delivery uncertain: RANGE 3" in caught.value.__notes__
    assert bench.calls_to("finished")[-1] == ("finished", TOKEN_A, "supply", True)
    assert bench.stimuli[-1] == ("test call", sent_at[0])
    # Recovery's Ctrl-C is the next thing sent, and it brought the link back.
    assert port.lines_sent()[-3:] == ["RANGE 1", "RANGE 3", "\x03"]
    assert bench.worker.state.health is Health.OK


async def test_a_driver_detected_bad_reply_poisons_the_serial_link(make_bench):
    """ctx.poison on a reply the driver can't make sense of poisons the serial
    link itself: nothing more goes out on it until recovery's Ctrl-C."""
    bench, port, _ = meter_bench(make_bench)
    seen = {}

    def garbled(ctx):
        ctx.query("function")
        try:
            ctx.poison("FUNC? read a function this driver doesn't know")
        finally:
            seen["poisoned"] = bench.transport.poisoned
            with pytest.raises(TransportError, match="needs recovery"):
                bench.transport.send("VDC", ctx.deadline)

    with pytest.raises(AmbiguousIO, match="doesn't know"):
        await bench.run(garbled)
    assert seen["poisoned"] is True
    assert port.lines_sent() == ["\x03", "*IDN?", "FUNC?", "\x03"]


async def test_clear_is_audited_even_when_it_fails(make_bench):
    """ctx.clear sends the transport's own clear within its budget and audits it
    under the transport's name for it: answered, or unanswered and raised. A
    transport that doesn't describe a clear refuses it, with nothing sent."""
    bench, port, clock = meter_bench(make_bench)
    await bench.run(lambda ctx: None, writes=False)
    budgets = []

    def clear(ctx):
        budgets.append(clock.now + bench.transport.clear_budget_s)
        mark = len(bench.transport.deadlines)
        try:
            ctx.clear()
        finally:
            budgets.append(bench.transport.deadlines[mark])

    await bench.run(clear, writes=False)
    port.ctrl_c = False
    with pytest.raises(AmbiguousIO, match="no => by the deadline"):
        await bench.run(clear, writes=False)
    # Each clear went out bounded by its budget from when it began.
    assert budgets[1::2] == [("clear", by) for by in budgets[::2]]
    cleared = [c for c in bench.commands() if c["command"] == "<clear byte 0x03>"]
    assert [c["errors"] for c in cleared[1:3]] == [
        [],
        ["AmbiguousIO: ambiguous read of '<clear byte 0x03>': no => by the deadline"],
    ]
    plain = make_bench()
    with pytest.raises(Refused, match="doesn't describe a clear"):
        await plain.run(lambda ctx: ctx.clear(), writes=False)
    assert [call for call in plain.transport.calls if call[0] == "clear"] == []


async def test_the_opening_clear_is_audited_from_the_open_path(make_bench):
    """The Ctrl-C the serial transport's open sends first is audited as the
    worker's own command, before *IDN?, answered or not, and the worker sends no
    second one for it."""
    bench, port, _ = meter_bench(make_bench)
    await bench.run(lambda ctx: ctx.query("function"), writes=False)
    first, second = bench.commands()[:2]
    assert (first["command"], first["errors"], first["session_id"]) == (
        "<clear byte 0x03>",
        [],
        None,
    )
    assert second["command"] == "*IDN?"
    silent, port, _ = meter_bench(make_bench, ctrl_c=False)
    with pytest.raises(TransportError, match="It's switched off or unplugged"):
        await silent.run(lambda ctx: ctx.query("function"), writes=False)
    assert port.lines_sent() == ["\x03"]
    [audited] = silent.commands()
    assert audited["command"] == "<clear byte 0x03>"
    assert audited["errors"] == [f"TransportError: {NO_ANSWER}"]


async def test_only_the_clear_goes_out_before_identity(make_bench):
    """Before *IDN? matches, a set is refused unsent and the transport's clear is
    the one thing that may go out: the open's Ctrl-C, and the driver's own."""
    bench, port, _ = meter_bench(make_bench)
    refusals = []

    def before_identity(ctx):
        with pytest.raises(Refused, match="identity hasn't been checked") as refused:
            ctx.send("function.vdc")
        refusals.append(refused.value)
        ctx.clear()

    bench.driver.hooks["identify"] = before_identity
    await bench.run(lambda ctx: ctx.send("function.vdc"))
    assert len(refusals) == 1
    assert port.lines_sent() == ["\x03", "\x03", "*IDN?", "VDC"]


async def test_invalidated_identity_refuses_writes_until_it_matches_again(make_bench):
    """Once a driver marks the connection's identity stale (a meter's power-on
    bit), the remembered snapshot goes and no set goes out until *IDN? matches
    again through the worker's identity check: in the same item, or at the next.
    (A call that may reopen, route none: an approved call never writes again in
    that item, test_an_approved_call_never_writes_across_a_stale_identity.)"""
    bench, port, _ = meter_bench(make_bench)
    await bench.run(lambda ctx: None, writes=False)
    worker = bench.worker
    worker.state.snapshot = {"function": "VDC"}
    outcomes = []

    def power_cycled(ctx):
        ctx.identity_stale("the meter was power-cycled")
        outcomes.append((worker.state.snapshot, worker.state.identity))
        with pytest.raises(Refused, match="identity hasn't been checked"):
            ctx.send("function.vdc")
        ctx.query(IDN_ENTRY)
        ctx.send("function.vdc")
        ctx.identity_stale("and again")

    await bench.run(power_cycled, authority=READER)
    assert outcomes == [(None, None)]
    assert port.lines_sent()[-3:] == ["*IDN?", "*IDN?", "VDC"]
    assert not worker._identified
    await bench.run(lambda ctx: ctx.send("function.vdc"))
    assert port.lines_sent()[-2:] == ["*IDN?", "VDC"]  # identify ran again first
    port.lines["*IDN?"] = "FAKE, OTHER, 1234567, 1.0\r\n=>\r\n"

    def other_meter(ctx):
        ctx.identity_stale("power-on")
        with pytest.raises(ToolError, match="refuses the identity"):
            ctx.query(IDN_ENTRY)
        ctx.send("function.vdc")

    with pytest.raises(Refused, match="identity hasn't been checked"):
        await bench.run(other_meter, authority=READER)
    assert port.lines_sent()[-1] == "*IDN?"


async def test_report_takeover_can_record_unknown(make_bench):
    """A takeover records the remote mode the driver gives: local by default, as
    a supply's does; unknown where the panel's lock can't be read. It never
    records held. The remote mode as the item began stays readable."""
    bench = make_bench()
    worker = bench.worker

    def take(**remote):
        def fn(ctx):
            start = ctx.remote_at_start
            ctx.report_takeover("a setting changed", **remote)
            return start, worker.state.remote

        return fn

    worker.state.remote = "held"  # as a session's write left it
    assert await bench.run(take(remote="unknown"), writes=False) == ("held", "unknown")
    assert any(n.startswith(TAKEN_BACK) for n in worker.state.notices)
    assert (await bench.run(take(), writes=False))[1] == "local"
    with pytest.raises(ValueError, match="never leaves the instrument held"):
        await bench.run(take(remote="held"), writes=False)


async def test_unverified_is_judged_by_rendered_text_and_the_units_profile(
    make_bench,
):
    """Two units of one driver share one catalog, on different profiles: each
    query goes out only if its exact rendered text is verified on its own unit's
    profile, typed or direct; before a profile is known only *IDN? goes. The
    direct preflight and command_search judge it the same way."""
    catalog = meter_catalog()
    a, port_a, _ = meter_bench(make_bench, catalog=catalog)
    b, port_b, _ = meter_bench(make_bench, model="METER45", catalog=catalog)
    early = []

    def before_identity(ctx):
        with pytest.raises(Refused, match="identity hasn't been checked") as refused:
            ctx.query("range.reading", {"n": 1})
        early.append(refused.value)

    a.driver.hooks["identify"] = before_identity
    assert await a.run(lambda ctx: ctx.query("range.reading", {"n": 2})) == "2"
    assert (await a.run(direct_sequence(a, "RANGE2?"), writes=False)).reply == "2"
    assert await b.run(lambda ctx: ctx.query("range.reading", {"n": 1})) == "1"
    assert (a.worker.state.profile, b.worker.state.profile) == ("a", "b")
    for sequence in (
        lambda ctx: ctx.query("range.reading", {"n": 2}),
        direct_sequence(b, "RANGE2?"),
    ):
        with pytest.raises(Refused, match="RANGE2. isn't verified .* the b profile"):
            await b.run(sequence)
    for bench in (a, b):
        with pytest.raises(Refused, match="COMP. isn't verified"):
            await bench.run(lambda ctx: ctx.query("compare"))
    assert len(early) == 1
    assert port_a.lines_sent() == ["\x03", "*IDN?", "RANGE2?", "RANGE2?"]
    assert port_b.lines_sent() == ["\x03", "*IDN?", "RANGE1?"]
    two, one = parse(catalog, "RANGE2?"), parse(catalog, "RANGE1?")
    check_form("command_query", catalog, two, "meter", profile="a")
    check_form("command_query", catalog, one, "meter", profile="b")
    check_form("command_query", catalog, two, "meter")  # the worker judges it later
    with pytest.raises(ToolError, match="RANGE2. isn't verified .* the b profile"):
        check_form("command_query", catalog, two, "meter", profile="b")
    with pytest.raises(ToolError, match="COMP. isn't verified .* any profile"):
        check_form("command_query", catalog, parse(catalog, "COMP?"), "meter")
    entry = catalog.entry("compare")
    assert classify(catalog, entry, "query", entry.query, "a")[0] == "unverified"
    entry = catalog.entry("range.reading")
    assert classify(catalog, entry, "query", entry.query, "b")[0] == "executable"


@pytest.mark.parametrize(
    "framing",
    [LineFraming(clear_byte=None), LineFraming(prompts=())],
    ids=["no clear byte", "no prompts"],
)
def test_a_link_without_a_confirmed_clear_describes_none(framing):
    """A family with no clear byte, or no prompt to confirm one, describes no clear,
    so ctx.clear refuses it unsent."""
    clock = FakeClock()
    transport = SerialTransport(
        lambda: MeterPort(clock, {}),
        replace(METER_LINE, framing=framing),
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    assert transport.clear_text is None


async def test_ctx_clear_refuses_a_link_without_a_clear_byte(make_bench):
    bench, port, _ = meter_bench(make_bench, framing=LineFraming(clear_byte=None))
    await bench.run(lambda ctx: None, writes=False)
    with pytest.raises(Refused, match="doesn't describe a clear"):
        await bench.run(lambda ctx: ctx.clear(), writes=False)
    assert port.lines_sent() == ["*IDN?"]
    assert [c["command"] for c in bench.commands()] == ["*IDN?"]


async def test_identity_is_checked_again_after_before_write(make_bench):
    """The driver's before_write may find the identity void (a power-on bit in
    what it read): a typed or direct set is refused then, with nothing sent."""
    bench, port, _ = meter_bench(make_bench)
    await bench.run(lambda ctx: None, writes=False)
    bench.driver.hooks["before_write"] = lambda ctx, form: ctx.identity_stale("on")
    with pytest.raises(Refused, match="identity hasn't been checked"):
        await bench.run(lambda ctx: ctx.send("function.vdc"))
    with pytest.raises(Refused, match="identity hasn't been checked"):
        await bench.run(direct_sequence(bench, "VDC"))
    # The second item identified afresh first; no VDC went out in either.
    assert port.lines_sent() == ["\x03", "*IDN?", "*IDN?"]
    assert [c[3] for c in bench.calls_to("finished")[-2:]] == [False, False]


async def test_a_prompt_link_sends_only_identity_before_it_matches(make_bench):
    """On a link whose lines get prompts, nothing but *IDN? goes out before the
    identity matches, even a PASSIVE query verified on the bench; the clear may."""
    bench, port, _ = meter_bench(make_bench)

    def before_identity(ctx):
        with pytest.raises(Refused, match="identity hasn't been checked"):
            ctx.query("function")
        with pytest.raises(Refused, match="identity hasn't been checked"):
            ctx.direct(parse(bench.catalog, "FUNC?"))
        ctx.clear()

    bench.driver.hooks["identify"] = before_identity
    assert await bench.run(lambda ctx: ctx.query("function"), writes=False) == "VDC"
    assert port.lines_sent() == ["\x03", "\x03", "*IDN?", "FUNC?"]


async def test_a_refusal_keeps_the_writes_sent_before_it(make_bench):
    """A refusal the worker turns into a plain one keeps the notes it carried,
    such as the settings report_writes_on_error says were sent before it."""
    bench, _, _ = meter_bench(make_bench)

    def two(ctx):
        with ctx.report_writes_on_error():
            ctx.send("range", {"code": 1})
            ctx.send("range", {"code": 5})

    with pytest.raises(Refused, match=r"\(!>, execution") as refused:
        await bench.run(two)
    assert "Settings sent before the failure: RANGE 1" in refused.value.__notes__
    assert bench.calls_to("finished")[-1] == ("finished", TOKEN_A, "supply", True)


async def test_a_refused_opening_identity_closes_the_link_and_says_so(make_bench):
    """An *IDN? the meter refuses while the connection is identified isn't turned
    into a "link still usable" refusal: the identity check failed, the transport
    is closed, and the report says the next call opens it again."""
    bench, port, _ = meter_bench(make_bench)
    port.lines["*IDN?"] = "?>\r\n"
    with pytest.raises(InstrumentRefused) as refused:
        await bench.run(lambda ctx: ctx.query("function"), writes=False)
    shown = "\n".join([str(refused.value), *getattr(refused.value, "__notes__", [])])
    assert "still usable" not in shown
    assert "closed the transport; the next call opens it again" in shown
    assert bench.worker.state.identity is None and not bench.worker._identified
    assert bench.worker.state.health is Health.ABSENT
    assert port.lines_sent() == ["\x03", "*IDN?"]


async def test_an_approved_call_never_writes_across_a_stale_identity(make_bench):
    """Once an approved call (the prompt's or an arming grant's) finds the identity
    void, it writes nothing more in that item, even after *IDN? matches again: as
    such a call never reopens, it is never carried onto what is in effect a new
    connection. Reads still go."""
    bench, port, _ = meter_bench(make_bench)
    await bench.run(lambda ctx: None, writes=False)

    def power_cycled(ctx):
        ctx.identity_stale("the meter was power-cycled")
        ctx.query(IDN_ENTRY)
        assert ctx.query("function") == "VDC"
        ctx.send("function.vdc")

    with pytest.raises(Refused, match="approved call"):
        await bench.run(power_cycled)
    assert port.lines_sent()[-2:] == ["*IDN?", "FUNC?"]
    assert bench.calls_to("finished")[-1] == ("finished", TOKEN_A, "supply", False)
    # The next call may write: the identity matched again in the last one.
    await bench.run(lambda ctx: ctx.send("function.vdc"))
    assert port.lines_sent()[-2:] == ["FUNC?", "VDC"]


@pytest.mark.parametrize("loss", ["mismatch", "refusal"])
async def test_an_approved_call_never_writes_after_losing_identity_any_way(
    make_bench, loss
):
    """However an approved call loses the identity mid-item (an *IDN? reply the
    driver refuses, or one the meter refuses), it writes nothing more in that item,
    even once *IDN? matches again."""
    bench, port, _ = meter_bench(make_bench)
    await bench.run(lambda ctx: None, writes=False)
    matching = port.lines["*IDN?"]

    def lost(ctx):
        if loss == "mismatch":
            port.lines["*IDN?"] = "FAKE, OTHER, 1234567, 1.0\r\n=>\r\n"
            with pytest.raises(ToolError, match="refuses the identity"):
                ctx.query(IDN_ENTRY)
        else:
            port.lines["*IDN?"] = "!>\r\n"
            with pytest.raises(InstrumentRefused):
                ctx.query(IDN_ENTRY)
        port.lines["*IDN?"] = matching
        ctx.query(IDN_ENTRY)
        ctx.send("function.vdc")

    with pytest.raises(Refused, match="approved call"):
        await bench.run(lost)
    assert port.lines_sent()[-2:] == ["*IDN?", "*IDN?"]
    assert bench.calls_to("finished")[-1] == ("finished", TOKEN_A, "supply", False)
