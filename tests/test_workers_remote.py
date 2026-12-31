"""The worker's side of remote while held (Task 31; Design 5.2): the remote record,
remote_hold, the hand-back item, the framing that isn't the caller's write, and the
takeover notice. A FakeDriver over a FakeTransport, with the test's own ``hold`` and
``on_taken_back``."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import FakeDriver, FakeTransport
from test_workers import PROMPT_A, READER, SAFE, WAIT_S, wait_for, wait_until

from beamfind.catalog.model import load_catalog
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.journal import Journal, public_id
from beamfind.leases import UNUSABLE_FILE
from beamfind.transports.base import AmbiguousIO, DeviceGone
from beamfind.workers import (
    HOLD_LOOKUP_S,
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    Health,
    InstrumentWorker,
    Priority,
)

pytestmark = pytest.mark.anyio

NO_ERROR = '0, "No error"'


@pytest.fixture
async def make_worker(tmp_path, unit_config):
    """A started, initialized worker whose ``hold`` is ``rig.hold`` ("held" to begin
    with) and whose ``finished`` calls are in ``rig.finishes``."""
    rigs = []

    def make(*, poll=None, finished=None, on_taken_back=None, try_hold=None, hold=None):
        directory = tmp_path / str(len(rigs))
        directory.mkdir()
        rig = SimpleNamespace(
            hold="held",
            startup=None,
            finishes=[],
            driver=FakeDriver(),
            transport=FakeTransport({"SYSTEM:ERROR?": NO_ERROR, "VOLTAGE?": "1"}),
            journal=Journal(directory),
        )

        def ended(authority, unit, wrote, *, label, stimulus_wall):
            rig.finishes.append((authority, unit, wrote))
            if finished is not None:
                finished(rig)

        # Start-up's own remote_hold, as its snapshot sees it.
        rig.driver.hooks["snapshot"] = lambda ctx: setattr(
            rig, "startup", ctx.remote_hold()
        )
        rig.worker = InstrumentWorker(
            unit_config(),
            rig.driver,
            lambda: rig.transport,
            load_catalog(Keithley2230.catalog_path()),
            rig.journal,
            admit=lambda authority, unit, *, label: None,
            authorize=lambda *args, **kwargs: None,
            finished=ended,
            on_generation=lambda *args: None,
            hold=hold or (lambda unit: rig.hold),
            on_taken_back=on_taken_back or (lambda unit, detail: []),
            hand_back_poll_s=poll,
            try_hold=try_hold,
            kernel_log=lambda *args: [],
        )
        rig.worker.start()
        rigs.append(rig)
        rig.worker.initialize()
        return rig

    yield make
    for rig in rigs:
        rig.transport.release_all()
        assert await rig.worker.stop(5)


async def run(rig, fn, *, authority=PROMPT_A, writes=True, priority=Priority.NORMAL):
    return await rig.worker.submit(
        fn,
        label="test",
        authority=authority,
        writes=writes,
        deadline_s=5,
        priority=priority,
    )


async def settle(rig):
    """Everything queued before now has run (this item reads nothing itself)."""
    await run(rig, lambda ctx: None, writes=False, priority=Priority.JOB)


def held(ctx) -> None:
    ctx.record_remote("held")


async def test_record_remote_and_its_time(make_worker):
    rig = make_worker()

    def record(ctx):
        ctx.record_remote("held")
        since = ctx.unit.remote_since
        ctx.record_remote("held")
        return since

    since = await run(rig, record)
    assert rig.worker.state.remote == "held"
    assert rig.worker.state.remote_since == since
    assert abs(time.time() - since) < 5


async def test_remote_hold(make_worker):
    rig = make_worker()

    def hold(ctx):
        return ctx.remote_hold()

    # A session's write sees the hold; start-up (no session, no write) never does.
    assert await run(rig, hold) == "held"
    assert rig.startup == "free"
    # A read sees it only on a unit already in remote under a hold as it began.
    rig.worker.state.remote = "local"
    assert await run(rig, hold, authority=READER, writes=False) == "free"
    rig.worker.state.remote = "held"
    assert await run(rig, hold, authority=READER, writes=False) == "held"
    # bench_safe never takes remote for a hold.
    rig.worker.state.remote = "local"
    assert await run(rig, hold, authority=SAFE) == "free"
    rig.hold = "taken_back"
    for authority, writes in [(PROMPT_A, True), (READER, False), (SAFE, True)]:
        assert await run(rig, hold, authority=authority, writes=writes) == "taken_back"


async def test_hand_back_after_the_last_hold_ends(make_worker):
    rig = make_worker(finished=lambda rig: setattr(rig, "hold", "free"))
    await run(rig, held)
    await settle(rig)
    assert rig.driver.calls.count("hand_back") == 1
    assert rig.transport.sent == ["SYSTEM:LOCAL"]
    assert rig.worker.state.remote == "local"
    assert not await asyncio.to_thread(rig.worker.request_hand_back)


@pytest.mark.parametrize(
    "condition", ["held", "quarantined", "closed", "draining", "poisoned"]
)
async def test_no_hand_back_while_held_or_unreachable(make_worker, condition):
    rig = make_worker()
    await run(rig, held)
    if condition == "quarantined":
        rig.worker.state.health = Health.QUARANTINED
    elif condition == "closed":
        # The device went away during a call: the worker closed the transport.
        rig.transport.fail_next("VOLTAGE?", DeviceGone("unplugged"))
        with pytest.raises(DeviceGone):
            await run(rig, lambda ctx: ctx.query("source.voltage"), writes=False)
    elif condition == "draining":
        rig.worker.drain()
    elif condition == "poisoned":
        rig.transport.poisoned = True
    rig.hold = "held" if condition == "held" else "free"
    sent = list(rig.transport.sent)
    assert not await asyncio.to_thread(rig.worker.request_hand_back)
    assert rig.worker.state.queued == 0 and rig.worker.state.busy is None
    assert rig.transport.sent == sent
    assert "hand_back" not in rig.driver.calls
    assert rig.transport.opened == 1


@pytest.mark.parametrize("changes", ["hold", "connection"])
async def test_hand_back_is_queued_once_and_checks_again(make_worker, changes):
    """Queued once behind a blocked item; when it runs, a hold that came back, or a
    connection the item lost, means it sends nothing and reads no error queue."""
    rig = make_worker()
    await run(rig, held)
    entered, release = threading.Event(), threading.Event()
    rig.driver.error_query = "system.error"
    if changes == "connection":
        rig.transport.fail_next("VOLTAGE?", DeviceGone("unplugged"))

    def blocked(ctx):
        entered.set()
        assert release.wait(5)
        if changes == "connection":
            ctx.query("source.voltage")  # the device has gone: the worker closes it

    task = asyncio.create_task(run(rig, blocked, writes=False))
    try:
        await wait_for(entered)
        rig.hold = "free"
        assert await asyncio.to_thread(rig.worker.request_hand_back)
        assert not await asyncio.to_thread(rig.worker.request_hand_back)
        if changes == "hold":
            rig.hold = "held"
    finally:
        release.set()
        if changes == "connection":
            with pytest.raises(DeviceGone):
                await task
        else:
            await task
    await wait_until(
        lambda: rig.worker.state.queued == 0 and rig.worker.state.busy is None
    )
    assert "hand_back" not in rig.driver.calls
    assert rig.transport.opened == 1  # never reopened for it
    # Only the blocked item's own error read (none after a lost device).
    expected = ["VOLTAGE?"] if changes == "connection" else ["SYSTEM:ERROR?"]
    assert rig.transport.sent == expected


async def test_idle_poll_hands_back(make_worker):
    rig = make_worker(poll=0.05)
    await run(rig, held)
    rig.hold = "free"  # as a lease expiring with no call
    async with asyncio.timeout(2):
        await wait_until(lambda: rig.worker.state.remote == "local")
    assert rig.driver.calls.count("hand_back") == 1


@pytest.mark.parametrize("health", [Health.OK, Health.QUARANTINED])
async def test_clean_stop_hands_back_even_while_held(make_worker, health):
    rig = make_worker()
    await run(rig, held)
    order = []
    rig.driver.hooks["hand_back"] = lambda ctx: (
        order.append("hand_back"),
        ctx.send("system.local"),
        ctx.record_remote("local"),
    )
    entered, release = threading.Event(), threading.Event()

    def blocked(ctx):
        entered.set()
        assert release.wait(5)
        order.append("blocked")

    first = asyncio.create_task(run(rig, blocked, writes=False))
    await wait_for(entered)
    # bench_safe's item survives the drain, so it runs before the stop's hand-back.
    safe = asyncio.create_task(
        run(
            rig,
            lambda ctx: order.append("safe"),
            authority=SAFE,
            priority=Priority.SAFE,
        )
    )
    await wait_until(lambda: rig.worker.state.queued == 1)
    rig.worker.state.health = health
    stopping = asyncio.create_task(rig.worker.stop(1.0))
    await wait_until(lambda: rig.worker.draining)
    release.set()
    assert await stopping
    await first
    if health is Health.OK:
        await safe
        assert order == ["blocked", "safe", "hand_back"]
        assert rig.transport.sent[-1] == "SYSTEM:LOCAL"
        assert rig.worker.state.remote == "local"
    else:
        with pytest.raises(Exception, match="quarantined"):
            await safe  # not a bench_safe that may run unhealthy: refused
        assert "hand_back" not in order
        assert rig.transport.sent == []


async def test_a_put_back_follows_each_call_once_and_waits_for_the_queue(make_worker):
    """While it stays due there's no try while idle, and none on a unit set aside."""
    rig = make_worker(poll=0.01)
    await settle(rig)
    order, release = [], threading.Event()
    rig.driver.hooks["put_back"] = lambda ctx: order.append("put_back")

    def first(ctx):
        assert release.wait(5)

    begun = asyncio.create_task(run(rig, first))
    await wait_until(lambda: rig.worker.state.busy == "test")
    stop = asyncio.create_task(
        run(
            rig,
            lambda ctx: order.append("stop"),
            authority=SAFE,
            priority=Priority.SAFE,
        )
    )
    call = asyncio.create_task(run(rig, lambda ctx: order.append("call"), writes=False))
    await wait_until(lambda: rig.worker.state.queued == 2)
    release.set()
    await asyncio.gather(begun, stop, call)
    await asyncio.sleep(0.1)  # ten polls
    assert order == ["stop", "call", "put_back"]
    # Nor behind the start-up of a model that nobody has confirmed, nor while the bench file
    # is half changed.
    worker, state = rig.worker, rig.worker.state
    identity, state.identity = state.identity, SimpleNamespace(unconfirmed=True)
    worker._maybe_put_back(SimpleNamespace(startup=True))
    await asyncio.sleep(0.05)
    state.identity, worker._bench_frozen = identity, lambda: True
    await run(rig, lambda ctx: None, writes=False)
    worker._bench_frozen = lambda: False
    # Nor when nobody can say now whether the panel is the user's.
    lookup, worker._lookup_hold = worker._lookup_hold, lambda block: None
    await run(rig, lambda ctx: None, writes=False)
    await asyncio.sleep(0.05)
    worker._lookup_hold = lookup

    def set_aside(ctx):
        state.health = Health.QUARANTINED

    await run(rig, set_aside, writes=False)
    await asyncio.sleep(0.05)
    assert order[3:] == []


@pytest.mark.parametrize("write_body", [False, True])
async def test_framing_is_not_the_callers_write(make_worker, write_body):
    rig = make_worker()

    def frame(ctx):
        with ctx.framing():
            ctx.send("system.remote")
        if write_body:
            ctx.send("source.voltage", {"volts": 1})
        raise ValueError("refused")

    with pytest.raises(ValueError, match="refused"):
        await run(rig, frame)
    await settle(rig)
    assert rig.finishes == [(PROMPT_A, "supply", write_body)]
    commands = [r for r in rig.journal.recent_audit(20) if r["type"] == "command"]
    assert [r["command"] for r in commands] == ["SYSTEM:REMOTE"] + (
        ["VOLTAGE 1"] if write_body else []
    )
    assert {r["session_id"] for r in commands} == {public_id(PROMPT_A.session)}


async def test_no_hold_where_no_hand_back_could_follow(make_worker):
    """remote_hold is "free" in the worker's own recovery and on a connection whose
    on_connect hasn't completed: the hand-back needs one past on_connect, so nothing
    may stay in remote for a hold there."""
    rig = make_worker()
    await run(rig, held)  # left in remote under a hold
    seen = {}

    def recover(ctx, error):
        seen["recover"] = ctx.remote_hold()
        ctx.transport.clear(ctx.deadline)
        return Health.OK

    rig.driver.hooks["recover"] = recover
    rig.transport.fail_next("VOLTAGE?", AmbiguousIO("read", "VOLTAGE?", "lost"))
    with pytest.raises(AmbiguousIO):
        await run(rig, lambda ctx: ctx.query("source.voltage"))
    assert seen == {"recover": "free"}
    assert await run(rig, lambda ctx: ctx.remote_hold()) == "held"

    def failing(ctx):
        raise RuntimeError("set-up failed")

    rig.driver.hooks["on_connect"] = failing
    rig.transport.fail_next("VOLTAGE?", DeviceGone("replugged"))
    with pytest.raises(DeviceGone):
        await run(rig, lambda ctx: ctx.query("source.voltage"), writes=False)
    # Reopened: on_connect fails without a fault, so a read goes on; on a unit left
    # in remote under a hold (R73, I2), but unheld, since no hand-back could follow.
    assert rig.worker.state.remote == "held"
    hold = await run(rig, lambda ctx: ctx.remote_hold(), authority=READER, writes=False)
    assert hold == "free"
    assert rig.worker._on_connect_done is False
    # And the hand-back itself needs a connection past on_connect (the brief's).
    rig.hold = "free"
    assert not await asyncio.to_thread(rig.worker.request_hand_back)
    assert "hand_back" not in rig.driver.calls


async def test_bench_safe_never_waits_on_the_hold(make_worker):
    """R73 (M1): a bench_safe item asks try_hold, which never waits; when that can't
    tell (the leases' lock is busy), the item may not keep remote: "free". And a
    takeover it finds is recorded (on_taken_back saves the leases) once it has
    answered, before the next item."""
    calls = []
    rig = make_worker(
        try_hold=lambda unit, timeout: None,
        on_taken_back=lambda unit, detail: calls.append(detail) or [],
    )
    await run(rig, held)
    rig.hold = "held"
    assert await run(rig, lambda ctx: ctx.remote_hold(), authority=SAFE) == "free"
    assert await run(rig, lambda ctx: ctx.remote_hold()) == "held"  # blocking hold

    def take(ctx):
        ctx.report_takeover("found local")
        return list(calls), ctx.remote_hold()

    before, hold = await run(rig, take, authority=SAFE, priority=Priority.SAFE)
    assert (before, hold) == ([], "taken_back")
    await settle(rig)
    assert calls == ["found local"]
    assert rig.worker.state.remote == "local"
    assert any(n.startswith(TAKEN_BACK) for n in rig.worker.state.notices)


async def test_report_takeover(make_worker):
    calls = []

    def taken_back(unit, detail):
        calls.append((unit, detail, threading.current_thread()))
        return [{"holder_id": "0123456789ab", "label": "Alice", "purpose": "probing"}]

    rig = make_worker(on_taken_back=taken_back)
    await run(rig, held)

    def take(ctx):
        ctx.report_takeover("found local")
        return ctx.remote_hold()

    # Once reported, the item never keeps remote for a hold, whatever hold says.
    assert await run(rig, take) == "taken_back"
    worker = rig.worker
    assert calls == [("supply", "found local", worker._thread)]
    assert worker.state.remote == "local"
    [notice] = worker.state.notices
    assert notice.startswith(TAKEN_BACK)
    for part in ("Local", "Alice", "0123456789ab", "bench_reclaim"):
        assert part in notice, part
    assert "still work through bench_safe and supply_output_off. Check" in notice
    seen = worker.takeovers()
    assert seen == 1
    assert worker.reclaimed(seen) is True
    assert worker.state.notices == []
    worker.mark_taken_back(time.time() - 60)
    [notice] = worker.state.notices
    assert notice.startswith(TAKEN_BACK) and "before this start" in notice
    assert worker.takeovers() == 2


async def test_a_takeover_marked_for_an_unusable_lease_file_says_why(make_worker):
    """Final review F14 (backlog 3): the App takes every unit back when the lease
    file was set aside, and its notice says why instead of naming a key. It stands,
    and is withdrawn, as a takeover's does, and a takeover found later replaces it."""
    rig = make_worker()
    worker = rig.worker
    seen = worker.takeovers()
    worker.mark_taken_back(time.time(), why=UNUSABLE_FILE)
    [notice] = worker.state.notices
    assert notice.startswith(TREATED_AS_TAKEN_BACK)
    assert UNUSABLE_FILE in notice
    assert "Menu" not in notice and "power switch" not in notice
    assert "still work through bench_safe and supply_output_off. Check" in notice
    assert worker.takeovers() == seen + 1
    assert await run(rig, lambda ctx: ctx.taken_back, writes=False) is True
    await run(rig, held)  # (rig.hold says "held": the reclaim isn't modelled)
    await run(rig, take_over)
    [notice] = worker.state.notices
    assert notice.startswith(TAKEN_BACK)
    worker.mark_taken_back(time.time(), why=UNUSABLE_FILE)
    assert worker.reclaimed(worker.takeovers()) is True
    assert worker.state.notices == []


def take_over(ctx) -> None:
    ctx.report_takeover("found local")


async def test_a_takeover_recorded_since_keeps_its_notice(make_worker):
    """Backlog 1 (final review F11, Task 32 M2): bench_reclaim reads the takeover
    count before its save. A takeover recorded after that keeps its notice:
    ``reclaimed`` withdraws it only while the count hasn't moved."""
    rig = make_worker()
    await run(rig, held)
    await run(rig, take_over)
    worker = rig.worker
    seen = worker.takeovers()  # bench_reclaim's read, before its save
    await run(rig, held)  # the unit held again, then taken back again
    await run(rig, take_over)
    assert worker.takeovers() == seen + 1
    assert worker.reclaimed(seen) is False
    [notice] = worker.state.notices
    assert notice.startswith(TAKEN_BACK)
    assert worker.reclaimed(seen + 1) is True
    assert worker.state.notices == []


async def test_a_takeover_runs_on_connect_again_at_the_first_write_reclaimed(
    make_worker,
):
    """Task 32 (revision 3.6) and backlog 1 (final review F12, Task 32 M1): the
    takeover marks the re-check as it is recorded. While the unit is taken back,
    a write finds it so (the hold lookup _prepare makes, which the item then
    keeps), runs no on_connect and leaves the mark. Once the hold isn't taken back
    (the reclaim saved, whether or not ``reclaimed`` has run yet), the first item
    that writes runs on_connect again before its own sequence, once. A read and
    bench_safe's item don't run it, and don't use it up."""
    rig = make_worker()
    await run(rig, held)
    await run(rig, take_over)
    rig.hold = "taken_back"
    order: list[str] = []
    rig.driver.hooks["on_connect"] = lambda ctx: order.append("on_connect")

    def write(name: str):
        return lambda ctx: order.append(f"{name}: {ctx.remote_hold()}")

    await run(rig, write("refused write"))
    rig.hold = "held"  # the reclaim is saved; reclaimed() hasn't run
    await run(rig, lambda ctx: order.append("read"), authority=READER, writes=False)
    await run(
        rig, lambda ctx: order.append("safe"), authority=SAFE, priority=Priority.SAFE
    )
    await run(rig, write("write"))
    await run(rig, write("next write"))
    assert order == [
        "refused write: taken_back",
        "read",
        "safe",
        "on_connect",
        "write: held",
        "next write: held",
    ]


async def test_a_write_decides_the_re_check_once_under_its_hold_lookup(make_worker):
    """Backlog 1 (Task 32 M1's case D): a write whose _prepare finds the unit taken
    back keeps that answer for the whole item, so a reclaim saved before its
    begin_write can't let it write without the re-check: it sees "taken_back"
    there too, and runs no on_connect. The next write runs it."""
    rig = make_worker()
    await run(rig, held)
    await run(rig, take_over)
    lookups: list[str] = []

    def hold(unit: str) -> str:
        lookups.append(answer := rig.hold)
        rig.hold = "held"  # the reclaim lands right after the lookup
        return answer

    rig.worker._hold = hold
    rig.hold = "taken_back"
    order: list[str] = []
    rig.driver.hooks["on_connect"] = lambda ctx: order.append("on_connect")
    await run(rig, lambda ctx: order.append(f"write: {ctx.remote_hold()}"))
    assert lookups == ["taken_back"]
    await run(rig, lambda ctx: order.append(f"next write: {ctx.remote_hold()}"))
    assert order == ["write: taken_back", "on_connect", "next write: held"]


async def test_a_new_connection_after_a_reclaim_still_re_checks_at_the_write(
    make_worker,
):
    """Backlog 1: the re-check is the takeover's mark, not a connection's. If the
    unit reconnects before the first write after a reclaim, a read runs the new
    connection's on_connect, and the write runs it again: the panel may have
    changed between the two (Task 32 M1: a redundant on_connect only tightens)."""
    rig = make_worker()
    await run(rig, held)
    await run(rig, take_over)
    rig.worker.reclaimed(rig.worker.takeovers())
    generation = rig.worker.state.generation
    rig.transport.fail_next("VOLTAGE?", DeviceGone("gone"))
    with pytest.raises(DeviceGone):
        await run(rig, lambda ctx: ctx.query("source.voltage"), writes=False)
    order: list[str] = []
    rig.driver.hooks["on_connect"] = lambda ctx: order.append("on_connect")
    await run(rig, lambda ctx: order.append("read"), authority=READER, writes=False)
    assert rig.worker.state.generation == generation + 1
    await run(rig, lambda ctx: order.append("write"))
    await run(rig, lambda ctx: order.append("next write"))
    assert order == ["on_connect", "read", "on_connect", "write", "next write"]


# Final review F13 (backlog 3): on a unit the user took back, nothing is set up


async def test_taken_back_stands_until_the_re_check(make_worker):
    """``ctx.taken_back``, which on_connect reads: the item found the unit taken
    back, or a takeover was recorded and no write has re-checked the unit since
    (the worker's mark), so it stays True after the reclaim until the first write's
    re-check, whose on_connect sees it False. It asks nothing of the leases."""
    rig = make_worker()

    def taken_back(ctx):
        return ctx.taken_back

    assert await run(rig, taken_back, writes=False) is False
    await run(rig, held)

    def take(ctx):
        ctx.report_takeover("found local")
        return ctx.taken_back

    rig.hold = "free"  # what the leases say has no part in it
    assert await run(rig, take) is True
    assert await run(rig, taken_back, writes=False) is True
    rig.worker.reclaimed(rig.worker.takeovers())
    assert await run(rig, taken_back, writes=False) is True
    seen: list[bool] = []
    rig.driver.hooks["on_connect"] = lambda ctx: seen.append(ctx.taken_back)
    assert await run(rig, taken_back) is False  # the re-check ran before it
    assert seen == [False]
    assert await run(rig, taken_back, writes=False) is False


async def test_a_write_on_a_unit_taken_back_gets_no_connection_set_up(make_worker):
    """A write the unit refuses while the user holds its panel sends nothing, even
    as the first contact after a replug: the worker neither opens, identifies nor
    runs on_connect for it. A turn-off (SAFE priority, as a unit's output-off tool
    submits it) opens and identifies it, and runs no on_connect: a turn-off never
    waits for the protective set-up (Task 5b's fix round 1)."""
    rig = make_worker()
    await run(rig, held)
    await run(rig, take_over)
    rig.hold = "taken_back"
    rig.transport.fail_next("VOLTAGE?", DeviceGone("replugged"))
    with pytest.raises(DeviceGone):
        await run(rig, lambda ctx: ctx.query("source.voltage"), writes=False)
    assert not rig.transport.is_open
    opened, sent = rig.transport.opened, len(rig.transport.sent)
    rig.driver.calls.clear()
    seen: list = []
    await run(rig, lambda ctx: seen.append(("write", ctx.taken_back, ctx.transport)))
    assert seen == [("write", True, None)]
    assert (rig.transport.opened, len(rig.transport.sent)) == (opened, sent)
    assert "identify" not in rig.driver.calls
    assert "on_connect" not in rig.driver.calls
    rig.driver.hooks["on_connect"] = lambda ctx: seen.append(
        ("on_connect", ctx.taken_back)
    )
    await run(
        rig,
        lambda ctx: seen.append(("turn-off", ctx.transport is not None)),
        priority=Priority.SAFE,
    )
    assert seen[1:] == [("turn-off", True)]
    assert rig.transport.opened == opened + 1
    assert rig.driver.calls[:1] == ["identify"]
    assert "on_connect" not in rig.driver.calls


@pytest.mark.parametrize("gone", [False, True])
async def test_faults_keep_held(make_worker, gone):
    rig = make_worker()
    await run(rig, held)
    fault = DeviceGone("gone") if gone else AmbiguousIO("read", "VOLTAGE?", "lost")
    rig.transport.fail_next("VOLTAGE?", fault)
    with pytest.raises(type(fault)):
        await run(rig, lambda ctx: ctx.query("source.voltage"))
    if not gone:  # (a settle would reopen a closed one)
        await settle(rig)
    assert rig.worker.state.remote == "held"
    # Only the failed query: recover's I/O is a clear (FakeDriver), not a send.
    assert rig.transport.sent == ["VOLTAGE?"]
    assert "hand_back" not in rig.driver.calls
    assert rig.transport.is_open is not gone
    assert ("recover" in rig.driver.calls) is not gone
    if not gone:
        assert ("clear", None) in [(m, c) for m, c, _ in rig.transport.calls]


# Fix round 2 (ruling R74)


async def test_the_workers_own_lookups_never_wait_on_the_leases(make_worker):
    """M1: while another thread holds the leases' lock (here ``hold`` waits on
    ``lock_free``, and ``try_hold`` can't tell), the idle poll, the request after an
    item and a queued hand-back's re-check each skip their round, so nothing is
    handed back on a guess and a bench_safe item never waits behind them. Once the
    lock is free, the next poll hands back."""
    lock_free = threading.Event()

    def hold(unit):
        assert lock_free.wait(WAIT_S)
        return rig.hold

    def try_hold(unit, timeout):
        assert timeout == HOLD_LOOKUP_S
        return rig.hold if lock_free.is_set() else None

    lock_free.set()  # free while the worker starts and the hold is recorded
    rig = make_worker(poll=0.02, hold=hold, try_hold=try_hold)
    await run(rig, held)
    # A hand-back queued while the lock was free, behind a running item (while it
    # runs, the worker's thread doesn't poll)...
    entered, release = threading.Event(), threading.Event()

    def blocked(ctx):
        entered.set()
        assert release.wait(WAIT_S)

    task = asyncio.create_task(run(rig, blocked, writes=False))
    await wait_for(entered)
    rig.hold = "free"
    assert await asyncio.to_thread(rig.worker.request_hand_back, block=False)
    # ...then the lock becomes busy: the re-check skips it.
    lock_free.clear()
    release.set()
    await task
    try:
        await asyncio.sleep(0.3)  # fifteen idle polls with the lock busy
        started = time.monotonic()
        async with asyncio.timeout(0.5):
            # A session's read ends (the request after it), then bench_safe.
            await run(rig, lambda ctx: None, authority=READER, writes=False)
            assert await run(rig, lambda ctx: "off", authority=SAFE) == "off"
        assert time.monotonic() - started < 0.5
        assert "hand_back" not in rig.driver.calls
        assert rig.transport.sent == []
        assert rig.worker.state.remote == "held"
    finally:
        lock_free.set()
    async with asyncio.timeout(2):
        await wait_until(lambda: rig.worker.state.remote == "local")
    assert rig.driver.calls.count("hand_back") == 1
