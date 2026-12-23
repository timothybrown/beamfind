"""Generator connections, service timers and the scope's view of a turn-off."""

import asyncio
import json
import threading
from contextlib import asynccontextmanager

import anyio
import pytest

from beamfind.app import App
from beamfind.config import BenchConfig, load_bench
from beamfind.generator.timer import (
    TIMER_LABEL,
    TimerBook,
    TimerPlan,
    Wakeup,
    run_due,
)
from beamfind.journal import Journal
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.tek_mso2000 import LINE, SimMSO2000
from beamfind.transports.base import DeviceGone
from beamfind.transports.tek_afg import TekAFGTransport
from beamfind.workers import Authority, Health, Priority
from tests.generator.test_timer import journal_op, turn_on
from tests.instruments.test_owon_oel import ADAPTER as LOAD
from tests.test_benchfile import write_bench
from tests.test_generator_grants import SleepingClock
from tests.test_server import (
    DRAIN_S,
    WAIT_S,
    connected,
    new_session,
    running,
    settle,
    text,
    wait_for,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def clock():
    return SleepingClock()


@pytest.fixture
def bench(tmp_path, unit_config, clock):
    afg = unit_config(
        name="afg",
        driver="tek_afg",
        limits={"CH1": {"high": 1.0, "low": -0.5, "load": "high_z"}},
        wiring={"CH1": "scope CH1", "TRIGGER_OUT": "scope CH3"},
    )

    def make(*, sims=None, boot=clock.boot):
        units = {"afg": afg}
        if sims and "scope" in sims:
            units["scope"] = unit_config(
                name="scope", driver="tek_mso2000", limits={}, wiring={}
            )
        if sims and "load" in sims:
            units["load"] = load_bench(write_bench(tmp_path, LOAD.bench)).units["load"]
        return App(
            BenchConfig(units=units, state_dir=tmp_path),
            simulate=True,
            sims=sims,
            monotonic=clock.monotonic,
            boot=boot,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )

    return make


async def test_the_simulated_generator_uses_its_family_transport(
    bench, clock, tmp_path, monkeypatch
):
    app = bench()
    sim = app.sims["afg"]
    sent = []
    handle = sim.handle

    def receive(message):
        sent.append((message, clock.wall()))
        handle(message)

    monkeypatch.setattr(sim, "handle", receive)
    until = clock.wall() + 12
    Journal(tmp_path).busy("afg", until, "previous transfer")
    async with running(app):
        await settle(app)
        worker = app.workers["afg"]
        transport = worker._transport
        assert isinstance(transport, TekAFGTransport)
        port = transport._port
        assert isinstance(port, SimKernelPort) and port.device is sim
        assert transport._sleep == port.sleep == clock.sleep
        assert transport._clock == port.clock == sim.clock == clock.monotonic
        assert worker.state.health is Health.OK
        # The opening probes precede the wait. The worker still checks identity.
        probes = [m for m, t in sent if t < until]
        assert probes and set(probes) == {b"*IDN?\n"}
        assert sent[len(probes)][0] == b"*IDN?\n"
        assert port.clear_calls == port.stb_calls == 0


@pytest.mark.parametrize("failed", [False, True])
async def test_the_generator_opening_resync_is_audited(bench, monkeypatch, failed):
    app = bench()
    if failed:

        def jam(size):
            raise OSError("opening read failed")

        monkeypatch.setattr(app.sims["afg"], "raw_transfer", jam)
    async with running(app):
        await settle(app)
        audit = [r for r in app.journal.recent_audit(100) if r["type"] == "command"]
        clear = TekAFGTransport.clear_text
        assert [i for i, r in enumerate(audit) if r["command"] == clear] == [0]
        assert audit[0]["session_id"] is None and audit[0]["reply"] is None
        if failed:
            assert len(audit) == 1
            [error] = audit[0]["errors"]
            assert "opening read failed" in error
        else:
            assert not audit[0]["errors"]
            assert audit[1]["command"] == "*IDN?"


async def test_recover_and_emergency_off_use_the_audited_clear(
    bench, clock, monkeypatch
):
    app = bench()
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        worker = app.workers["afg"]
        transport = worker._transport
        port = transport._port
        budgets = []
        clear = transport.clear

        def clearing(deadline):
            budgets.append(deadline - clock.monotonic())
            return clear(deadline)

        monkeypatch.setattr(transport, "clear", clearing)
        port.fail_attributes_next = True
        failed = await client.call_tool("afg_status")
        assert failed.is_error
        assert worker.state.health is Health.OK
        assert worker.state.snapshot["channels"]["CH1"]["live"] == "off"

        app.sims["afg"].panel_channel_on_off()
        write = port.write

        def slow_failure(message):
            # An ambiguous OFF with less than a clear budget left.
            if message == b"OUTPut1 OFF\n":
                monkeypatch.setattr(port, "write", write)
                clock.sleep(28)
                raise TimeoutError("lost write")
            return write(message)

        monkeypatch.setattr(port, "write", slow_failure)
        safe = await client.call_tool("bench_safe")
        assert not safe.is_error, text(safe)
        report = safe.structured_content["units"]["afg"]
        audit = [r for r in app.journal.recent_audit(100) if r["type"] == "command"]
        opening, *clears = [
            i for i, r in enumerate(audit) if r["command"] == transport.clear_text
        ]
        assert opening == 0 and not audit[opening]["errors"]
        assert len(clears) == 2
        for i in clears:
            assert audit[i - 1]["errors"] and not audit[i]["errors"]
            assert audit[i + 1]["command"] == "*IDN?"
        assert budgets == pytest.approx([transport.clear_budget_s] * 2)
        assert report["outputs"] == {"CH1": "off"}
        note = next(n for n in report["notes"] if "escalated" in n)
        assert transport.clear_text in note
        assert "USBTMC clear" not in note and "master" not in note

        # An emergency stop can also start on an already poisoned link,
        # without escalating from a first attempt.
        app.sims["afg"].panel_channel_on_off()
        transport.poison("lost reply")
        worker._set_health(Health.QUARANTINED, "lost reply")
        emergency = await worker.submit(
            app.drivers["afg"].emergency_off,
            label="bench_safe",
            authority=Authority(session.token, session.label, "safe"),
            writes=True,
            deadline_s=2,
            priority=Priority.SAFE,
            allow_unhealthy=True,
        )
        assert emergency.outputs == {"CH1": "off"}
        assert budgets[-1] == pytest.approx(transport.clear_budget_s)


@pytest.mark.parametrize("first_contact", [True, False])
async def test_a_failed_open_leaves_a_standing_panel_notice(
    bench, monkeypatch, first_contact
):
    app = bench()
    sim = app.sims["afg"]
    session = new_session()

    def jam(_size):
        raise OSError("raw read failed")

    if first_contact:
        sim.panel_channel_on_off()
        monkeypatch.setattr(sim, "raw_transfer", jam)
    async with running(app, session):
        await settle(app)
        state = app.workers["afg"].state
        if not first_contact:
            assert state.snapshot["channels"]["CH1"]["live"] == "off"
            sim.panel_channel_on_off()
            sim.gone = True
            sim.gone = False
            monkeypatch.setattr(sim, "raw_transfer", jam)
            async with connected(app, "legacy", session) as client:
                failed = await client.call_tool("afg_status")
                assert failed.is_error and "raw read failed" in text(failed)
        assert not state.connected and not state.off_verified
        panel = app.drivers["afg"].panel_stop()
        assert sum(panel in n for n in state.notices) == 1
        async with connected(app, "legacy", session) as client:
            status = await client.call_tool("bench_status")
            assert status.structured_content["units"][0]["outputs"] == {
                "CH1": "unknown"
            }
            assert sim.output_on
            monkeypatch.undo()
            off = await client.call_tool("afg_output_off")
            assert not off.is_error, text(off)
            assert not sim.output_on and not any(panel in n for n in state.notices)


async def test_invalid_turn_off_arguments_still_name_bench_safe(bench):
    app = bench()
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        for args in ({"channels": [1]}, {"channel": "CH1"}, {"channels": False}):
            result = await client.call_tool("afg_output_off", args)
            assert result.is_error and "invalid arguments" in text(result)
            assert "bench_safe" in text(result)
            assert "Trigger Out (to scope CH3) is always live" in text(result)


@pytest.mark.parametrize(
    "tool",
    [
        "afg_status",
        "afg_configure",
        "afg_output_off",
        "afg_trigger",
        "afg_preview_output_on",
    ],
)
async def test_a_link_error_reaches_the_caller_with_its_notes(bench, monkeypatch, tool):
    app = bench()
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        port = app.workers["afg"]._transport._port

        def fail(ms):
            error = OSError("SET_TIMEOUT failed")
            error.add_note("link unavailable")
            raise error

        monkeypatch.setattr(port, "set_timeout", fail)
        result = await client.call_tool(tool)
        assert result.is_error
        assert "SET_TIMEOUT failed" in text(result)
        assert "link unavailable" in text(result)
        assert "bench_safe" in text(result)
        if tool == "afg_output_off":
            assert "Trigger Out (to scope CH3) is always live" in text(result)


async def test_a_refused_turn_off_names_the_fixed_outputs(bench, monkeypatch):
    """A turn-off the worker refuses already names bench_safe, and still names
    the family's fixed outputs as live."""
    app = bench()
    sim = app.sims["afg"]
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        worker = app.workers["afg"]

        def jam(size):
            raise OSError("no raw transfer")

        with monkeypatch.context() as patch:
            patch.setattr(sim, "raw_transfer", jam)
            worker._transport._port.fail_attributes_next = True
            failed = await client.call_tool("afg_status")
            assert failed.is_error
        assert worker.state.health is Health.QUARANTINED
        refused = await client.call_tool("afg_output_off")
        said = text(refused)
        assert refused.is_error and "bench_safe" in said, said
        assert "Trigger Out (to scope CH3) is always live" in said, said


@asynccontextmanager
async def stopping_unfinished(app):
    """Like ``running``, but the stop must report CH1's due timer unfinished."""
    await app.start()
    try:
        yield app
    finally:
        with anyio.move_on_after(WAIT_S):
            await settle(app)
        stopped = await app.stop(DRAIN_S)
    assert stopped is False
    why = app.unfinished["afg"]
    assert "CH1" in why and "service timer" in why and "bench_safe" in why


def due(app, clock):
    book = app.drivers["afg"].timer
    turn_on(book, "start", 1)
    clock.sleep(1)
    return book


async def test_a_generator_timer_needs_a_boot_clock_with_custom_monotonic(bench):
    app = bench(boot=None)
    with pytest.raises(RuntimeError, match="generator timer.*boot"):
        async with running(app):
            pass
    assert app.boot is None and app.drivers["afg"].timer is None
    assert app.journal is None and not app.workers


async def test_the_timer_sends_off_promptly_after_resume(bench, clock, monkeypatch):
    app = bench()
    sim = app.sims["afg"]
    async with running(app):
        await settle(app)
        book = app.drivers["afg"].timer
        sim.panel_channel_on_off()
        waiting = threading.Event()
        wait = Wakeup.wait

        async def observe(wakeup, timeout):
            waiting.set()
            await wait(wakeup, timeout)

        monkeypatch.setattr(Wakeup, "wait", observe)
        turn_on(book, "start", 10)
        await wait_for(waiting.is_set)
        assert sim.output_on
        # Only the boot clock advances during suspend.
        clock.suspend(10)
        await wait_for(lambda: not sim.output_on, timeout=2)
        await settle(app)
        assert book.pending_op("CH1") is None


async def test_a_due_timer_turns_off_a_leased_quarantined_generator_with_a_sessionless_stamp(
    bench, clock, monkeypatch
):
    app = bench()
    sim = app.sims["afg"]
    owner = new_session()
    async with running(app, owner), connected(app, "legacy", owner) as client:
        await settle(app)
        worker = app.workers["afg"]
        await app.lease_call(
            app.leases.reserve, ["afg"], owner.token, owner.label, 5, "test"
        )
        sim.panel_channel_on_off()

        # Lose a reply and fail the recovery, so only the emergency route can act.
        def jam(size):
            raise OSError("no raw transfer")

        with monkeypatch.context() as patch:
            patch.setattr(sim, "raw_transfer", jam)
            worker._transport._port.fail_attributes_next = True
            failed = await client.call_tool("afg_status")
            assert failed.is_error
            assert worker.state.health is Health.QUARANTINED
        worker.drain()
        writes = []
        handle = sim.handle

        def observe(message):
            if message == b"OUTPut1 OFF\n":
                writes.append(
                    (clock.wall(), app.stimulus_snapshot("observer", "scope", 0.0)[0])
                )
            handle(message)

        monkeypatch.setattr(sim, "handle", observe)
        book = due(app, clock)
        await wait_for(lambda: book.pending_op("CH1") is None)
        await settle(app)
        assert not sim.output_on and worker.state.health is Health.OK
        assert book.connections == worker.state.generation == 2
        [(sent, active)] = writes
        assert active == [("afg", TIMER_LABEL)]
        for token in (owner.token, "observer"):
            assert app.stimulus_snapshot(token, "scope", 0) == (
                [],
                [("afg", sent, TIMER_LABEL)],
            )
        assert app.leases.holds_lease("afg", owner.token)
        assert worker.state.snapshot["channels"]["CH1"] == {
            "live": "off",
            "timer_on": False,
        }
        assert not book.notices()
        assert json.loads(book.path.read_text())["ended"][0]["op_id"] == "start"


async def test_an_overdue_timer_fires_at_the_first_connection_after_a_restart(
    bench, clock, monkeypatch
):
    first = bench()
    sim = first.sims["afg"]
    async with running(first):
        await settle(first)
        sim.panel_channel_on_off()
        journal_op(first.journal, first.drivers["afg"].timer, "start", 60, "done")
    clock.sleep(61)
    assert sim.output_on
    # Both replay and the end record must run off the event loop.
    loop = threading.current_thread()
    threads = []
    restore, write = TimerBook.restore_from, TimerBook.write_end_record

    def replay(book, journal):
        threads.append(threading.current_thread())
        return restore(book, journal)

    def end(book):
        threads.append(threading.current_thread())
        assert not sim.output_on
        return write(book)

    monkeypatch.setattr(TimerBook, "restore_from", replay)
    monkeypatch.setattr(TimerBook, "write_end_record", end)
    app = bench(sims={"afg": sim})
    async with running(app):
        assert threads and threads[0] is not loop
        book = app.drivers["afg"].timer
        await wait_for(lambda: not sim.output_on)
        await settle(app)
        worker = app.workers["afg"]
        assert threads == [threads[0], worker._thread]
        assert worker.state.generation == 1
        assert worker.state.identity.serial == "1234567"
        assert book.pending_op("CH1") is None
        assert book.path.exists()
    # A verified end must not stop an unrelated output turned on at the panel.
    sim.panel_channel_on_off()
    async with running(bench(sims={"afg": sim})) as again:
        await settle(again)
        assert not again.drivers["afg"].timer.obligations("CH1") and sim.output_on


@pytest.mark.parametrize("exit_kind", ["error", "return", "cancel"])
async def test_an_unexpected_timer_exit_leaves_a_standing_notice(
    bench, clock, monkeypatch, caplog, exit_kind
):
    async def fail(wakeup, timeout):
        raise RuntimeError("timer wait failed")

    async def finish(*args, **kwargs):
        return

    if exit_kind == "error":
        monkeypatch.setattr(Wakeup, "wait", fail)
    elif exit_kind == "return":
        monkeypatch.setattr("beamfind.app.run_timer", finish)

    app = bench()
    session = new_session()
    async with running(app, session):
        await settle(app)
        [task] = app._timer_tasks
        if exit_kind == "cancel":
            task.cancel()
        await wait_for(task.done)
        assert "afg" in caplog.text and "timer stopped unexpectedly" in caplog.text
        if exit_kind == "error":
            assert "timer wait failed" in caplog.text
        sim = app.sims["afg"]
        sim.panel_channel_on_off()
        # An obligation committed before the loop stopped: a stopped loop
        # plans no new one.
        book = app.drivers["afg"].timer
        book.begin(
            "start",
            TimerPlan(book.serial, ("CH1",), 1.0, book.clock() + 1, book.wall() + 1),
        )
        book.settle("start", "done")
        clock.sleep(1)
        book.publish()
        async with connected(app, "legacy", session) as client:
            status = await client.call_tool("bench_status")
            notices = status.structured_content["units"][0]["notices"]
            [warning] = [n for n in notices if "timer stopped unexpectedly" in n]
            assert "afg_output_off" in warning and "bench_safe" in warning
            assert not any("tries again" in n for n in notices)
            stop = await client.call_tool("afg_output_off")
            assert not stop.is_error and not sim.output_on
            assert warning in app.workers["afg"].state.notices


async def test_a_failing_timer_notice_never_reaches_the_other_timers(
    bench, monkeypatch, caplog
):
    async def finish(*args, **kwargs):
        return

    def fail(book):
        raise RuntimeError("notice edit failed")

    monkeypatch.setattr("beamfind.app.run_timer", finish)
    monkeypatch.setattr(TimerBook, "stopped", fail)
    app = bench()
    async with running(app):
        await settle(app)
        supervisor = app._timer_supervisor
        [task] = app._timer_tasks
        await wait_for(task.done)
        # A timer task that raised would cancel every other generator's timer.
        assert task.exception() is None
        # The group finishes a loop step after its last task.
        await wait_for(supervisor.done)
        assert not supervisor.cancelled() and supervisor.exception() is None
        assert "notice edit failed" in caplog.text


async def test_a_pending_timer_carries_on_after_a_restart_without_its_cover(
    bench, clock
):
    first = bench()
    sim = first.sims["afg"]
    async with running(first):
        await settle(first)
        sim.panel_channel_on_off()
        journal_op(first.journal, first.drivers["afg"].timer, "start", 120, "done")
        turn_on(first.drivers["afg"].timer, "start", 120)
        [task] = first._timer_tasks
        deadline = clock.wall() + 120
    assert task.done() and sim.output_on
    assert task.cancelled()
    assert not any(
        "stopped unexpectedly" in n for n in first.workers["afg"].state.notices
    )
    clock.sleep(10)
    app = bench(sims={"afg": sim})
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        driver, state = app.drivers["afg"], app.workers["afg"].state
        assert driver.timer.clock == app.boot == clock.boot
        await settle(app)
        assert sim.output_on and state.turned_on_by == {"CH1": "start"}
        assert state.snapshot["channels"]["CH1"]["timer_on"] is True
        result = await client.call_tool("afg_status")
        assert not result.is_error, text(result)
        channel = result.structured_content["channels"]["CH1"]
        assert channel["cover"] is None and channel["timer"]["operation"] == "start"
        assert 0 < channel["timer"]["seconds_left"] < 110
        # Passive evidence of off never ends a timer, even across a reconnect.
        sim.panel_channel_on_off()
        await client.call_tool("afg_status")
        assert state.turned_on_by == {}
        assert any("afg_output_off" in line for line in driver.busy_reasons(state))
        sim.gone = True
        sim.gone = False
        sim.panel_channel_on_off()
        clock.sleep(deadline - clock.wall())
        await client.call_tool("afg_status")
        await wait_for(lambda: not sim.output_on)
        await settle(app)
        assert driver.timer.connections == state.generation == 2
        assert driver.busy_reasons(state) == []


async def test_a_failed_timer_open_retries_on_reconnect_without_a_false_stamp(
    bench, clock
):
    app = bench()
    sim = app.sims["afg"]
    session = new_session()
    sim.panel_channel_on_off()
    sim.gone = True
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        book = due(app, clock)
        await wait_for(lambda: book.next_wake() == clock.boot() + 10)
        state = app.workers["afg"].state
        assert book.pending_op("CH1") == "start"
        assert any("was due" in n for n in state.notices)
        assert any(app.drivers["afg"].panel_stop() in n for n in state.notices)
        assert app.stimulus_snapshot(session.token, "scope", 0) == ([], [])
        sim.gone = False
        before = clock.boot()
        status = await client.call_tool("afg_status")
        assert not status.is_error, text(status)
        await wait_for(lambda: book.pending_op("CH1") is None)
        await settle(app)
        assert clock.boot() - before < 10
        assert not sim.output_on and not book.notices()


@pytest.mark.parametrize("error", [DeviceGone, OSError])
@pytest.mark.parametrize("during_write", [False, True])
async def test_a_timer_stamps_only_a_possible_write(
    bench, clock, monkeypatch, error, during_write
):
    app = bench()
    sim = app.sims["afg"]
    # The OFF never read off, so the shutdown reports the timer unfinished.
    async with stopping_unfinished(app):
        await settle(app)
        sim.panel_channel_on_off()
        worker = app.workers["afg"]
        port = worker._transport._port
        off = b"OUTPut1 OFF\n"
        write = port.write

        def lose_write(message):
            size = write(message)
            if message == off:
                sim.gone = True
                raise error("lost contact during the write")
            return size

        def fail_timeout(ms):
            raise OSError("SET_TIMEOUT failed")

        if during_write:
            monkeypatch.setattr(port, "write", lose_write)
        elif error is DeviceGone:
            sim.gone = True
        else:
            monkeypatch.setattr(port, "set_timeout", fail_timeout)
        book = due(app, clock)
        sent = clock.wall()
        await wait_for(lambda: book.next_wake() == clock.boot() + 10)
        await settle(app)
        assert book.pending_op("CH1") == "start" and not worker.state.off_verified
        assert port.writes.count(off) == int(during_write)
        assert sim.output_on is not during_write
        stimuli = [("afg", sent, TIMER_LABEL)] if during_write else []
        assert app.stimulus_snapshot("observer", "scope", 0) == ([], stimuli)


async def test_a_late_open_failure_does_not_delay_the_reconnected_timer(bench, clock):
    app = bench()
    sim = app.sims["afg"]
    sim.panel_channel_on_off()
    sim.gone = True
    async with running(app):
        await settle(app)
        worker = app.workers["afg"]

        async def reconnect_before_delivery(item, **options):
            try:
                return await worker.submit(item, **options)
            except Exception:
                sim.gone = False
                await worker.ensure_identified()
                raise

        book = due(app, clock)
        [attempt] = await run_due(
            book,
            submit=reconnect_before_delivery,
            stamps=app,
            turn_off=app.drivers["afg"].turn_off_channel,
        )
        assert attempt.result == "failed"
        assert worker.state.connected and sim.output_on
        assert book.wait_s() == 0
        await wait_for(lambda: not sim.output_on)
        await settle(app)
        assert book.pending_op("CH1") is None


@pytest.mark.parametrize("late", [False, True])
async def test_a_queued_timer_stop_survives_the_end_of_the_drain(
    bench, clock, monkeypatch, late
):
    app = bench()
    sim = app.sims["afg"]
    sim.panel_channel_on_off()
    reading, resume = threading.Event(), threading.Event()
    handle = sim.handle

    def receive(message):
        if message == b"OUTPut1?\n" and not reading.is_set():
            reading.set()
            assert resume.wait(10)
        handle(message)

    monkeypatch.setattr(sim, "handle", receive)
    async with running(app):
        worker = app.workers["afg"]
        book = app.drivers["afg"].timer
        stop = worker.stop

        async def stop_then_queue(drain_s):
            # This worker's time ran out, but the App still takes timer submissions
            # until all the workers have reported.
            stopped = await stop(drain_s)
            due(app, clock)
            await wait_for(lambda: worker.state.queued == 1)
            return stopped

        try:
            await wait_for(reading.is_set)
            with monkeypatch.context() as patch:
                if late:
                    patch.setattr(worker, "stop", stop_then_queue)
                else:
                    due(app, clock)
                    await wait_for(lambda: worker.state.queued == 1)
                assert await app.stop(0) is False
            assert TIMER_LABEL in app.unfinished["afg"]
            assert "turn-off" in app.unfinished["afg"]
            assert sim.output_on
        finally:
            resume.set()
        await wait_for(worker._exited.is_set)
        assert not sim.output_on
        assert book.pending_op("CH1") is None
        assert book.path.exists()


def allow_drain(worker, clock, monkeypatch, resume=None):
    # Let the worker and timer run between polls of the fake shutdown clock.
    def poll(seconds):
        if resume is not None:
            resume.set()
        if not worker._exited.wait(seconds):
            clock.sleep(seconds)

    monkeypatch.setattr(worker, "_sleep", poll)


async def test_a_timer_due_during_shutdown_runs_before_the_worker_exits(
    bench, clock, monkeypatch
):
    app = bench()
    sim = app.sims["afg"]
    async with running(app):
        await settle(app)
        worker = app.workers["afg"]
        book = app.drivers["afg"].timer
        sim.panel_channel_on_off()
        turn_on(book, "start", 1, status=None)
        taken, resume = threading.Event(), threading.Event()
        end = worker._end_of_queue

        def take_marker():
            # The stop marker has left the queue, but the worker still accepts OFF.
            taken.set()
            assert resume.wait(10)
            end()

        monkeypatch.setattr(worker, "_end_of_queue", take_marker)
        allow_drain(worker, clock, monkeypatch)
        stopping = asyncio.create_task(app.stop(5))
        try:
            await wait_for(taken.is_set)
            clock.sleep(1)
            book.settle("start", "done")
            await wait_for(lambda: worker.state.queued == 1)
        finally:
            resume.set()
        assert await stopping is True
        assert not sim.output_on and worker.state.off_verified
        assert book.pending_op("CH1") is None


@pytest.mark.parametrize("label", [TIMER_LABEL, "bench_safe", "afg_output_off"])
async def test_shutdown_runs_an_off_queued_just_before_the_drain(
    bench, clock, monkeypatch, label
):
    app = bench()
    sim = app.sims["afg"]
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        worker = app.workers["afg"]
        sim.panel_channel_on_off()
        taken, resume = threading.Event(), threading.Event()
        run = worker._run_item

        def before_run(item, *, queued=False):
            # The worker has picked up the OFF but hasn't made it current yet.
            taken.set()
            assert resume.wait(10)
            run(item, queued=queued)

        monkeypatch.setattr(worker, "_run_item", before_run)
        call = None
        if label == TIMER_LABEL:
            due(app, clock)
        else:
            call = asyncio.create_task(client.call_tool(label))
        try:
            await wait_for(taken.is_set)
            assert worker.state.queued == 1 and worker.state.busy is None
            if label != "afg_output_off":
                # Even with nothing current, the worker must report the OFF.
                assert await app.stop(0) is False
                assert label in worker.unfinished
                assert label in app.unfinished["afg"]
            # Release only once stop is waiting. An ordinary output_off must
            # survive the drain too, with its original authority.
            allow_drain(worker, clock, monkeypatch, resume)
            assert await app.stop(5) is True
            assert worker._exited.is_set()
            assert not sim.output_on and worker.state.off_verified
            assert app.drivers["afg"].timer.pending_op("CH1") is None
        finally:
            resume.set()
        if call is not None:
            assert not (await call).is_error


@pytest.mark.parametrize("busy", ["scope", "load"])
async def test_a_timer_due_while_another_instrument_drains_still_turns_off(
    bench, clock, monkeypatch, busy
):
    make_sim = SimMSO2000 if busy == "scope" else LOAD.make_sim
    app = bench(sims={busy: make_sim(clock=clock.monotonic, serial="1234567")})
    session = new_session()
    sim = app.sims["afg"]
    async with running(app, session):
        await settle(app)
        afg, other = app.workers["afg"], app.workers[busy]
        book = app.drivers["afg"].timer
        sim.panel_channel_on_off()
        turn_on(book, "start", 10)
        held, resume, polling = threading.Event(), threading.Event(), threading.Event()

        def hold(ctx):
            held.set()
            assert resume.wait(10)

        def poll(seconds):
            # The other's drain waits on its held item until the test lets it go.
            polling.set()
            assert resume.wait(10)
            if not other._exited.wait(seconds):
                clock.sleep(seconds)

        reading = asyncio.create_task(
            other.submit(
                hold,
                label="another reading",
                authority=Authority(session.token, session.label, "none"),
                writes=False,
                deadline_s=30,
            )
        )
        await wait_for(held.is_set)
        monkeypatch.setattr(other, "_sleep", poll)
        allow_drain(afg, clock, monkeypatch)
        stopping = asyncio.create_task(app.stop(60))
        try:
            # A load's own turn-off waits behind the reading before it drains.
            await wait_for(lambda: polling.is_set() or other.state.queued)
            # Time for an idle generator worker to take a stop marker, if it had one.
            await asyncio.sleep(0.2)
            clock.sleep(10)  # the deadline falls inside the other's drain
            with anyio.move_on_after(3):
                await wait_for(lambda: not sim.output_on, timeout=3)
        finally:
            resume.set()
        assert await stopping is True, app.unfinished
        await reading
        # The generator's worker was still taking turn-offs: the OFF ran.
        assert not sim.output_on and book.pending_op("CH1") is None
        assert afg._exited.is_set()


async def test_shutdown_reports_a_due_timer_that_never_read_off(
    bench, clock, monkeypatch
):
    app = bench()
    sim = app.sims["afg"]
    async with stopping_unfinished(app):
        await settle(app)
        book = app.drivers["afg"].timer
        sim.panel_channel_on_off()
        handle = sim.handle

        def receive(message):
            if message != b"OUTPut1 OFF\n":  # the OFF never takes effect
                handle(message)

        monkeypatch.setattr(sim, "handle", receive)
        due(app, clock)
        await wait_for(lambda: book._channels["CH1"].retry is not None)
        await settle(app)
        assert sim.output_on
        assert await app.stop(5) is False
        why = app.unfinished["afg"]
        assert "CH1" in why and "service timer" in why and "bench_safe" in why
        assert "due at" in why and sim.output_on


async def test_a_scope_fetch_sees_a_timer_turn_off(bench, clock):
    scope = SimMSO2000(clock=clock.monotonic, serial="1234567")
    scope.trigger_source = "CH4"
    app = bench(sims={"scope": scope})
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        app.sims["afg"].panel_channel_on_off()
        arm = await client.call_tool("scope_arm", {"channels": ["CH4"]})
        assert not arm.is_error, text(arm)
        book = due(app, clock)
        await wait_for(lambda: book.pending_op("CH1") is None)
        await settle(app)
        scope.signals["CH4"] = LINE
        clock.sleep(1)
        fetch = await client.call_tool("scope_fetch")
        assert not fetch.is_error, text(fetch)
        [*_, note] = fetch.structured_content["notes"]
        assert "inside that window" in note and f": {TIMER_LABEL} at " in note


@pytest.mark.parametrize("route", ["afg_output_off", "bench_safe", "emergency"])
async def test_a_verified_stop_ends_the_timer_even_if_the_link_then_fails(
    bench, clock, route, monkeypatch
):
    app = bench()
    session = new_session()
    sim = app.sims["afg"]
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        worker = app.workers["afg"]
        book = app.drivers["afg"].timer
        journal_op(app.journal, book, "start", 120, "done")
        turn_on(book, "start", 120)
        sim.panel_channel_on_off()
        if route == "emergency":
            worker._set_health(Health.QUARANTINED, "link fault")
        step = []
        handle = sim.handle
        write = book._write

        def receive(message):
            if message == b"OUTPut1 OFF\n":
                step.append("off")
            if step and message == b"OUTPut1?\n":
                step.append("verify")
            if step and message == b"SYSTem:ERRor?\n":
                sim.gone = True
                return
            handle(message)

        def persist(path, record):
            assert threading.current_thread() is worker._thread
            step.append("end")
            write(path, record)

        monkeypatch.setattr(sim, "handle", receive)
        monkeypatch.setattr(book, "_write", persist)
        result = await client.call_tool("bench_safe" if route == "emergency" else route)
        assert step == ["off", "verify", "end"]
        assert book.pending_op("CH1") is None
        assert not worker.state.off_verified
        assert worker.state.snapshot["channels"]["CH1"]["live"] == "unknown"
        assert result.is_error or result.structured_content["units"]["afg"][
            "outputs"
        ] == {"CH1": "unknown"}
        assert json.loads(book.path.read_text())["ended"][0]["op_id"] == "start"
