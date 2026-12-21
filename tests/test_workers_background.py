"""Recurring background items in the worker (``schedule_background``): the scope's arm
watch polls the unit between calls, behind them in the queue, and ``ctx.poison``.

A FakeDriver over the simulated 2230 port of ``test_workers_health``, on a fake clock:
a background item falls due on the worker's clock, which each test moves on by hand.
The worker notices within one interval of real time, since it waits on its queue for
the next item's due time. A check that something did *not* happen waits a little
longer than that.
"""

import asyncio
import queue
import threading

import pytest
from test_workers_health import (
    CH1,
    PROMPT,
    WAIT_S,
    Rig,
    query,
    turning_off,
    wait_for,
    wait_until,
)

from beamfind.effects import Effect
from beamfind.transports.base import AmbiguousIO, DeviceGone, TransportError
from beamfind.workers import Health, InstrumentWorker, Refused

pytestmark = pytest.mark.anyio

KEY = "watch"
# Longer than any wait the worker makes in these tests (their intervals are 0.25 s at
# most), so a background item that was due would have run.
QUIET_S = 0.4
VOLTAGE = b"VOLTAGE?\n"
DISPLAY = b'DISPLAY:TEXT "armed"\n'


@pytest.fixture
async def make_rig(tmp_path, unit_config):
    rigs: list[Rig] = []

    def make(*, start: bool = True, **options) -> Rig:
        journal_dir = tmp_path / f"rig{len(rigs)}"
        journal_dir.mkdir()
        rig = Rig(journal_dir, unit_config(), **options)
        rigs.append(rig)
        if start:
            rig.worker.start()
        return rig

    yield make
    for rig in rigs:
        await rig.worker.stop(drain_s=WAIT_S)
        thread = rig.worker._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, WAIT_S)
            assert not thread.is_alive()


class Poller:
    """A background sequence: it records the worker's clock and appends ``"poll"`` to
    ``order`` each time it runs, reads the voltage (unless ``entry`` is None), and
    returns True."""

    def __init__(self, rig: Rig, entry: str | None = "source.voltage") -> None:
        self.rig = rig
        self.entry = entry
        self.times: list[float] = []
        self.order: list[str] = []

    def __call__(self, ctx) -> bool:
        self.times.append(self.rig.clock.now)
        self.order.append("poll")
        if self.entry is not None:
            ctx.query(self.entry)
        return True


async def schedule(rig: Rig, fn, *, interval_s: float = 0.25, key: str = KEY) -> None:
    """Schedule ``fn`` from inside a sequence, as a driver's call does."""

    def scheduling(ctx) -> None:
        rig.worker.schedule_background(key, fn, interval_s=interval_s, deadline_s=2.0)

    await rig.run(scheduling)


async def tick(rig: Rig, seconds: float, runs: list, expected: int) -> None:
    """Move the worker's clock on and wait for the ``expected``-th run."""
    rig.clock.now += seconds
    await wait_until(lambda: len(runs) == expected)


async def quiet(rig: Rig, seconds: float = 1.0) -> None:
    """Move the worker's clock on, and give the worker time to run anything due."""
    rig.clock.now += seconds
    await asyncio.sleep(QUIET_S)
    await rig.idle()


def dropped(rig: Rig, key: str = KEY):
    """Whether ``key`` has no schedule now, for ``wait_until``."""
    return lambda: not rig.worker.background_scheduled(key)


class Drops:
    """An on_drop that records each reason, and the thread it was called on."""

    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.threads: list[str] = []

    def __call__(self, why: str) -> None:
        self.reasons.append(why)
        self.threads.append(threading.current_thread().name)


async def test_background_runs_between_calls(make_rig):
    rig = make_rig()
    await rig.initialize()
    poller = Poller(rig)
    start = rig.clock.now
    await schedule(rig, poller)
    # About four times a second of the worker's clock while idle, never sooner.
    for n in range(1, 5):
        await tick(rig, 0.25, poller.times, n)
    assert poller.times == [start + 0.25 * n for n in range(1, 5)]
    rig.clock.now += 0.2
    await asyncio.sleep(QUIET_S)
    assert len(poller.times) == 4
    await tick(rig, 0.05, poller.times, 5)

    # A call submitted while the next poll is due runs first.
    order = poller.order
    order.clear()
    entered, release = threading.Event(), threading.Event()

    def held(ctx) -> None:
        order.append("held")
        entered.set()
        assert release.wait(WAIT_S)

    first = asyncio.create_task(rig.run(held))
    await wait_for(entered)
    rig.clock.now += 1.0  # the poll falls due while the call runs
    second = asyncio.create_task(rig.run(lambda ctx: order.append("call")))
    await wait_until(lambda: rig.worker.state.queued == 1)
    release.set()
    await first
    await second
    await wait_until(lambda: "poll" in order)
    assert order == ["held", "call", "poll"]


async def test_a_call_queued_as_a_poll_falls_due_goes_first(make_rig):
    """The worker's wait on its queue has just timed out with a poll due when a
    turn-off is queued: the turn-off still runs first, since the poll is claimed
    under the lock that submitters queue under, and only with nothing queued."""
    rig = make_rig()
    await rig.initialize()
    order: list[str] = []
    reached, release = threading.Event(), threading.Event()
    due: list[float] = []  # once set, the first timeout at or after it pauses
    get = rig.worker._queue.get

    def pausing(block=True, timeout=None):
        try:
            return get(block, timeout)
        except queue.Empty:
            if due and rig.clock.now >= due[0] and not reached.is_set():
                reached.set()
                assert release.wait(WAIT_S)
            raise

    rig.worker._queue.get = pausing

    def poll(ctx) -> bool:
        order.append("poll")
        return True

    await schedule(rig, poll)
    due.append(rig.clock.now + 0.25)
    rig.clock.now += 0.25
    await wait_for(reached)  # timed out, with the poll due
    call = asyncio.create_task(rig.safe(lambda ctx: order.append("turn-off")))
    await wait_until(lambda: rig.worker.state.queued == 1)
    release.set()
    await call
    await wait_until(lambda: "poll" in order)
    assert order == ["turn-off", "poll"]


@pytest.mark.parametrize("change", ["cancelled", "replaced"])
@pytest.mark.parametrize("when", ["before", "during"])
async def test_a_poll_cancelled_or_replaced_runs_no_more(
    make_rig, monkeypatch, change, when
):
    """Cancelled or replaced after the worker claimed the poll but before it
    started, the poll doesn't run; while it runs, it finishes. Either way the old
    schedule never runs again, and a replacement runs on its own schedule."""
    reached, release = threading.Event(), threading.Event()
    original = InstrumentWorker._check_health

    def pausing(self, item, ctx):
        if when == "before" and item.background is not None and not reached.is_set():
            reached.set()
            assert release.wait(WAIT_S)
        return original(self, item, ctx)

    monkeypatch.setattr(InstrumentWorker, "_check_health", pausing)
    rig = make_rig()
    await rig.initialize()
    runs: list[str] = []

    def old(ctx) -> bool:
        runs.append("old")
        if when == "during":
            reached.set()
            assert release.wait(WAIT_S)
        ctx.query("source.voltage")
        return True

    replacement = Poller(rig, None)
    await schedule(rig, old)
    mark = len(rig.device.received)
    rig.clock.now += 0.25
    await wait_for(reached)
    if change == "cancelled":
        rig.worker.cancel_background(KEY)
    else:
        rig.worker.schedule_background(
            KEY, replacement, interval_s=0.25, deadline_s=2.0
        )
    release.set()
    await rig.idle()
    if when == "before":
        assert runs == [] and rig.device.received[mark:] == []
    else:  # it finished
        await wait_until(lambda: rig.device.received[mark:] == [VOLTAGE])
        assert runs == ["old"]
    if change == "replaced":
        await tick(rig, 0.25, replacement.times, 1)
    await quiet(rig)
    assert runs == ([] if when == "before" else ["old"])
    assert rig.worker.background_scheduled(KEY) is (change == "replaced")


async def test_background_scheduled_from_another_thread_wakes_the_worker(make_rig):
    """Scheduled from the event loop, with the worker waiting on its queue with no
    timeout (no idle hand-back poll), the item still runs when it falls due."""
    rig = make_rig()
    await rig.initialize()
    poller = Poller(rig)
    rig.worker.schedule_background(KEY, poller, interval_s=0.25, deadline_s=2.0)
    await tick(rig, 0.25, poller.times, 1)


@pytest.mark.parametrize("ending", [False, None, "raises"])
async def test_background_stops_when_fn_returns_false(make_rig, ending):
    """Only True keeps the schedule: False stops it, and so does anything else, a
    sequence that raised included. The worker goes on serving."""
    rig = make_rig()
    await rig.initialize()
    answers = iter([True, True, ending])
    runs: list[float] = []

    def poll(ctx) -> object:
        runs.append(rig.clock.now)
        ctx.query("source.voltage")
        answer = next(answers)
        if answer == "raises":
            raise RuntimeError("a bug in the poll")
        return answer

    await schedule(rig, poll)
    for n in range(1, 4):
        await tick(rig, 0.25, runs, n)
    await wait_until(dropped(rig))
    await quiet(rig)
    assert len(runs) == 3
    if ending == "raises":
        assert rig.worker.state.last_error == f"{KEY}: RuntimeError: a bug in the poll"
    assert await rig.run(query("source.voltage")) == "5"


@pytest.mark.parametrize("event", ["generation", "escalation", "recovery"])
async def test_background_dropped_on_generation_and_quarantine(make_rig, event):
    """A new connection generation drops the schedule as it opens, even with the
    unit OK (a bench_safe that reopened a stale connection); so does a quarantine,
    even one a
    verified off ends on the same connection (bench_safe's escalation), and one
    recovery decides."""
    rig = make_rig()
    await rig.initialize()
    state = rig.worker.state
    generation = state.generation
    poller = Poller(rig)
    await schedule(rig, poller)
    await tick(rig, 0.25, poller.times, 1)
    if event == "generation":
        rig.device.gone = True  # unplugged and plugged back in: the descriptor is stale
        rig.device.gone = False
        assert (await rig.safe(turning_off)).value == "off"  # reopened once
        assert state.health is Health.OK and state.generation == generation + 1
        # Dropped as the new connection opened, before anything else ran.
        assert not rig.worker.background_scheduled(KEY)
        await rig.run(lambda ctx: None)  # on_connect, on the new connection
    elif event == "escalation":
        during = Poller(rig)

        def escalating(ctx):
            if not ctx.identity_delegated:
                ctx.query("instrument.combine")  # never answered: ambiguous I/O
            else:  # quarantined now: a schedule made now is dropped at once
                rig.worker.schedule_background(
                    "during", during, interval_s=0.25, deadline_s=2.0
                )
            return turning_off(ctx)

        assert (await rig.safe(escalating)).value == "off"
        # The verified off ended the quarantine, on the same connection.
        assert state.health is Health.OK and state.generation == generation
    else:
        await rig.quarantine()
        assert not rig.worker.background_scheduled(KEY)
        assert await rig.safe() == "off"
        assert state.health is Health.OK
    mark = len(rig.device.received)
    await quiet(rig)
    assert rig.device.received[mark:] == []
    assert len(poller.times) == 1
    assert not rig.worker.background_scheduled(KEY)
    if event == "escalation":
        assert not rig.worker.background_scheduled("during")
        assert during.times == []


async def test_background_claims_no_lease_and_collects_no_errors(make_rig):
    """No admission (a lease held elsewhere doesn't stop it), and no error queue
    read after its own queries: an item policy, which its sends don't undo."""

    def refuse(authority, unit):
        raise Refused("another session holds the lease")

    rig = make_rig(admit=refuse)
    await rig.initialize()
    rig.driver.error_query = "system.error"
    poller = Poller(rig)

    def skipping_then_reading(ctx) -> object:
        ctx.skip_error_collection()  # undone by the next send, for any other item
        return poller(ctx)

    await schedule(rig, skipping_then_reading)
    mark, calls = len(rig.device.received), len(rig.driver.calls)
    for n in range(1, 3):
        await tick(rig, 0.25, poller.times, n)
    await rig.idle()
    assert rig.device.received[mark:] == [VOLTAGE, VOLTAGE]
    assert "collect_errors" not in rig.driver.calls[calls:]
    assert rig.calls_to("admit") == [] and rig.calls_to("finished") == []
    # Its commands are audited as the worker's own, with no session.
    audited = [
        r for r in rig.journal.recent_audit(50) if r.get("command") == "VOLTAGE?"
    ]
    assert len(audited) == 2 and all(r["session_id"] is None for r in audited)
    # An ordinary read does read the error queue after it.
    await rig.run(query("source.voltage"))
    assert rig.device.received[-2:] == [VOLTAGE, b"SYSTEM:ERROR?\n"]


async def test_a_background_item_sends_no_marked_form(make_rig):
    """A background item can't commit, so an ENERGIZE or DESTRUCTIVE set form is
    refused before any I/O, and the schedule ends; a CONFIGURE write still goes
    out (an arm's clean-up at the lease's end needs it)."""
    rig = make_rig()
    await rig.initialize()
    runs: list[str] = []
    refusals: list[str] = []

    def writing(ctx) -> bool:
        runs.append("ran")
        ctx.send("display.text", {"text": "armed"})
        try:
            ctx.send("output.state", {"state": True})
        except Refused as e:
            refusals.append(e.reason)
            raise
        return True

    await schedule(rig, writing)
    mark = len(rig.device.received)
    rig.clock.now += 0.25
    await wait_until(lambda: runs)
    await quiet(rig)
    assert rig.device.received[mark:] == [DISPLAY]
    assert refusals == [
        "OUTPUT is ENERGIZE: a background item can't commit, so it never sends it"
    ]
    await wait_until(dropped(rig))


async def test_poison_enters_recovery_before_any_send(make_rig):
    """A reply the driver can't make sense of: ``ctx.poison`` raises AmbiguousIO
    naming the command, and nothing more is sent (no clean-up, no error queue)
    before the driver's recover, the only I/O after it."""
    rig = make_rig()
    await rig.initialize()
    rig.driver.error_query = "system.error"
    mark, calls = len(rig.device.received), len(rig.driver.calls)
    clears = rig.ports[-1].clear_calls

    def garbled(ctx):
        reply = ctx.query("source.voltage")
        try:
            ctx.poison(f"VOLTAGE? read {reply!r}, which isn't a known state")
        finally:
            with ctx.cleanup():
                ctx.send("system.local")  # skipped: the transport needs recovery

    with pytest.raises(AmbiguousIO) as raised:
        await rig.run(garbled)
    error = raised.value
    assert rig.device.received[mark:] == [VOLTAGE]
    assert error.command == "VOLTAGE?"
    assert "VOLTAGE? read '5', which isn't a known state" in str(error)
    assert rig.driver.recovered == [error]
    assert rig.driver.calls[calls:] == ["recover"]
    assert rig.ports[-1].clear_calls == clears + 1  # recover's clear
    notes = "\n".join(error.__notes__)
    assert "clean-up skipped" in notes
    assert "command in flight: VOLTAGE?" in notes
    assert rig.worker.state.health is Health.OK  # recover's answer


async def test_poison_gives_the_transport_its_reason(make_rig):
    """The poisoned transport refuses I/O giving ``poison``'s reason."""
    rig = make_rig()
    await rig.initialize()
    reason = "VOLTAGE? read '5', which isn't a known state"
    refused: list[str] = []

    def garbled(ctx):
        ctx.query("source.voltage")
        try:
            ctx.poison(reason)
        except AmbiguousIO:
            try:
                ctx.transport.read_stb(ctx.deadline)
            except TransportError as e:
                refused.append(str(e))
            raise

    with pytest.raises(AmbiguousIO):
        await rig.run(garbled)
    assert refused == [f"needs recovery: {reason}"]


async def test_poison_after_the_commit_leaves_the_outcome_unknown(make_rig):
    """A poisoned reply is a fault like any ambiguous I/O: after the commit, the
    outcome is unknown, even if the sequence carries on and says it's done."""
    rig = make_rig()
    await rig.initialize()

    def carrying_on(ctx) -> None:
        ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        reply = ctx.query("source.voltage")
        try:
            ctx.poison(f"VOLTAGE? read {reply!r}, which isn't a known state")
        except AmbiguousIO:
            pass
        ctx.set_outcome("done")

    await rig.run(carrying_on, authority=PROMPT, writes=True)
    [op] = rig.journal.operations()
    assert op["status"] == "unknown"
    assert len(rig.driver.recovered) == 1


@pytest.mark.parametrize("cause", ["timeout", "poison", "swallowed"])
@pytest.mark.parametrize("answer", [Health.OK, Health.QUARANTINED])
async def test_background_ambiguous_io_recovers_like_any_item(make_rig, cause, answer):
    """A poll whose read goes unanswered, or whose reply it poisons, goes through the
    driver's recover, whose answer is the health; the schedule ends either way, even
    for a poll that catches the error and returns True, and nothing is sent but
    recovery's."""
    rig = make_rig()
    await rig.initialize()

    def recover(ctx, error):
        if answer is Health.OK:
            ctx.transport.clear(ctx.deadline)
        return answer

    rig.driver.hooks["recover"] = recover
    runs: list[float] = []

    def poll(ctx) -> bool:
        runs.append(rig.clock.now)
        if cause == "poison":
            ctx.query("source.voltage")
            ctx.poison("VOLTAGE? read a reply that isn't a known state")
        try:
            ctx.query("instrument.combine")  # never answered
        except AmbiguousIO:
            if cause != "swallowed":
                raise
        return True

    await schedule(rig, poll)
    mark, opened = len(rig.device.received), len(rig.transports)
    await tick(rig, 0.25, runs, 1)
    await wait_until(lambda: len(rig.driver.recovered) == 1)
    await rig.idle()
    state = rig.worker.state
    assert isinstance(rig.driver.recovered[0], AmbiguousIO)
    assert state.health is answer
    assert state.connected is (answer is Health.OK)
    if cause != "swallowed":
        assert state.last_error is not None
        assert state.last_error.startswith(f"{KEY}: AmbiguousIO")
    await wait_until(dropped(rig))
    sent = VOLTAGE if cause == "poison" else b"INSTRUMENT:COMBINE?\n"
    await quiet(rig)
    assert len(runs) == 1
    assert rig.device.received[mark:] == [sent]
    assert len(rig.transports) == opened  # nothing reopened for it


@pytest.mark.parametrize("answer", [Health.OK, Health.QUARANTINED])
async def test_a_poll_raising_ambiguous_io_itself_is_recovered(make_rig, answer):
    """AmbiguousIO the poll raises itself, not through the transport (which
    poisons itself): the worker poisons the transport, naming it, and the driver's
    recover runs and decides the health, as after any ambiguous I/O."""
    rig = make_rig()
    await rig.initialize()

    def recover(ctx, error):
        if answer is Health.OK:
            ctx.transport.clear(ctx.deadline)
        return answer

    rig.driver.hooks["recover"] = recover
    drops = Drops()

    def poll(ctx) -> bool:
        ctx.query("source.voltage")
        raise AmbiguousIO("read", "VOLTAGE?", "the reply was cut short")

    rig.worker.schedule_background(
        KEY, poll, interval_s=0.25, deadline_s=2.0, on_drop=drops
    )
    mark = len(rig.device.received)
    rig.clock.now += 0.25
    await wait_until(lambda: len(rig.driver.recovered) == 1)
    await wait_until(dropped(rig))
    await quiet(rig)
    [error] = rig.driver.recovered
    assert isinstance(error, AmbiguousIO) and "the reply was cut short" in str(error)
    assert rig.worker.state.health is answer
    assert rig.device.received[mark:] == [VOLTAGE]
    assert len(drops.reasons) == 1


async def test_cancel_background_is_idempotent(make_rig):
    """Cancelling a key with no schedule does nothing; a poll running when it is
    cancelled finishes, and doesn't run again."""
    rig = make_rig()
    await rig.initialize()
    rig.worker.cancel_background(KEY)  # nothing scheduled
    runs: list[str] = []
    entered, release = threading.Event(), threading.Event()

    def slow(ctx) -> bool:
        runs.append("start")
        entered.set()
        assert release.wait(WAIT_S)
        ctx.query("source.voltage")
        runs.append("end")
        return True

    await schedule(rig, slow)
    rig.clock.now += 0.25
    await wait_for(entered)
    mark = len(rig.device.received)
    rig.worker.cancel_background(KEY)
    rig.worker.cancel_background(KEY)
    release.set()
    await wait_until(lambda: runs == ["start", "end"])
    await rig.idle()
    assert rig.device.received[mark:] == [VOLTAGE]  # it finished after the cancel
    assert not rig.worker.background_scheduled(KEY)
    await quiet(rig)
    assert runs == ["start", "end"]


@pytest.mark.parametrize("gone", ["stale", "unplugged"])
async def test_background_on_a_gone_device_is_dropped_with_no_reopen(
    make_rig, monkeypatch, gone
):
    """A background item never reopens: on a stale descriptor (a replug while idle)
    its first command finds the device gone, nothing reaches the device, and the
    schedule ends; on a device already found gone, it never runs or opens. It never
    reaches the stale-connection reopen that bench_safe's items get."""
    reached: list[str] = []
    for name in ("_stale", "_reopen_stale"):
        original = getattr(InstrumentWorker, name)

        def recording(self, item, *args, _original=original):
            reached.append(item.label)
            return _original(self, item, *args)

        monkeypatch.setattr(InstrumentWorker, name, recording)
    rig = make_rig()
    await rig.initialize()
    poller = Poller(rig)
    await schedule(rig, poller)
    if gone == "stale":
        rig.device.gone = True  # unplugged and plugged back in
        rig.device.gone = False
    else:
        rig.device.gone = True  # unplugged, and found gone by a call
        with pytest.raises(DeviceGone):
            await rig.run(query("source.voltage"))
        assert not rig.worker.background_scheduled(KEY)
    mark, opened = len(rig.device.received), len(rig.transports)
    rig.clock.now += 0.25
    if gone == "stale":
        await wait_until(lambda: len(poller.times) == 1)
    await wait_until(dropped(rig))
    await quiet(rig)
    # First what W breaks: a route "none" call reopens once before any send has
    # returned, so a background item past the guard would reopen too.
    assert KEY not in reached
    assert len(rig.transports) == opened
    state = rig.worker.state
    assert len(poller.times) == (1 if gone == "stale" else 0)
    assert state.health is Health.ABSENT and not state.connected
    assert rig.device.received[mark:] == []


@pytest.mark.parametrize("unit", ["absent", "not-set-up"])
async def test_background_on_a_unit_not_ready_never_sets_it_up(make_rig, unit):
    """On a unit that isn't open, identified, set up and OK, the schedule is dropped:
    a background item never opens, identifies or runs on_connect."""
    rig = make_rig()
    if unit == "not-set-up":

        def failing(ctx):
            raise RuntimeError("on_connect failed")

        rig.driver.hooks["on_connect"] = failing
        await rig.initialize()  # identified and OK, read-only until on_connect runs
        assert rig.worker.state.health is Health.OK
    calls, opened = len(rig.driver.calls), len(rig.transports)
    mark = len(rig.device.received)
    poller = Poller(rig)
    rig.worker.schedule_background(KEY, poller, interval_s=0.25, deadline_s=2.0)
    await quiet(rig, 0.25)
    assert rig.device.received[mark:] == []
    assert poller.times == []
    await wait_until(dropped(rig))
    assert len(rig.transports) == opened
    assert not {"identify", "on_connect"} & set(rig.driver.calls[calls:])


async def test_scheduling_a_key_again_replaces_it(make_rig):
    rig = make_rig()
    await rig.initialize()
    first, second, other = Poller(rig), Poller(rig, None), Poller(rig, None)
    await schedule(rig, first)
    await schedule(rig, other, key="other")
    await schedule(rig, second, interval_s=0.5)
    await tick(rig, 0.25, other.times, 1)
    await tick(rig, 0.25, second.times, 1)
    await wait_until(lambda: len(other.times) == 2)
    assert first.times == []


async def test_background_dropped_on_drain(make_rig):
    """A drain ends every schedule, and none is taken while draining; bench_safe
    still runs."""
    rig = make_rig()
    await rig.initialize()
    poller = Poller(rig)
    await schedule(rig, poller)
    rig.worker.drain()
    assert not rig.worker.background_scheduled(KEY)
    rig.worker.schedule_background(KEY, poller, interval_s=0.25, deadline_s=2.0)
    assert not rig.worker.background_scheduled(KEY)
    await quiet(rig)
    assert poller.times == []
    assert (await rig.safe(turning_off)).value == "off"


@pytest.mark.parametrize("value", [0, -1.0, float("inf"), float("nan"), True, "1"])
async def test_schedule_background_checks_its_numbers(make_rig, value):
    rig = make_rig()
    for name in ("interval_s", "deadline_s"):
        numbers = {"interval_s": 0.25, "deadline_s": 2.0} | {name: value}
        with pytest.raises(ValueError, match=name):
            rig.worker.schedule_background(KEY, Poller(rig), **numbers)
    assert not rig.worker.background_scheduled(KEY)


async def test_a_background_deadline_is_at_most_the_workers_own_items(make_rig):
    """Its deadline is at most the 30 s the worker's own items get."""
    rig = make_rig()
    await rig.initialize()
    with pytest.raises(ValueError, match="deadline_s is at most 30 s"):
        rig.worker.schedule_background(
            KEY, Poller(rig), interval_s=0.25, deadline_s=30.5
        )
    assert not rig.worker.background_scheduled(KEY)
    rig.worker.schedule_background(KEY, Poller(rig), interval_s=0.25, deadline_s=30.0)
    assert rig.worker.background_scheduled(KEY)


async def test_a_long_interval_never_stops_the_worker(make_rig):
    """An interval longer than the longest wait the platform allows (with no idle
    hand-back poll to cut it short) doesn't end the worker's thread: each wait on
    its queue is capped, and worked out again when it ends."""
    rig = make_rig()
    await rig.initialize()
    await schedule(rig, Poller(rig), interval_s=threading.TIMEOUT_MAX * 100)
    reply = await asyncio.wait_for(rig.run(query("source.voltage")), WAIT_S)
    assert reply == "5"
    assert rig.worker._thread is not None and rig.worker._thread.is_alive()


async def test_the_queue_wait_is_the_hand_back_poll_or_the_next_item_due(make_rig):
    """With no background item the worker waits on its queue for the hand-back
    poll, as before; with one, until it falls due, if that's sooner."""
    rig = make_rig(start=False)
    worker = rig.worker
    worker._hand_back_poll_s = 5.0
    waits: list[float | None] = []
    get = worker._queue.get

    def recording(block=True, timeout=None):
        waits.append(timeout)
        return get(block, timeout)

    worker._queue.get = recording
    worker.start()
    await rig.initialize()
    assert set(waits) == {5.0}
    waits.clear()
    await schedule(rig, Poller(rig, None), interval_s=10.0, key="slow")
    await wait_until(lambda: len(waits) >= 2)
    assert waits[-1] == 5.0  # the hand-back poll comes first
    await schedule(rig, Poller(rig, None), interval_s=0.25)
    await wait_until(lambda: 0.25 in waits)
    assert set(waits[: waits.index(0.25)]) == {5.0}


# How each way the worker drops a schedule begins its reason.
DROP_REASONS = {
    "generation": "a new connection was opened",
    "health": "supply is quarantined",
    "drain": "the service is restarting",
    "not-ready": "the instrument isn't open, identified, set up and OK",
    "fault": "it raised AmbiguousIO",
    "raised": "it raised RuntimeError: a bug in the poll",
    "absent": "supply is absent",
}


@pytest.mark.parametrize("reason", list(DROP_REASONS))
async def test_on_drop_is_called_once_for_each_drop(make_rig, reason):
    """Each way the worker drops a schedule reports it to on_drop, once, with a
    short reason, on the worker's thread."""
    says = DROP_REASONS[reason]
    rig = make_rig()
    drops = Drops()
    if reason == "not-ready":

        def failing(ctx):
            raise RuntimeError("on_connect failed")

        rig.driver.hooks["on_connect"] = failing

    def poll(ctx) -> bool:
        if reason == "fault":
            ctx.query("instrument.combine")  # never answered; recover says OK
        elif reason == "raised":
            raise RuntimeError("a bug in the poll")
        return True

    if reason != "absent":
        await rig.initialize()
    rig.worker.schedule_background(
        KEY, poll, interval_s=0.25, deadline_s=2.0, on_drop=drops
    )
    if reason == "generation":
        rig.device.gone = True  # unplugged and plugged back in
        rig.device.gone = False
        assert (await rig.safe(turning_off)).value == "off"  # reopened once
    elif reason == "health":
        await rig.quarantine()
    elif reason == "drain":
        rig.worker.drain()
    else:
        rig.clock.now += 0.25
    await wait_until(lambda: drops.reasons)
    await quiet(rig)
    [why] = drops.reasons
    assert why.startswith(says)
    assert drops.threads == ["worker-supply"]
    assert not rig.worker.background_scheduled(KEY)


@pytest.mark.parametrize("ending", ["returns-false", "cancelled", "replaced"])
async def test_on_drop_is_not_called_when_its_owner_ends_it(make_rig, ending):
    """A sequence that stops its schedule, a cancel and a replacement aren't the
    worker's drops."""
    rig = make_rig()
    await rig.initialize()
    drops = Drops()
    runs: list[float] = []

    def poll(ctx) -> bool:
        runs.append(rig.clock.now)
        return ending != "returns-false"

    rig.worker.schedule_background(
        KEY, poll, interval_s=0.25, deadline_s=2.0, on_drop=drops
    )
    if ending == "returns-false":
        await tick(rig, 0.25, runs, 1)
        await wait_until(dropped(rig))
    elif ending == "cancelled":
        rig.worker.cancel_background(KEY)
    else:
        rig.worker.schedule_background(
            KEY, Poller(rig, None), interval_s=0.25, deadline_s=2.0
        )
    await quiet(rig)
    assert drops.reasons == []


async def test_a_failing_on_drop_is_logged_and_the_worker_goes_on(make_rig, caplog):
    rig = make_rig()
    await rig.initialize()

    def failing(why: str) -> None:
        raise RuntimeError("a bug in on_drop")

    rig.worker.schedule_background(
        KEY, Poller(rig), interval_s=0.25, deadline_s=2.0, on_drop=failing
    )
    rig.worker.drain()  # drops it; bench_safe's items are still taken
    await wait_until(
        lambda: any("on_drop failed" in r.getMessage() for r in caplog.records)
    )
    assert (await rig.safe(turning_off)).value == "off"
    assert rig.worker._thread is not None and rig.worker._thread.is_alive()
