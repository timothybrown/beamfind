"""The generator's service timer (``beamfind.generator.timer``), with one fake clock,
a fake submit, fake stamps and a fake turn-off: the obligations, the retry rule
and its notice, the end record, the replay, and the timer's worker item.
"""

import asyncio
import contextlib
import json
import math
import threading
import time

import anyio
import pytest
from conftest import FakeClock

from beamfind.effects import Effect
from beamfind.generator import timer as t
from beamfind.generator.timer import (
    NOTICE_PREFIX,
    RETRY_S,
    TIMER_AUTHORITY,
    TIMER_DETAIL,
    TimerBook,
    TimerStopped,
    Wakeup,
    replay,
    run_due,
    run_timer,
    suspend_counting_clock,
    timer_item,
)
from beamfind.journal import Journal
from beamfind.transports.base import DeadlineExceeded
from beamfind.workers import Authority, Priority

pytestmark = pytest.mark.anyio

SERIAL = "1234567"
OTHER_SERIAL = "7654321"


def clock_text(wall: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(wall))


class Log:
    """One ordered record of what the fakes saw."""

    def __init__(self) -> None:
        self.events: list[tuple] = []

    def add(self, *event) -> None:
        self.events.append(event)

    def kinds(self) -> list[str]:
        return [e[0] for e in self.events]


class FakeCtx:
    """What the timer's item uses of a SequenceContext."""

    def __init__(self, *, identity_delegated: bool = False) -> None:
        self.identity_delegated = identity_delegated
        self.notices: list[str] = ["an unrelated notice"]
        self.notes: list[str] = []

    def edit_notices(self, edit) -> None:
        self.notices = edit(list(self.notices))

    def note(self, text: str) -> None:
        self.notes.append(text)


class FakeStamps:
    def __init__(self, log: Log) -> None:
        self.log = log

    def sessionless_started(self, unit: str, *, label: str) -> None:
        self.log.add("started", unit, label)

    def record_stimulus(
        self, unit: str, *, label: str, stimulus_wall: float | None
    ) -> None:
        self.log.add("stimulus", unit, label, stimulus_wall)


class FakeTurnOff:
    """Sends OFF to one channel and reads it back: each call takes the next of
    ``readings``. An exception there is raised after the OFF, as a lost reply;
    ``("before", error)`` raises before any OFF, as a link that can't be cleared;
    ``("unsent", reading)`` returns a reading with no OFF sent; ``("refused",
    error)`` raises it from the OFF's send, before anything went out; ``("slow",
    reading)`` takes 2 s on ``clock`` between the OFF and its read."""

    def __init__(self, log: Log, readings: list, clock=None) -> None:
        self.log = log
        self.readings = list(readings)
        self.clock = clock

    def __call__(self, ctx, channel: str, *, emergency: bool, sending=None) -> str:
        reading = self.readings.pop(0)
        kind = None
        if isinstance(reading, tuple):
            kind, reading = reading
        if kind == "before":
            raise reading
        if kind == "unsent":
            return reading
        with sending() if sending is not None else contextlib.nullcontext():
            if kind == "refused":
                raise reading
            self.log.add("OFF", channel, emergency)
        if isinstance(reading, BaseException):
            raise reading
        if kind == "slow":
            self.clock.sleep(2)
        self.log.add("read", channel, reading)
        return reading


class FakeSubmit:
    """The worker's submit: runs the item at once on ``ctx``, recording its
    arguments; ``refuse`` makes it raise before the item runs."""

    def __init__(self, ctx: FakeCtx) -> None:
        self.ctx = ctx
        self.calls: list[dict] = []
        self.refuse: Exception | None = None

    async def __call__(self, fn, **kwargs):
        self.calls.append(kwargs)
        if self.refuse is not None:
            raise self.refuse
        return fn(self.ctx)


def reconnect(book):
    """The worker opens a new connection to the unit: its next generation."""
    book.on_generation(book.connections + 1)


def make_book(
    tmp_path, clock, *, serial=SERIAL, channels=("CH1",), log=None, unit="afg", **kw
):
    def write(path, value):
        if log is not None:
            log.add("end record", path.name, value)
        t.write_json_atomic(path, value)

    return TimerBook(
        unit,
        serial,
        channels,
        tmp_path,
        clock=clock.monotonic,
        wall=clock.wall,
        **({"write": write} if log is not None else {}) | kw,
    )


def turn_on(book: TimerBook, op_id: str, timer_s, status="done", channels=("CH1",)):
    plan = book.plan(channels, timer_s)
    book.begin(op_id, plan)
    if status is not None:
        book.settle(op_id, status)
    return plan


def standing(book: TimerBook, channel="CH1") -> list[str]:
    return [o.op_id for o in book.obligations(channel)]


def earliest(book: TimerBook, channel="CH1") -> str | None:
    found = book.earliest(channel)
    return None if found is None else found.op_id


async def fire(book, ctx, log, readings, clock=None):
    turn_off = FakeTurnOff(log, readings, clock)
    submit = FakeSubmit(ctx)
    attempts = await run_due(
        book, submit=submit, stamps=FakeStamps(log), turn_off=turn_off
    )
    return attempts, submit


async def test_a_turn_on_arms_a_deadline_and_a_verified_off_ends_it(tmp_path):
    clock, log = FakeClock(), Log()
    book = make_book(tmp_path, clock, log=log)
    # A channel name given alone, one the unit doesn't have, or one named twice
    # is refused before the commit: no timer goes to a channel that isn't real.
    with pytest.raises(TypeError):
        book.plan("CH1", 600)
    for bad in (["CH9"], ["CH1", "CH1"]):
        with pytest.raises(ValueError):
            book.plan(bad, 600)
    stray = t.TimerPlan(SERIAL, ("CH9",), 600, clock.monotonic() + 600, 0.0)
    with pytest.raises(ValueError, match="CH9"):
        book.begin("op-0", stray)
    assert book.obligations("CH9") == [] and book.claim_due() == []
    # The suspend-counting clock is read once, as the plan is made before the
    # commit; begin takes the plan's deadline and never reads it again.
    reads = []
    book.clock = lambda: reads.append(1) or clock.monotonic()
    early = book.plan(["CH1"], 600)
    assert (len(reads), early.deadline) == (1, clock.monotonic() + 600)
    clock.sleep(5)
    book.begin("op-early", early)
    assert len(reads) == 1 and book.earliest("CH1").deadline == early.deadline
    book.settle("op-early", "failed")
    book.clock = clock.monotonic
    plan = turn_on(book, "op-1", 600)
    assert plan.detail() == {
        TIMER_DETAIL: {
            "serial": SERIAL,
            "channels": ["CH1"],
            "timer_s": 600,
            "deadline_wall": clock.wall() + 600,
        }
    }
    found = book.earliest("CH1")
    assert found is not None
    assert (found.op_id, found.deadline, found.deadline_wall) == (
        "op-1",
        clock.monotonic() + 600,
        clock.wall() + 600,
    )
    assert book.pending_op("CH1") == "op-1"
    view = book.view("CH1")
    assert view == {
        "operation": "op-1",
        "deadline": clock_text(clock.wall() + 600),
        "seconds_left": 600,
        "overdue": False,
    }
    assert book.busy_reasons() == [
        (
            f"afg CH1's timer is pending until {clock_text(clock.wall() + 600)}."
            " Use afg_output_off or bench_safe and check that CH1 reads off."
        )
    ]
    assert book.next_wake() == clock.monotonic() + 600

    # A reconnect, and a read of off with no Beamfind OFF before it (someone
    # turning it off at the panel), end nothing.
    reconnect(book)
    assert book.verified_off("CH1", None) is False
    assert standing(book) == ["op-1"]
    assert book.claim_due() == []

    # Due: a turn-off that reads on (turned on again at the panel) ends nothing;
    # only a Beamfind OFF followed by a read of off does.
    clock.sleep(600)
    ctx = FakeCtx()
    attempts, _ = await fire(book, ctx, log, ["on"])
    assert [a.result for a in attempts] == ["on"]
    assert standing(book) == ["op-1"]
    assert "end record" not in log.kinds()
    reconnect(book)
    attempts, _ = await fire(book, ctx, log, ["off"])
    assert [(a.channel, a.op_id, a.result) for a in attempts] == [
        ("CH1", "op-1", "off")
    ]
    assert standing(book) == []
    assert book.view("CH1") is None
    assert book.busy_reasons() == book.notices() == []
    assert book.next_wake() is None
    record = json.loads((tmp_path / "timer-ended-afg.json").read_text())
    assert record["ended"] == [{"serial": SERIAL, "channel": "CH1", "op_id": "op-1"}]


async def test_success_replaces_and_uncertainty_keeps_the_earliest(tmp_path):
    clock = FakeClock()
    book = make_book(tmp_path, clock)
    turn_on(book, "A", 100)
    clock.sleep(10)
    # In flight (committed, no outcome yet) counts as uncertain.
    turn_on(book, "B", 600, status=None)
    assert (standing(book), earliest(book)) == (["A", "B"], "A")
    book.settle("B", "unknown")
    assert (standing(book), earliest(book)) == (["A", "B"], "A")
    clock.sleep(10)
    turn_on(book, "C", 50, status="unknown")  # its own is earlier: it is added
    assert (standing(book), earliest(book)) == (["A", "B", "C"], "C")
    turn_on(book, "D", 600)  # success replaces every earlier one
    assert (standing(book), earliest(book)) == (["D"], "D")
    turn_on(book, "E", 5, status="failed")  # a failed commit changes nothing
    assert (standing(book), earliest(book)) == (["D"], "D")
    turn_on(book, "F", "none", status="unknown")  # keeps the earliest, adds none
    assert (standing(book), earliest(book)) == (["D"], "D")
    turn_on(book, "G", 30, status=None)
    turn_on(book, "H", "none", status=None)
    book.settle("H", "unknown")
    assert (standing(book), earliest(book)) == (["D", "G"], "G")
    book.settle("G", "unknown")
    # Every obligation is ended by one verified off, and only one taken before it.
    mark = book.before_off("CH1")
    turn_on(book, "I", 900, status=None)
    assert book.verified_off("CH1", mark) is True
    assert standing(book) == ["I"]
    book.settle("I", "done")
    assert standing(book) == ["I"]
    assert book.settle("I", "done") is False  # settled once only


async def test_the_deadline_counts_time_asleep(tmp_path, monkeypatch):
    readings = {101: 5000.0}
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 101, raising=False)
    monkeypatch.setattr(time, "clock_gettime", lambda which: readings[which])
    clock = suspend_counting_clock()
    assert clock() == 5000.0
    wall = FakeClock().wall
    book = TimerBook("afg", SERIAL, ["CH1"], tmp_path, clock=clock, wall=wall)
    plan = turn_on(book, "op-1", 600)
    assert plan.deadline == 5600.0
    readings[101] += 599  # asleep: the suspend-counting clock moves on
    assert book.claim_due() == []
    readings[101] += 1
    assert [(c.channel, c.op_id) for c in book.claim_due()] == [("CH1", "op-1")]
    # A book given no clock uses the same one.
    assert TimerBook("afg", SERIAL, ["CH1"], tmp_path, wall=wall).clock() == 5600.0
    monkeypatch.delattr(time, "CLOCK_BOOTTIME")
    with pytest.raises(RuntimeError, match="CLOCK_BOOTTIME"):
        suspend_counting_clock()
    with pytest.raises(RuntimeError, match="CLOCK_BOOTTIME"):
        TimerBook("afg", SERIAL, ["CH1"], tmp_path, wall=wall)
    fake = FakeClock()
    assert make_book(tmp_path, fake).clock == fake.monotonic


async def test_a_stale_operation_never_turns_off_a_newer_turn_on(tmp_path):
    clock, log = FakeClock(), Log()
    book = make_book(tmp_path, clock)
    turn_on(book, "op-1", 60)
    clock.sleep(60)
    [claim] = book.claim_due()
    assert claim.op_id == "op-1"
    # Before the claimed item runs, a turn-off ends op-1 and a new turn-on commits.
    assert book.verified_off("CH1", book.before_off("CH1")) is True
    turn_on(book, "op-2", 60)
    clock.sleep(60)  # op-2 is due too, but the item was op-1's
    turn_off = FakeTurnOff(log, [])
    item = timer_item(book, [claim], stamps=FakeStamps(log), turn_off=turn_off)
    [attempt] = item(FakeCtx())
    assert (attempt.op_id, attempt.result) == ("op-1", "stale")
    assert log.events == []  # no stamp, no OFF
    book.release(claim.channel)
    assert standing(book) == ["op-2"]

    # A live change that succeeds replaces the claimed obligation: stale too.
    [claim] = book.claim_due()
    assert claim.op_id == "op-2"
    turn_on(book, "op-3", 600)
    [attempt] = timer_item(book, [claim], stamps=FakeStamps(log), turn_off=turn_off)(
        FakeCtx()
    )
    assert attempt.result == "stale" and log.events == []
    book.release(claim.channel)
    assert standing(book) == ["op-3"]
    # One that isn't due yet isn't acted on either.
    assert book.check("CH1", "op-3") is False


async def test_a_due_turn_off_retries_until_read_off_with_a_standing_notice(tmp_path):
    clock, log = FakeClock(), Log()
    book = make_book(tmp_path, clock, channels=("CH1", "CH2"), log=log)
    turn_on(book, "op-1", 60)
    turn_on(book, "op-2", 6000, channels=("CH2",))
    due_wall = clock.wall() + 60
    clock.sleep(60)
    overdue = (
        f"{NOTICE_PREFIX} afg CH1 was due to turn off at {clock_text(due_wall)}."
        " Beamfind has not confirmed a stop it sent. It tries again after 10 s"
        " or on reconnection. Use afg_output_off or bench_safe and check the result."
    )
    assert book.notices() == [overdue]  # standing as soon as it is due
    assert book.busy_reasons()[0] == (
        f"afg CH1's timer was due at {clock_text(due_wall)}."
        " Beamfind has not confirmed a stop it sent."
        " Use afg_output_off or bench_safe and check that CH1 reads off."
    )

    ctx = FakeCtx(identity_delegated=True)
    attempts, submit = await fire(book, ctx, log, ["unknown"])
    assert [a.result for a in attempts] == ["unknown"]
    assert submit.calls == [
        {
            "label": "service timer",
            "authority": Authority(None, "timer", "safe"),
            "writes": True,
            "deadline_s": t.TIMER_ITEM_S,
            "priority": Priority.SAFE,
            "allow_unhealthy": True,
        }
    ]
    assert submit.calls[0]["authority"] == TIMER_AUTHORITY
    # Only its own channel, by the emergency route where identity was delegated,
    # stamped around the OFF.
    assert log.events == [
        ("started", "afg", "service timer"),
        ("OFF", "CH1", True),
        ("read", "CH1", "unknown"),
        ("stimulus", "afg", "service timer", clock.wall()),
    ]
    assert ctx.notices == ["an unrelated notice", overdue]
    assert standing(book) == ["op-1"]

    # Not again until 10 s have passed.
    log.events.clear()
    assert (await fire(book, ctx, log, []))[0] == []
    assert book.next_wake() == clock.monotonic() + RETRY_S
    clock.sleep(RETRY_S - 1)
    assert (await fire(book, ctx, log, []))[0] == []
    clock.sleep(1)
    # A lost reply after the OFF: still stamped, still pending, notice standing.
    ctx = FakeCtx()
    [attempt] = (await fire(book, ctx, log, [TimeoutError("no reply")]))[0]
    assert (attempt.result, attempt.detail) == ("failed", "no reply")
    assert log.kinds() == ["started", "OFF", "stimulus"]
    assert log.events[-1][3] == clock.wall()
    assert ctx.notices == ["an unrelated notice", overdue]
    assert book.claim_due() == []
    # A unit that refuses the item is retried in 10 s too.
    clock.sleep(RETRY_S)
    submit = FakeSubmit(ctx)
    submit.refuse = RuntimeError("the unit is restarting")
    [attempt] = await run_due(
        book, submit=submit, stamps=FakeStamps(log), turn_off=FakeTurnOff(log, [])
    )
    assert (attempt.result, attempt.detail) == ("failed", "the unit is restarting")
    assert book.claim_due() == []
    # So is one whose own open made a new connection that then failed to
    # identify: it isn't retried at once, over and over.
    clock.sleep(RETRY_S)

    async def unidentified(fn, **kwargs):
        reconnect(book)
        raise RuntimeError("the unit didn't identify")

    [attempt] = await run_due(
        book, submit=unidentified, stamps=FakeStamps(log), turn_off=None
    )
    assert attempt.result == "failed"
    assert book.claim_due() == []
    # An old generation announced late is no new connection.
    book.on_generation(book.connections - 1)
    assert book.claim_due() == []

    # A failure is recorded once, by the item, for its own connection: a new
    # connection before the runner hears of it still retries at once.
    clock.sleep(RETRY_S)

    async def reconnecting(fn, **kwargs):
        try:
            return fn(ctx)
        finally:
            reconnect(book)

    lost = FakeTurnOff(log, [TimeoutError("no reply")])
    [attempt] = await run_due(
        book, submit=reconnecting, stamps=FakeStamps(log), turn_off=lost
    )
    assert attempt.result == "failed"
    assert [c.op_id for c in book.claim_due()] == ["op-1"]
    book.release("CH1")

    # And it belongs to its operation: one that replaces it isn't held back.
    async def replacing(fn, **kwargs):
        try:
            return fn(ctx)
        finally:
            turn_on(book, "op-1b", 1)

    lost = FakeTurnOff(log, [TimeoutError("no reply")])
    [attempt] = await run_due(
        book, submit=replacing, stamps=FakeStamps(log), turn_off=lost
    )
    assert attempt.result == "failed"
    clock.sleep(1)
    assert [c.op_id for c in book.claim_due()] == ["op-1b"]
    book.release("CH1")

    # A new connection retries at once; read off ends it and its notice.
    log.events.clear()
    reconnect(book)
    attempts, _ = await fire(book, ctx, log, ["off"])
    assert [a.result for a in attempts] == ["off"]
    assert log.kinds() == ["started", "OFF", "read", "stimulus", "end record"]
    assert ctx.notices == ["an unrelated notice"]
    assert book.notices() == []
    assert standing(book) == [] and standing(book, "CH2") == ["op-2"]
    assert len(book.busy_reasons()) == 1

    # A channel whose turn-off keeps failing never keeps another from its OFF:
    # one an item didn't reach goes first in the next.
    fair = make_book(tmp_path / "fair", clock, channels=("CH1", "CH2"))
    (tmp_path / "fair").mkdir()
    turn_on(fair, "A", 1, channels=("CH1", "CH2"))
    clock.sleep(1)
    seen = []

    def stuck_ch1(ctx, channel, *, emergency, sending):
        seen.append(channel)
        with sending():
            pass
        if channel == "CH1":
            raise TimeoutError("lost reply")
        return "off"

    async def recovering(fn, **kwargs):
        try:
            return fn(FakeCtx())
        finally:
            clock.sleep(11)  # the worker's recovery, before the result arrives

    for _ in range(3):
        await run_due(
            fair, submit=recovering, stamps=FakeStamps(Log()), turn_off=stuck_ch1
        )
    assert seen == ["CH1", "CH2", "CH1", "CH1"]
    assert standing(fair, "CH2") == [] and standing(fair) == ["A"]

    # Cancelled part way, every claim is still released: none is left never to
    # fire.
    clock.sleep(6000)
    turn_on(book, "op-3", 60)
    clock.sleep(60)
    submit = FakeSubmit(ctx)
    submit.refuse = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await run_due(book, submit=submit, stamps=FakeStamps(log), turn_off=None)
    assert len(submit.calls) == 1
    assert [c.channel for c in book.claim_due()] == ["CH1", "CH2"]
    for channel in ("CH1", "CH2"):
        book.release(channel)

    # The caller stops waiting before the worker runs the item; then the item
    # runs, and takes up a channel that has come due since. That claim is let go
    # too, so the channel's timer still fires.
    later = make_book(tmp_path / "later", clock, channels=("CH1", "CH2"))
    (tmp_path / "later").mkdir()
    turn_on(later, "L1", 1)
    turn_on(later, "L2", 5, channels=("CH2",))
    clock.sleep(1)
    queued = []

    async def never_waits(fn, **kwargs):
        queued.append(fn)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_due(
            later,
            submit=never_waits,
            stamps=FakeStamps(Log()),
            turn_off=FakeTurnOff(Log(), ["on", "on"]),
        )
    clock.sleep(4)
    attempts = queued[0](FakeCtx())  # CH2 came due; neither reads off
    assert [(a.channel, a.result) for a in attempts] == [("CH1", "on"), ("CH2", "on")]
    clock.sleep(RETRY_S)
    assert [c.channel for c in later.claim_due()] == ["CH1", "CH2"]

    # The unit's published notices follow the book, with no item needed: from
    # start-up, at the deadline, when the item never runs, on a replacement and
    # on a verified off.
    unit_notices = ["an unrelated notice"]

    def edit_notices(edit):
        unit_notices[:] = edit(list(unit_notices))

    clock = FakeClock()
    state = tmp_path / "published"
    state.mkdir()
    book = make_book(state, clock, edit_notices=edit_notices)
    book.restore(None, why="intents.jsonl: can't read it")
    assert unit_notices[1:] == book.notices() and len(unit_notices) == 2
    assert book.verified_off("CH1", book.before_off("CH1")) is False
    assert unit_notices == ["an unrelated notice"]
    turn_on(book, "op-1", 60)
    clock.sleep(60)
    submit = FakeSubmit(FakeCtx())
    submit.refuse = RuntimeError("the unit can't be opened")
    await run_due(book, submit=submit, stamps=FakeStamps(log), turn_off=None)
    assert unit_notices[1:] == book.notices() and len(unit_notices) == 2
    turn_on(book, "op-2", "none")  # a successful live change with no timer
    assert unit_notices == ["an unrelated notice"]
    turn_on(book, "op-3", 60)
    clock.sleep(60)
    assert book.claim_due() and len(unit_notices) == 2
    book.release("CH1")
    assert book.verified_off("CH1", book.before_off("CH1")) is True
    assert unit_notices == ["an unrelated notice"]


async def test_the_app_wakes_for_an_earlier_deadline_and_a_new_connection(
    tmp_path,
):
    clock, log = FakeClock(), Log()
    wakeup = Wakeup()
    book = make_book(tmp_path, clock, channels=("CH1", "CH2"), on_change=wakeup.set)
    # The wait is never longer than RETRY_S, with or without anything armed.
    assert book.wait_s() == RETRY_S
    turn_on(book, "op-1", 600)
    assert book.wait_s() == RETRY_S
    clock.sleep(595)
    assert book.wait_s() == 5

    async def woken_by(change) -> float:
        """How long a wait of RETRY_S lasts when ``change`` is made from another
        thread, as the worker makes it, while the App waits."""
        wakeup.clear()
        began = time.monotonic()
        async with anyio.create_task_group() as tg:
            tg.start_soon(wakeup.wait, RETRY_S)
            await anyio.sleep(0.05)
            await anyio.to_thread.run_sync(change)
        return time.monotonic() - began

    # A shorter timer armed during the wait, and a new connection, end it.
    assert await woken_by(lambda: turn_on(book, "op-2", 1, channels=("CH2",))) < 2
    assert await woken_by(lambda: reconnect(book)) < 2
    # A set before the wait begins isn't lost.
    wakeup.clear()
    wakeup.set()
    with anyio.fail_after(2):
        await wakeup.wait(RETRY_S)

    # The App's loop: woken by the change, it turns the due channels off.
    clock.sleep(5)
    fired = anyio.Event()
    turn_off = FakeTurnOff(log, ["off", "off"])

    def turning_off(ctx, channel, **kwargs):
        got = turn_off(ctx, channel, **kwargs)
        if channel == "CH2":
            fired.set()
        return got

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            lambda: run_timer(
                book,
                wakeup,
                submit=FakeSubmit(FakeCtx()),
                stamps=FakeStamps(log),
                turn_off=turning_off,
            )
        )
        with anyio.fail_after(2):
            await fired.wait()
        tg.cancel_scope.cancel()
    assert standing(book) == [] and standing(book, "CH2") == []


async def test_none_arms_no_timer(tmp_path):
    clock = FakeClock()
    book = make_book(tmp_path, clock)
    plan = turn_on(book, "op-1", "none")
    assert plan.deadline is None
    assert plan.detail()[TIMER_DETAIL] == {
        "serial": SERIAL,
        "channels": ["CH1"],
        "timer_s": "none",
        "deadline_wall": None,
    }
    assert standing(book) == []
    assert book.busy_reasons() == book.notices() == []
    assert book.next_wake() is None
    clock.sleep(100_000)
    assert book.claim_due() == []
    # The stop line before ON: "none" is never past it; a timer is, at its
    # deadline, from the one clock reading its plan took.
    assert book.expired(plan) is False
    timed = book.plan(["CH1"], 60)
    clock.sleep(59.5)
    assert book.expired(timed) is False
    clock.sleep(0.5)
    assert book.expired(timed) is True
    # Its success still replaces an earlier obligation.
    turn_on(book, "op-2", 60)
    turn_on(book, "op-3", "none")
    assert standing(book) == []
    # 1 s to 60,000 s, or "none": both ends are inside, just past either isn't.
    for good in (1, 1.0, 60_000, 60_000.0):
        assert book.plan(["CH1"], good).timer_s == good
    for bad in (0, 0.5, 0.999, 60_000.001, 60_001, -1, math.nan, math.inf):
        with pytest.raises(ValueError, match="1 to 60000"):
            book.plan(["CH1"], bad)
    for bad in (True, "never", None):
        with pytest.raises(ValueError):
            book.plan(["CH1"], bad)
    with pytest.raises(ValueError):
        book.plan([], 60)


def journal_op(journal, book, op_id, timer_s, status, *, serial=SERIAL, damage=None):
    """A generator commit in ``journal``, its detail as ``book``'s plan writes it,
    with ``damage`` replacing fields of its timer detail; ``status`` None leaves it
    with no outcome."""
    plan = book.plan(["CH1"], timer_s)
    detail = {"expect": "sine", "serial": serial} | plan.detail()
    detail[TIMER_DETAIL] = detail[TIMER_DETAIL] | {"serial": serial} | (damage or {})
    journal.intent(
        op_id,
        session=None,
        label="afg_output_on",
        unit="afg",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={},
        detail=detail,
    )
    if status is not None:
        journal.outcome(op_id, status, {})


def test_a_replay_keeps_an_obligation_already_overdue_at_restart(tmp_path):
    # The service was down past the deadline: at start-up the obligation stands,
    # due at once.
    clock = FakeClock()
    journal = Journal(tmp_path)
    journal_op(journal, make_book(tmp_path, clock), "A", 60, "done")
    clock.sleep(600)
    book = make_book(tmp_path, clock)
    assert book.restore(journal.operations()) == []
    assert standing(book) == ["A"]
    assert book.view("CH1")["overdue"] is True
    [claim] = book.claim_due()
    assert claim.op_id == "A"


# Each case: the commits (op, serial, timer_s, outcome or None for missing), the end
# record's CH1 entry, and the obligations standing after the replay.
CASES = {
    "success": ([("A", SERIAL, 600, "done"), ("B", SERIAL, 900, "done")], None, ["B"]),
    "uncertain": (
        [
            ("A", SERIAL, 600, "done"),
            ("B", SERIAL, 100, "unknown"),
            ("C", SERIAL, 50, None),
        ],
        None,
        ["A", "B", "C"],
    ),
    "uncertain none": (
        [("A", SERIAL, 600, "done"), ("B", SERIAL, "none", "unknown")],
        None,
        ["A"],
    ),
    "failed": ([("A", SERIAL, 600, "done"), ("B", SERIAL, 50, "failed")], None, ["A"]),
    "ended": (
        [
            ("A", SERIAL, 600, "done"),
            ("B", SERIAL, 100, None),
            ("C", SERIAL, 900, None),
        ],
        (SERIAL, "B"),
        ["C"],
    ),
    "another serial": (
        [("A", SERIAL, 600, "done"), ("B", OTHER_SERIAL, 50, "done")],
        (OTHER_SERIAL, "B"),
        ["A"],
    ),
    # A damaged record naming another instrument's operation ends nothing.
    "mismatched end": (
        [("A", SERIAL, 600, "done"), ("B", OTHER_SERIAL, 50, "done")],
        (SERIAL, "B"),
        ["A"],
    ),
}
# A damaged record naming an operation that armed no timer ends nothing either.
for _name, _timer_s, _status in [
    ("end names a failed commit", 60, "failed"),
    ("end names an uncertain none", "none", "unknown"),
    ("end names an unsettled none", "none", None),
]:
    CASES[_name] = (
        [("A", SERIAL, 600, "done"), ("B", SERIAL, _timer_s, _status)],
        (SERIAL, "B"),
        ["A"],
    )
# What the restore reports, where it reports anything.
CASE_PROBLEMS = {
    name: [
        (
            f"the end record names operation B for {SERIAL} CH1, which isn't one"
            " of its timers: it ends nothing"
        )
    ]
    for name in CASES
    if name == "mismatched end" or name.startswith("end names")
}


@pytest.mark.parametrize("case", [*CASES, "unreadable", "swapped back", "damaged"])
async def test_replay_from_the_journal_and_the_end_record(tmp_path, case):
    clock = FakeClock()
    before = make_book(tmp_path, clock)
    journal = Journal(tmp_path)
    if case == "damaged":
        # Damaged but parseable history: a deadline no clock can show, one too
        # large for a float, and one far beyond its own timer. Start-up goes on,
        # the readable obligations work, and a notice that can't be published
        # never keeps a claim from its OFF.
        journal_op(journal, before, "A", 600, "done")
        journal_op(journal, before, "B", 60, "unknown", damage={"deadline_wall": -1e20})
        journal_op(
            journal, before, "C", 60, "unknown", damage={"deadline_wall": 10**400}
        )
        journal_op(journal, before, "D", 60, None, damage={"deadline_wall": 1e300})
        journal_op(journal, before, "E", 60, None, damage={"timer_s": 10**400})

        def broken_notices(edit):
            raise RuntimeError("the notices can't be edited")

        book = make_book(tmp_path, clock, edit_notices=broken_notices)
        problems = book.restore(journal.operations())
        assert [p.split(":")[0] for p in problems] == ["operation C", "operation E"]
        assert standing(book) == ["A", "B", "D"]
        late = book.obligations("CH1")[2]
        assert late.deadline_wall == clock.wall() + 60
        assert late.deadline == clock.monotonic() + 60
        assert len(book.notices()) == 2  # unreadable details, and B overdue
        assert all("afg_output_off" in line for line in book.busy_reasons())
        assert book.view("CH1")["overdue"] is True
        [claim] = book.claim_due()
        assert claim.op_id == "B"
        book.release("CH1")
        attempts, _ = await fire(book, FakeCtx(), Log(), ["off"])
        assert [a.result for a in attempts] == ["off"]
        assert standing(book) == []
        return
    if case == "swapped back":
        # One unit, CH1: instrument A's timer ended by a verified off, then
        # instrument B's, then A is back. A's end must still stand.
        for serial, op_id in ((SERIAL, "A"), (OTHER_SERIAL, "B")):
            book = make_book(tmp_path, clock, serial=serial)
            book.restore(journal.operations())
            journal_op(journal, book, op_id, 60, "done", serial=serial)
            turn_on(book, op_id, 60)
            assert book.verified_off("CH1", book.before_off("CH1")) is True
            assert book.write_end_record() is None
        for serial in (SERIAL, OTHER_SERIAL):
            book = make_book(tmp_path, clock, serial=serial)
            assert book.restore(journal.operations()) == []
            assert standing(book) == []
        # A's instrument comes back under another unit name: its end follows it.
        book = make_book(tmp_path, clock, unit="gen")
        assert book.restore(journal.operations()) == []
        assert standing(book) == []
        journal_op(journal, book, "C", 60, None)
        turn_on(book, "C", 60, status=None)
        assert book.verified_off("CH1", book.before_off("CH1")) is True
        assert book.write_end_record() is None
        for unit in ("afg", "gen"):
            book = make_book(tmp_path, clock, unit=unit)
            assert book.restore(journal.operations()) == []
            assert standing(book) == []
        return
    if case == "unreadable":
        # Straight from the journal: one that can't be read at all, and one whose
        # reader skipped a damaged line. The readable obligations stand, and
        # every channel gets the notice.
        (tmp_path / "unread").mkdir()
        (tmp_path / "unread" / "intents.jsonl").mkdir()
        book = make_book(tmp_path, clock, channels=("CH1", "CH2"))
        assert book.restore_from(Journal(tmp_path / "unread")) == []
        assert len(book.notices()) == 2 and "can't read it" in book.notices()[0]

        class Unreadable:
            diagnostics = ()

            def operations(self):
                raise PermissionError("intents.jsonl: permission denied")

        book = make_book(tmp_path, clock, channels=("CH1", "CH2"))
        assert book.restore_from(Unreadable()) == []
        assert len(book.notices()) == 2 and "permission" in book.notices()[0]
        journal_op(journal, before, "A", 600, "done")
        with (tmp_path / "intents.jsonl").open("a") as f:
            f.write('{"type": "intent", "op_id": "B", "torn\n')
        book = make_book(tmp_path, clock, channels=("CH1", "CH2"))
        assert book.restore_from(journal) == []
        assert standing(book) == ["A"]
        assert [line.split(" may have")[0] for line in book.notices()] == [
            f"{NOTICE_PREFIX} afg CH1",
            f"{NOTICE_PREFIX} afg CH2",
        ]
        assert "intents.jsonl, line 3: skipped" in book.notices()[0]
        journal = Journal(tmp_path / "fresh")
        (tmp_path / "fresh").mkdir()

        book = make_book(tmp_path / "fresh", clock, channels=("CH1", "CH2"))
        book.restore(None, why="intents.jsonl: can't read it")
        assert standing(book) == []
        lines = [
            f"{NOTICE_PREFIX} afg {channel} may have a timer Beamfind can't see (the"
            " journal couldn't be read at start: intents.jsonl: can't read it)."
            " Use afg_output_off or bench_safe. Only a confirmed stop clears the timer."
            for channel in ("CH1", "CH2")
        ]
        assert book.notices() == lines
        assert all("afg_output_off" in line for line in book.busy_reasons())
        # A verified Beamfind off ends the notice.
        assert book.verified_off("CH1", book.before_off("CH1")) is False
        assert book.notices() == lines[1:]
        # A timer detail that can't be read: the others replay, and every
        # channel gets the notice.
        journal_op(journal, before, "A", 600, "unknown")
        journal_op(journal, before, "B", 600, "unknown")
        broken = Journal(tmp_path / "broken")
        (tmp_path / "broken").mkdir()
        for operation in journal.operations():
            detail = operation["detail"]
            if operation["op_id"] == "B":
                detail = detail | {TIMER_DETAIL: {"serial": SERIAL}}
                stray = detail | {
                    TIMER_DETAIL: operation["detail"][TIMER_DETAIL]
                    | {"channels": ["CH9"]}
                }
                broken.intent(
                    "C",
                    session=None,
                    label="afg_output_on",
                    unit="afg",
                    generation=1,
                    effect=Effect.ENERGIZE,
                    route="prompt",
                    grant_id=None,
                    channels=["CH9"],
                    values={},
                    detail=stray,
                )
            broken.intent(
                operation["op_id"],
                session=None,
                label="afg_output_on",
                unit="afg",
                generation=1,
                effect=Effect.ENERGIZE,
                route="prompt",
                grant_id=None,
                channels=["CH1"],
                values={},
                detail=detail,
            )
        book = make_book(tmp_path, clock)
        problems = book.restore(broken.operations())
        assert len(problems) == 2
        assert problems[0].startswith("operation B: its timer detail has no channel")
        assert problems[1] == "operation C names CH9, which afg doesn't have"
        problem = "; ".join(problems)
        assert standing(book) == ["A"] and book.obligations("CH9") == []
        assert book.notices() == [
            (
                f"{NOTICE_PREFIX} afg CH1 may have a timer Beamfind can't see (the"
                f" journal couldn't be read at start: {problem}). Use afg_output_off or"
                " bench_safe. Only a confirmed stop clears the timer."
            )
        ]
        return
    commits, ended, expected = CASES[case]
    walls = {}
    for op_id, serial, timer_s, status in commits:
        journal_op(journal, before, op_id, timer_s, status, serial=serial)
        if timer_s != "none":
            walls[op_id] = clock.wall() + timer_s
        clock.sleep(1)
    if ended is not None:
        serial, op_id = ended
        (tmp_path / "timer-ended-afg.json").write_text(
            json.dumps(
                {
                    "unit": "afg",
                    "ended": [{"serial": serial, "channel": "CH1", "op_id": op_id}],
                }
            )
        )

    clock.sleep(30)  # the restart
    book = make_book(tmp_path, clock)
    assert book.restore(journal.operations()) == CASE_PROBLEMS.get(case, [])
    assert standing(book) == expected
    for found in book.obligations("CH1"):
        assert found.deadline_wall == walls[found.op_id]
        assert found.deadline == clock.monotonic() + (walls[found.op_id] - clock.wall())
    assert book.notices() == []
    # The pure replay keys every serial and channel apart.
    keyed, problems, questionable = replay(
        journal.operations(), {}, clock_now=clock.monotonic(), wall_now=clock.wall()
    )
    assert problems == questionable == []
    serials = {serial for _, serial, _, _ in commits}
    assert {serial for serial, _ in keyed} <= serials
    # An overdue one fires at once; a later commit is ordered after the replayed.
    if expected:
        clock.sleep(1000)
        assert [c.op_id for c in book.claim_due()] == [earliest(book)]
        book.release("CH1")
        turn_on(book, "new", 60)
        assert standing(book) == ["new"]


async def test_the_end_record_is_written_after_off_never_before(tmp_path):
    clock, log = FakeClock(), Log()
    book = make_book(tmp_path, clock, log=log)
    turn_on(book, "op-1", 60)
    clock.sleep(60)

    # A read of on or unknown, or a lost reply: nothing is written.
    for reading in ("on", "unknown", TimeoutError("no reply")):
        [attempt] = (await fire(book, FakeCtx(), log, [reading]))[0]
        assert attempt.result in ("on", "unknown", "failed")
        assert "end record" not in log.kinds()
        reconnect(book)

    # The stamp closes with no stimulus when no OFF went out: a link that
    # couldn't be cleared, an OFF whose deadline passed before it was sent, or a
    # route that read off without sending OFF, which ends nothing.
    started = ("started", "afg", "service timer")
    for reading, result, detail in (
        (("before", ConnectionError("no link")), "failed", "no link"),
        (("refused", DeadlineExceeded("too late")), "failed", "too late"),
        (("unsent", "off"), "unknown", "it read off, but no OFF was sent"),
    ):
        log.events.clear()
        [attempt] = (await fire(book, FakeCtx(), log, [reading]))[0]
        assert (attempt.result, attempt.detail) == (result, detail)
        assert log.events == [started, ("stimulus", "afg", "service timer", None)]
        assert standing(book) == ["op-1"]
        reconnect(book)

    # Read off: the record comes after the OFF and the read, and is written with
    # no lock held that a turn-off needs. The stimulus is dated as the OFF's send
    # began, not after its read.
    log.events.clear()
    sent = clock.wall()
    seen = []

    def write(path, value):
        probe = threading.Thread(target=lambda: seen.append(book.busy_reasons()))
        probe.start()
        probe.join(5)
        assert not probe.is_alive()
        log.add("end record", path.name, value)
        t.write_json_atomic(path, value)

    book._write = write
    await fire(book, FakeCtx(), log, [("slow", "off")], clock)
    kinds = log.kinds()
    assert kinds == ["started", "OFF", "read", "stimulus", "end record"]
    assert log.events[3] == ("stimulus", "afg", "service timer", sent)
    assert clock.wall() == sent + 2
    assert seen == [[]]
    restarted = make_book(tmp_path, clock)
    journal = Journal(tmp_path)
    journal_op(journal, make_book(tmp_path, clock), "op-1", 60, "done")
    restarted.restore(journal.operations())
    assert standing(restarted) == []

    # A failed write leaves the timer ended in memory; a restart then re-arms it
    # (one extra OFF, the safe way), and the next verified off writes it again.
    clock2, log2 = FakeClock(), Log()
    state = tmp_path / "second"
    state.mkdir()
    journal = Journal(state)
    book = make_book(state, clock2)
    journal_op(journal, book, "op-9", 60, "done")
    turn_on(book, "op-9", 60)
    clock2.sleep(60)

    def broken(path, value):
        log2.add("end record")
        raise OSError(28, "No space left on device")

    book._write = broken
    ctx = FakeCtx()
    [attempt] = (await fire(book, ctx, log2, ["off"]))[0]
    assert attempt.result == "off" and "No space left" in attempt.detail
    assert ctx.notes == [attempt.detail]
    assert standing(book) == [] and book.claim_due() == []
    assert not (state / "timer-ended-afg.json").exists()
    again = make_book(state, clock2)
    again.restore(journal.operations())
    assert standing(again) == ["op-9"]
    book._write = t.write_json_atomic
    assert book.write_end_record() is None
    again = make_book(state, clock2)
    again.restore(journal.operations())
    assert standing(again) == []

    # Channels due together are all sent OFF before any end record is written:
    # no disk wait comes before an OFF.
    clock3, log3 = FakeClock(), Log()
    state = tmp_path / "third"
    state.mkdir()
    book = make_book(state, clock3, channels=("CH1", "CH2"), log=log3)
    turn_on(book, "op-1", 60)
    turn_on(book, "op-2", 60, channels=("CH2",))
    clock3.sleep(60)
    attempts, submit = await fire(book, FakeCtx(), log3, ["off", "off"])
    assert [(a.channel, a.result) for a in attempts] == [("CH1", "off"), ("CH2", "off")]
    assert log3.kinds() == [
        "started",
        "OFF",
        "read",
        "OFF",
        "read",
        "stimulus",
        "end record",
    ]
    assert len(submit.calls) == 1
    assert [e["channel"] for e in log3.events[-1][2]["ended"]] == ["CH1", "CH2"]

    # A later channel's lost reply doesn't lose the earlier channel's verified
    # end: the record is still written, once the item's OFFs are done.
    log3.events.clear()
    turn_on(book, "op-3", 60)
    turn_on(book, "op-4", 60, channels=("CH2",))
    clock3.sleep(60)
    attempts, _ = await fire(book, FakeCtx(), log3, ["off", TimeoutError("lost")])
    assert [(a.channel, a.result) for a in attempts] == [
        ("CH1", "off"),
        ("CH2", "failed"),
    ]
    assert log3.kinds() == ["started", "OFF", "read", "OFF", "stimulus", "end record"]
    restarted = make_book(state, clock3, channels=("CH1", "CH2"))
    journal = Journal(state)
    for op_id, channel in (("op-3", "CH1"), ("op-4", "CH2")):
        plan = restarted.plan([channel], 60)
        journal.intent(
            op_id,
            session=None,
            label="afg_output_on",
            unit="afg",
            generation=1,
            effect=Effect.ENERGIZE,
            route="prompt",
            grant_id=None,
            channels=[channel],
            values={},
            detail=plan.detail(),
        )
        journal.outcome(op_id, "done", {})
    restarted.restore_from(journal)
    assert standing(restarted) == [] and standing(restarted, "CH2") == ["op-4"]

    # One that comes due while the item waits on the worker is turned off in the
    # same item, before the record: still no disk wait before an OFF.
    log3.events.clear()
    turn_on(book, "op-5", 1)
    turn_on(book, "op-6", 2, channels=("CH2",))
    clock3.sleep(1)
    ctx = FakeCtx()

    async def slow_start(fn, **kwargs):
        clock3.sleep(1)  # the worker opens and identifies first
        return fn(ctx)

    attempts = await run_due(
        book,
        submit=slow_start,
        stamps=FakeStamps(log3),
        turn_off=FakeTurnOff(log3, ["off", "off"]),
    )
    assert [(a.channel, a.op_id, a.result) for a in attempts] == [
        ("CH1", "op-5", "off"),
        ("CH2", "op-6", "off"),
    ]
    assert log3.kinds() == [
        "started",
        "OFF",
        "read",
        "OFF",
        "read",
        "stimulus",
        "end record",
    ]
    assert [c.channel for c in book.claim_due()] == []
    turn_on(book, "op-7", 1, channels=("CH2",))
    clock3.sleep(1)
    assert [c.channel for c in book.claim_due()] == ["CH2"]  # released


async def test_a_failing_stamp_never_loses_an_off_or_a_retry(tmp_path):
    clock, log = FakeClock(), Log()
    book = make_book(tmp_path, clock, log=log)

    class Failing(FakeStamps):
        def __init__(self, log, failing):
            super().__init__(log)
            self.failing = failing

        def sessionless_started(self, unit, *, label):
            if self.failing == "started":
                raise RuntimeError("no stamp")
            super().sessionless_started(unit, label=label)

        def record_stimulus(self, unit, *, label, stimulus_wall):
            if self.failing == "stimulus":
                raise RuntimeError("no stimulus")
            super().record_stimulus(unit, label=label, stimulus_wall=stimulus_wall)

    # One that can't start its stamp sends nothing, and waits RETRY_S, not
    # trying again at once, over and over.
    turn_on(book, "op-1", 60)
    clock.sleep(60)
    [attempt] = await run_due(
        book,
        submit=FakeSubmit(FakeCtx()),
        stamps=Failing(log, "started"),
        turn_off=FakeTurnOff(log, ["off"]),
    )
    assert (attempt.result, attempt.detail) == ("failed", "no stamp")
    assert book.claim_due() == []
    assert book.wait_s() == RETRY_S
    # One whose stimulus can't be recorded after a verified off still writes the
    # end record, and lets go of the claims it took.
    clock.sleep(RETRY_S)
    item = timer_item(
        book,
        [],
        stamps=Failing(log, "stimulus"),
        turn_off=FakeTurnOff(log, ["off"]),
    )
    with pytest.raises(RuntimeError, match="no stimulus"):
        item(FakeCtx())
    assert [a.result for a in item.attempts] == ["off"]
    assert log.kinds()[-1] == "end record"
    turn_on(book, "op-2", 1)
    clock.sleep(1)
    assert [c.channel for c in book.claim_due()] == ["CH1"]


@pytest.mark.parametrize("timer_s", [60, "none"])
def test_a_stopped_loop_plans_no_new_timer(tmp_path, timer_s):
    """Once the loop has exited nothing would send a timed OFF, so no commit
    plans a timer, not even "none"; what stands still ends at a verified OFF."""
    clock = FakeClock()
    book = make_book(tmp_path, clock)
    turn_on(book, "A", 60)
    assert not book.is_stopped()
    book.stopped()
    assert book.is_stopped()
    with pytest.raises(TimerStopped):
        book.plan(["CH1"], timer_s)
    mark = book.before_off("CH1")
    assert book.verified_off("CH1", mark) and standing(book) == []
