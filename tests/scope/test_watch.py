"""The arm watch (Task 23): between scope_arm and scope_fetch the worker polls the
scope's two state queries, with the lease check, and the fetch compares the
trigger's window with the stimulus."""

import asyncio
import math
import threading
import time
from dataclasses import replace

import pytest
import test_server as srv
from scope import test_capture
from scope.test_arm_fetch import LEASE_ENDED, MAY_BE_ARMED, MODE, arm, disarmed, tool
from scope.test_arm_fetch_recheck import gate, start
from scope.test_capture import RUN, STATE, STOP, TRIGGER, WAVE
from scope.test_on_screen import ZERO, interrupted, panel_single, screen, stop_warning
from scope_oracle import ScopeSequence
from test_app_writes import CH1, finish
from test_app_writes import Rig as WritesRig

from beamfind.effects import Effect
from beamfind.instruments.base import CallContext
from beamfind.scope.watch import STARTED_ACQUIRING, WatchRecord, start_watch
from beamfind.service_timer import TIMER_LABEL
from beamfind.sim.tek_mso2000 import LINE, Signal
from beamfind.workers import Authority, Health

pytestmark = pytest.mark.anyio
bench = test_capture.bench
KEY = "arm-watch:scope"
ERROR_READS = ("*ESR?", "EVMsg?", "ALLEv?", "*STB?", "EVENT?")
NO_STIMULUS = (
    "There was nothing to compare the trigger with: neither this session nor a Beamfind"
    " timer wrote to another instrument between the arm and this fetch."
)
# What a fetch's note can't know: it looked for a stimulus before it waited.
LATER = (
    "A timer's turn-off, or another call of this session's, while this fetch waited could"
    " also be the cause. Beamfind didn't check."
)
STOPPED_NOTICE = "the scope was sent a STOP and its trigger mode"


def hms(wall):
    """A wall time as the verdict shows it: local, to the hundredth, cut short."""
    hundredths = math.floor(wall * 100) % 100
    return f"{time.strftime('%H:%M:%S', time.localtime(wall))}.{hundredths:02d}"


def attribute(r, kind, **fields):
    """Give the commands no sequence has yet to one background sequence, as the
    observer does a tool's."""
    r.observer.events()
    h = r.observer.history
    used = {seq for s in h.sequences.values() for seq in s.commands}
    fresh = [
        e for e in h.sim_log if e.kind == "command" and e.detail["seq"] not in used
    ]
    seqs = tuple(e.detail["seq"] for e in fresh)
    if kind == "lease_end":
        # The clean-up's sequence opens with the framing HEADer OFF.
        fields.setdefault(
            "framing",
            frozenset(
                e.detail["seq"] for e in fresh if e.detail["text"] == "HEADer OFF"
            ),
        )
    if seqs:
        h.sequences[f"{kind}-{len(h.sequences)}"] = ScopeSequence(kind, seqs, **fields)


async def poll(r, n=1, *, step=0.25, kind="watch", **fields):
    """Let ``n`` watch polls run, each ``step`` of the fake clock after the last:
    each is done once the arm's poll count moved or the arm ended, and the worker
    is idle again."""
    for _ in range(n):
        watched = r.driver.pending_arm
        before = None if watched is None else watched.watch.polls
        r.clock.sleep(step)
        with r.worker._lock:
            r.worker._wake()
        if watched is not None:
            await srv.wait_for(
                lambda watched=watched, before=before: (
                    (
                        r.driver.pending_arm is not watched
                        or watched.watch.polls != before
                    )
                    and srv.idle(r.app)
                )
            )
        else:
            await srv.wait_for(lambda: srv.idle(r.app))
    attribute(r, kind, **fields)


async def caught_up(r, kind="watch"):
    """Wake the worker and wait until no watch poll is due on the fake clock (its
    schedule gone, or next due later) and the worker is idle: the polls the clock
    moved past (a second unit's sends move it) have run."""

    def done():
        with r.worker._lock:
            schedule = r.worker._background.get(KEY)
            due = schedule is None or schedule.next_due > r.clock.monotonic()
        return due and srv.idle(r.app)

    with r.worker._lock:
        r.worker._wake()
    await srv.wait_for(done)
    attribute(r, kind)


async def cleaned_up(r, said=None):
    """The watch has stopped the scope and put its mode back, and ``said`` so, or its
    notice does."""
    if said is None:
        r.clock.sleep(0.25)
        await caught_up(r, "lease_end")
        status = await r.client.call_tool("scope_status", {})
        said = " ".join(status.structured_content["notes"])
    assert LEASE_ENDED in said and STOPPED_NOTICE in said, said
    assert r.driver.pending_arm is None
    assert not r.sim.running and r.sim.trigger_mode == "AUTO"


async def armed(r):
    data = await arm(r)
    assert r.worker.background_scheduled(KEY)
    r.mark = len(r.tap.received)
    return data


async def triggered(r):
    """A trigger now, and the polls that see the Single done."""
    r.sim.signals["CH4"] = LINE
    await poll(r)
    if r.driver.pending_arm.watch.done_wall is None:
        await poll(r)
    assert r.driver.pending_arm.watch.done_wall is not None


def stamp(r, wall, label="psu_output_on"):
    """A dated stimulus: an admitted call of this session that wrote the psu."""
    finish(r.app, r.session.token, "psu", wall, label)


# The watch's polls


async def test_watch_polls_only_two_queries_and_no_error_reads(bench):
    async with bench() as r:
        await armed(r)
        await poll(r, 3)
        assert r.sent == [TRIGGER, STATE] * 3
        assert not any(cmd.startswith(ERROR_READS) for cmd in r.sent)
        assert r.driver.pending_arm.watch.polls == 3
        assert r.sim.running and r.sim.trigger_state == "READY"
        await triggered(r)
        r.mark = len(r.tap.received)
        await poll(r, 2)
        # Once done, the acquisition state alone.
        assert r.sent == [STATE, STATE]
        data = await tool(r, "scope_fetch")
        assert data["trigger"] == "triggered"


async def test_watch_records_the_bracket(bench):
    async with bench() as r:
        data = await armed(r)
        await poll(r, 12)
        watch = r.driver.pending_arm.watch
        assert watch.first_triggered_wall is None and watch.done_wall is None
        assert watch.last_ready_wall > data["armed_wall"] + 2.5
        state = r.app.workers["scope"].state
        waiting = state.changed
        await triggered(r)
        assert state.changed > waiting  # so a status that says "waiting" is out
        lower, upper = watch.bracket
        assert lower == watch.last_ready_wall
        assert 0 < upper - lower <= 0.25 + 0.1
        data = await tool(r, "scope_fetch")
        assert data["bracket"] == [lower, upper]


async def test_first_poll_already_triggered_brackets_from_ready(bench):
    async with bench() as r:
        data = await armed(r)
        at_arm = r.driver.pending_arm.watch.last_ready_wall
        assert at_arm is not None and at_arm <= data["armed_wall"]
        r.sim.signals["CH4"] = LINE
        await poll(r)
        watch = r.driver.pending_arm.watch
        lower, upper = watch.bracket
        assert lower == at_arm
        assert upper > data["armed_wall"]
        assert (await tool(r, "scope_fetch"))["trigger"] == "triggered"


async def test_headed_reply_parses(bench):
    async with bench() as r:
        await armed(r)
        r.sim.header = True
        await poll(r, 2)
        watch = r.driver.pending_arm.watch
        assert watch.unexplained == [] and watch.polls == 2
        assert r.worker.state.health is Health.OK
        await triggered(r)
        assert watch.bracket is not None and watch.unexplained == []
        assert (await tool(r, "scope_fetch"))["trigger"] == "triggered"


async def test_rearm_while_armed_is_unexplained_and_fetch_refuses(bench):
    async with bench(fill_s=3) as r:
        await armed(r)
        await poll(r, 2)
        r.sim.press_single()
        await poll(r, 16)
        watch = r.driver.pending_arm.watch
        assert any("restart" in what for what in watch.unexplained), watch.unexplained
        await tool(r, "scope_fetch", refusal="the arm's watch saw")
        disarmed(r)


async def test_acquisition_restart_after_done_is_unexplained(bench):
    async with bench() as r:
        await armed(r)
        await triggered(r)
        r.sim.signals["CH4"] = Signal()
        r.sim.press_single()
        await poll(r, 2)
        watch = r.driver.pending_arm.watch
        assert watch.unexplained == [
            (
                "the scope started acquiring again after the arm's record"
                " completed: a Single or Run at the panel"
            )
        ]
        await tool(r, "scope_fetch", refusal="started acquiring again")
        disarmed(r)


@pytest.mark.parametrize("mode", ["SEQ", "RUNST"])
def test_setup_reads_can_show_both_the_stop_and_restart(mode):
    watch = WatchRecord()
    watch.observe_reply("setup.read", f"*RST;:ACQ:STOPA {mode};STATE 0;MOD SAM;")
    assert watch.unexplained == [] and watch.done_wall is None
    watch.observe_reply("setup.read", f"*RST;:ACQ:STOPA {mode};STATE 1;MOD SAM;")
    watch.observe_reply("acquire.state", "0")
    assert watch.unexplained == [STARTED_ACQUIRING]


@pytest.mark.parametrize(
    "setup",
    [
        "*RST;:ACQ:STOPA SEQ;MOD SAM;:OTHER:STATE 1;",
        "*RST;:ACQ:STOPA SEQ;STATE 10;MOD SAM;",
        '*RST;:MESS:SHOW "*RST;:ACQ:STOPA SEQ;STATE 1;"',
    ],
)
def test_unreadable_setup_state_is_no_evidence(setup):
    watch = WatchRecord()
    watch.observe_reply("setup.read", setup)
    watch.observe_reply("acquire.state", "1")
    watch.observe_reply("acquire.state", "0")
    watch.observe_reply("setup.read", setup)
    assert watch.unexplained == []
    watch.observe_reply("acquire.state", ":ACQ:STATE 1")
    assert watch.unexplained == [STARTED_ACQUIRING]


async def test_polled_auto_is_unexplained(bench):
    async with bench(stale_s=0.1) as r:
        await armed(r)
        await poll(r)
        r.sim.turn("TRIGger:A:MODe", "AUTO")
        await poll(r)
        watch = r.driver.pending_arm.watch
        assert any("trigger mode changed" in what for what in watch.unexplained), (
            watch.unexplained
        )
        await tool(r, "scope_fetch", refusal="the arm's watch saw")
        assert r.driver.pending_arm is None and not r.sim.running


@pytest.mark.parametrize("query", [TRIGGER, STATE])
async def test_garbled_reply_quarantines_before_any_send(bench, query):
    async with bench() as r:
        await armed(r)
        await poll(r)
        old = r.sim.connection
        previous = r.worker.state.generation
        r.reply(query, b"?", when=lambda: r.sim.connection == old)
        mark = len(r.tap.received)
        r.clock.sleep(0.25)
        with r.worker._lock:
            r.worker._wake()
        await srv.wait_for(
            lambda: r.worker.state.generation > previous and srv.idle(r.app)
        )
        # The worker is idle just before it reports the watch it dropped.
        await srv.wait_for(lambda: r.driver.pending_arm is None)
        r.tap.rewrite = None
        on_old = [
            e.detail["text"]
            for e in r.events("command")
            if e.detail["connection"] == old and e.detail["seq"] > 0
        ]
        assert r.tap.received[mark] == TRIGGER
        # Nothing went on the quarantined connection after the unknown reply.
        assert on_old[-1] == query
        status = await tool(r, "scope_status")
        notes = " ".join(status["notes"])
        assert MAY_BE_ARMED in notes and "nothing more was sent" in notes


async def test_watch_timeout_quarantines(bench):
    async with bench() as r:
        await armed(r)
        previous = r.worker.state.generation
        r.sim.reply_delay_s["TRIGGER:STATE"] = 100
        r.clock.sleep(0.25)
        with r.worker._lock:
            r.worker._wake()
        await srv.wait_for(
            lambda: r.worker.state.generation > previous and srv.idle(r.app)
        )
        await srv.wait_for(lambda: r.driver.pending_arm is None)
        r.sim.reply_delay_s["TRIGGER:STATE"] = 0
        assert STOP not in r.tap.received[r.mark :]
        status = await tool(r, "scope_status")
        assert MAY_BE_ARMED in " ".join(status["notes"])


async def test_fetch_quarantine_says_the_scope_may_still_be_armed(bench):
    async with bench() as r:
        await armed(r)
        previous = r.worker.state.generation
        old = r.sim.connection
        r.reply(TRIGGER, b"?", when=lambda: r.sim.connection == old)
        text = await tool(r, "scope_fetch", refusal="while waiting")
        r.tap.rewrite = None
        assert r.worker.state.generation > previous
        assert MAY_BE_ARMED in text and "nothing more was sent" in text, text
        assert r.driver.pending_arm is None


@pytest.mark.parametrize("found_by", ["scope_status", "scope_fetch"])
async def test_replug_while_armed_ends_the_arm_with_notice(bench, found_by):
    async with bench() as r:
        await armed(r)
        if found_by == "scope_fetch":  # unplugged while it waits
            r.reply(TRIGGER, b"", when=lambda: setattr(r.sim, "gone", True))
        else:
            r.sim.gone = True
        lost = await r.client.call_tool(found_by, {})
        assert lost.is_error and "still pending" not in srv.text(lost), srv.text(lost)
        assert r.sim.gone
        r.tap.rewrite = None
        r.sim.gone = False
        first = await r.client.call_tool("scope_status", {})
        assert not first.is_error, srv.text(first)
        await srv.wait_for(lambda: r.driver.pending_arm is None)
        assert not r.worker.background_scheduled(KEY)
        status = await tool(r, "scope_status")
        notes = " ".join(first.structured_content["notes"] + status["notes"])
        assert MAY_BE_ARMED in notes and "nothing more was sent" in notes, notes
        assert status["pending_arm"] is None
        # Nothing was sent for the arm: the scope is left as it is.
        assert STOP not in r.sent and MODE not in r.sent


async def test_nothing_sent_after_quarantine(bench):
    async with bench() as r:
        await armed(r)
        previous = r.worker.state.generation
        old = r.sim.connection
        r.reply(TRIGGER, b"WHAT", when=lambda: r.sim.connection == old)
        r.clock.sleep(0.25)
        with r.worker._lock:
            r.worker._wake()
        await srv.wait_for(
            lambda: r.worker.state.generation > previous and srv.idle(r.app)
        )
        r.tap.rewrite = None
        assert not r.worker.background_scheduled(KEY)
        mark = len(r.tap.received)
        for _ in range(4):
            r.clock.sleep(0.25)
            with r.worker._lock:
                r.worker._wake()
            await asyncio.sleep(0.05)
            await srv.wait_for(lambda: srv.idle(r.app))
        assert r.tap.received[mark:] == []


# The verdict


async def test_trigger_before_stimulus_refused_with_timeline_text(bench):
    async with bench() as r:
        await interrupted(r)
        await armed(r)
        await poll(r, 2)
        await triggered(r)
        lower, upper = r.driver.pending_arm.watch.bracket
        await poll(r, 16)
        s = r.clock.wall()
        stamp(r, s)
        text = await tool(r, "scope_fetch", refusal="this record doesn't show it")
        assert (
            f"triggered between {hms(lower)} and {hms(upper)},"
            f" {s - upper:.1f} s before psu_output_on at {hms(s)}; this record"
            " doesn't show it; the scope is stopped; arm again"
        ) in text
        assert r.driver.pending_arm is None and not r.sim.running
        assert r.sim.trigger_mode == "AUTO" and WAVE not in r.sent
        # The fetch saw the record completed, so the earlier Single's warning ends.
        assert (await screen(r))["warnings"] == [ZERO]


async def test_trigger_after_stimulus_triggered(bench):
    async with bench() as r:
        await armed(r)
        await poll(r, 2)
        s = r.clock.wall()
        stamp(r, s)
        await poll(r)
        await triggered(r)
        lower, upper = r.driver.pending_arm.watch.bracket
        assert lower >= s
        data = await tool(r, "scope_fetch")
        assert data["trigger"] == "triggered"
        assert data["stimulus"] == ["psu", s, "psu_output_on"]
        notes = " ".join(data["notes"])
        assert hms(lower) in notes and hms(upper) in notes and hms(s) in notes
        assert LATER not in notes  # it had triggered before the fetch began


async def test_straddle_triggered_with_window_note(bench):
    async with bench() as r:
        await armed(r)
        await poll(r, 2)
        lower = r.driver.pending_arm.watch.last_ready_wall
        s = lower + 0.05
        stamp(r, s)
        await triggered(r)
        assert r.driver.pending_arm.watch.last_ready_wall == lower
        upper = r.driver.pending_arm.watch.bracket[1]
        assert lower < s <= upper
        data = await tool(r, "scope_fetch")
        assert data["trigger"] == "triggered"
        assert (
            f"The trigger came between {hms(lower)} and {hms(upper)}. What falls inside"
            " that window may have come before the trigger or after it: psu_output_on at"
            f" {hms(s)}."
        ) in data["notes"]
        assert data["stimulus"] is None


@pytest.mark.parametrize(
    ("waiting", "stimulus"),
    [(False, False), (True, False), (True, True)],
    ids=["seen_before", "during", "during_after_a_stimulus"],
)
async def test_no_stimulus_triggered_with_note(bench, waiting, stimulus):
    """A trigger that came as the fetch waited isn't put down to any stimulus: a timer
    can have sent a later one meanwhile."""
    async with bench() as r:
        await armed(r)
        if stimulus:
            stamp(r, r.clock.wall())
            await poll(r)
        if waiting:
            r.sim.signals["CH4"] = LINE
        else:
            await triggered(r)
        data = await tool(r, "scope_fetch")
        assert data["trigger"] == "triggered" and data["stimulus"] is None
        notes = " ".join(data["notes"])
        assert (LATER in notes) == waiting
        if stimulus:
            assert ", after psu_output_on at" in notes and "the last" not in notes
            return
        assert NO_STIMULUS in notes


ON, OFF = "psu_output_on", "psu_output_off"
INSIDE = "What falls inside that window may have come before the trigger or after it: "
LAST = "the last that this session or a Beamfind timer sent before it"
KEPT_NOTE = "Beamfind keeps the first stimulus since the arm and the newest 15."


@pytest.mark.parametrize(
    ("steps", "says", "named"),
    [
        (
            [ON, "trigger", OFF],
            ", after {0}, " + LAST + ". {1} followed the trigger.",
            0,
        ),
        ([ON, OFF, "trigger"], ", after {1}, " + LAST + ".", 1),
        (["trigger", ON, OFF], None, None),
        (
            [f"inside {ON}", "trigger", OFF],
            ". " + INSIDE + "{0}. {1} followed the trigger.",
            None,
        ),
        (
            [ON, f"inside {OFF}", "trigger"],
            ", after {0}. " + INSIDE + "{1}.",
            0,
        ),
        (
            [ON, "load_input_on", "trigger", "load_input_off", OFF],
            ", after {1}, "
            + LAST
            + "."
            + " Others followed the trigger, the last {3}.",
            1,
        ),
        (
            [ON, "trigger", *[OFF] * 20],
            ", after {0}. Others between {0} and {6} may be missing: "
            + KEPT_NOTE
            + " Others followed the trigger, the last {20}.",
            None,
        ),
        ([ON] * 20 + ["trigger"], ", after {19}, " + LAST + ".", 19),
        ([OFF, f"earlier {ON}", "trigger"], ", after {0}, " + LAST + ".", 0),
        ([ON, "arm", "trigger"], NO_STIMULUS, None),
        ([f"another session's {ON}", "scope_screenshot", "trigger"], NO_STIMULUS, None),
    ],
    ids=[
        "on_trigger_off",
        "on_off_trigger",
        "trigger_before_both",
        "on_inside_the_window",
        "off_inside_the_window",
        "two_instruments",
        "more_than_kept",
        "more_than_kept_before",
        "ended_out_of_order",
        "second_arm",
        "not_its_own",
    ],
)
async def test_a_trigger_after_any_stimulus_is_taken(bench, steps, says, named):
    """Switching the stimulus off again must not cost the record. The note never
    names what may have come after the trigger as what came before it."""
    async with bench() as r:
        await armed(r)
        await poll(r)
        sent = []
        for step in steps:
            if step == "trigger":
                await triggered(r)
            elif step == "arm":
                await tool(r, "scope_configure", run=False)
                await armed(r)
            else:
                *where, label = step.split()
                at, unit = r.clock.wall(), label.split("_")[0]
                if where == ["inside"]:
                    at = r.driver.pending_arm.watch.last_ready_wall + 0.05
                elif where == ["earlier"]:  # than the call that ended before it
                    at = sent[-1][1] - 0.01
                session = srv.new_session("B") if len(where) > 1 else r.session
                finish(r.app, session.token, unit, at, label)
                sent.append((unit, at, label))
                if where == ["inside"]:
                    continue
            await poll(r)
        shown = [f"{label} at {hms(at)}" for _, at, label in sent]
        if says is None:
            text = await tool(r, "scope_fetch", refusal="this record doesn't show it")
            assert f"before {shown[0]}" in text and 'record="on_screen"' in text
            assert (await screen(r))["warnings"] == [ZERO]  # the mode was put back
            return
        data = await tool(r, "scope_fetch")
        assert data["trigger"] == "triggered"
        assert says.format(*shown) in " ".join(data["notes"])
        assert data["stimulus"] == (None if named is None else list(sent[named]))


IN_THE_GAP = [(TIMER_LABEL, 0.05)]


@pytest.mark.parametrize(
    ("setting", "returning", "then", "says"),
    [
        (IN_THE_GAP, None, None, INSIDE + "{0}."),
        ([], ON, None, INSIDE + "{0}."),
        (IN_THE_GAP, None, OFF, INSIDE + "{0}. {1} followed the trigger."),
        ([(ON, -0.01)], None, None, NO_STIMULUS),
        ([(ON, 3600)], None, None, NO_STIMULUS),  # before the clock was set back
    ],
    ids=["timer", "own_call", "and_another_later", "before_the_read", "clock_set_back"],
)
async def test_what_is_sent_as_the_arm_ends_counts(
    bench, monkeypatch, setting, returning, then, says
):
    """The trigger's window opens at scope_arm's last READY read. The arm is set a bit
    later, and the call returns later still. ``setting`` is sent before the arm is
    set, so many seconds after that read. ``returning`` is sent before the return, and
    ``then`` after the trigger."""
    async with bench() as r:
        sent, driver = [], r.driver
        set_arm, sequence_call = driver._set_arm, driver.sequence_call

        def send(label, at):
            if label == TIMER_LABEL:
                r.app.record_stimulus("psu", label=label, stimulus_wall=at)
            else:
                stamp(r, at, label)
            sent.append(f"{label} at {hms(at)}")

        def set_late(arm):
            r.clock.sleep(0.1)
            for label, after in setting:
                send(label, arm.watch.last_ready_wall + after)
            set_arm(arm)

        async def return_late(call, sequence, **how):
            out = await sequence_call(call, sequence, **how)
            if returning and how["label"] == "arm":
                send(returning, r.clock.wall())
                r.clock.sleep(0.1)
            return out

        monkeypatch.setattr(driver, "_set_arm", set_late)
        monkeypatch.setattr(driver, "sequence_call", return_late)
        await armed(r)
        await triggered(r)
        if then:
            r.clock.sleep(0.1)
            send(then, r.clock.wall())
        data = await tool(r, "scope_fetch")
        assert says.format(*sent) in " ".join(data["notes"])


class Psu:
    """A second unit whose writes and commits are dated: test_app_writes' worker
    on a StampedTransport, wired to the App's admit and finished."""

    def __init__(self, r, unit_config):
        self.rig = WritesRig(r.app, r.clock, None, r.session, unit_config)
        self.worker, self.transport = self.rig.worker()

    async def run(self, fn, label="psu_output_on"):
        return await self.rig.run(self.worker, fn, label=label)

    async def close(self):
        await self.rig.close()


async def test_trigger_between_supply_preparation_and_master_write_refused(
    bench, unit_config
):
    async with bench() as r:
        psu = Psu(r, unit_config)
        try:
            await armed(r)
            await poll(r)
            prepared, release = threading.Event(), threading.Event()

            def output_on(ctx):
                ctx.send("source.voltage", {"volts": 1})
                ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
                prepared.set()
                assert release.wait(10)
                ctx.send("output.state", {"state": True})

            call = asyncio.create_task(psu.run(output_on))
            assert await asyncio.to_thread(prepared.wait, 10)
            await caught_up(r)
            # The fetch now waits for the call's end rather than guess.
            text = await tool(
                r, "scope_fetch", refusal="psu_output_on is still running"
            )
            assert "fetch again once it returns" in text
            assert r.driver.pending_arm is not None and r.sim.running
            await triggered(r)
            upper = r.driver.pending_arm.watch.bracket[1]
            r.clock.sleep(1)
            release.set()
            await call
            await caught_up(r)
            s = psu.transport.reached["OUTPUT ON"] - 0.5
            assert psu.transport.reached["VOLTAGE 1"] < upper < s
            text = await tool(r, "scope_fetch", refusal="this record doesn't show it")
            assert f"before psu_output_on at {hms(s)}" in text
            disarmed(r)
        finally:
            await psu.close()


async def test_fetch_while_the_stimulus_call_is_running_refused_and_arm_kept(
    bench, unit_config
):
    async with bench() as r:
        psu = Psu(r, unit_config)
        try:
            await armed(r)
            started, release = threading.Event(), threading.Event()

            def output_on(ctx):
                started.set()
                assert release.wait(10)
                ctx.send("output.state", {"state": True})

            call = asyncio.create_task(psu.run(output_on))
            assert await asyncio.to_thread(started.wait, 10)
            await caught_up(r)
            r.sim.signals["CH4"] = LINE
            await tool(r, "scope_fetch", refusal="psu_output_on is still running")
            # No data, nothing sent: the arm kept, the scope as it was.
            assert r.sent == [] and r.driver.pending_arm is not None
            release.set()
            await call
            await caught_up(r)
            data = await tool(r, "scope_fetch")
            assert data["trigger"] == "triggered"
            assert "psu_output_on at" in " ".join(data["notes"])
        finally:
            await psu.close()


# Both directions, through the tools


async def test_arm_then_output_on_elsewhere_then_fetch_triggered(bench, unit_config):
    async with bench() as r:
        psu = Psu(r, unit_config)
        try:
            await armed(r)
            await poll(r, 2)

            def output_on(ctx):
                ctx.send("source.voltage", {"volts": 1})
                ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
                ctx.send("output.state", {"state": True})

            await psu.run(output_on)
            await caught_up(r)
            s = psu.transport.reached["OUTPUT ON"] - 0.5
            await poll(r)
            await triggered(r)
            data = await tool(r, "scope_fetch")
            assert data["trigger"] == "triggered"
            assert data["stimulus"] == ["psu", s, "psu_output_on"]
            assert r.store.get(data["capture_id"]).label == "triggered"
            assert not r.sim.running and r.sim.trigger_mode == "AUTO"
        finally:
            await psu.close()


async def test_screenshot_and_status_while_armed_then_fetch(bench):
    async with bench() as r:
        await armed(r)
        await poll(r, 2)
        call = CallContext(
            r.session,
            r.app,
            Authority(r.session.token, r.session.label, "none"),
            None,
        )
        result = await r.driver.sequence_call(
            call,
            r.driver.trigger_state,
            label="screenshot",
            deadline_s=10,
            writes=True,
            arm_permit="screenshot",
        )
        assert result == "ready"
        attribute(r, "scope_screenshot", lease=r.observer.lease())
        await poll(r)
        status = await tool(r, "scope_status")
        assert status["pending_arm"]["polls"] >= 3
        await poll(r)
        await triggered(r)
        assert r.worker.state.health is Health.OK
        assert (await tool(r, "scope_fetch"))["trigger"] == "triggered"


async def test_two_arm_and_fetch_cycles_in_one_lease(bench):
    async with bench() as r:
        epochs = set()
        for _ in range(2):
            await armed(r)
            epochs.add(r.driver.pending_arm.lease_epoch)
            await poll(r, 2)
            await triggered(r)
            assert (await tool(r, "scope_fetch"))["trigger"] == "triggered"
            mark = len(r.tap.received)
            r.clock.sleep(0.25)
            await caught_up(r)
            # The ended arm's next poll sends nothing and stops.
            assert r.tap.received[mark:] == []
            assert not r.worker.background_scheduled(KEY)
            r.sim.signals["CH4"] = Signal()
        assert len(epochs) == 1
        assert r.app.leases.holds_lease("scope", r.session.token)


async def test_exact_cancel_while_the_watch_runs(bench):
    async with bench() as r:
        await armed(r)
        await poll(r, 3)
        data = await tool(r, "scope_configure", run=False)
        assert any("cancelled" in note for note in data["notes"])
        disarmed(r)
        mark = len(r.tap.received)
        for _ in range(2):
            r.clock.sleep(0.25)
            await caught_up(r)
        assert r.tap.received[mark:] == []
        assert not r.worker.background_scheduled(KEY)


async def test_turn_offs_go_through_while_the_watch_polls(bench):
    async with bench(supply=True) as r:
        await armed(r)
        supply = r.app.sims["supply"]
        for name in ("supply_output_off", "bench_safe"):
            await poll(r, 2)
            supply.channels["CH1"].enabled = supply.master = True
            result = await r.client.call_tool(name, {})
            assert not result.is_error, srv.text(result)
            assert supply.live() == set()
            attribute(r, "watch")
        await poll(r)
        assert r.driver.pending_arm is not None and r.sim.running
        assert r.worker.background_scheduled(KEY)


# The lease's end (moved from Task 22)


async def test_lease_end_disarms_with_notice(bench):
    async with bench() as r:
        await armed(r)
        await poll(r)
        r.clock.sleep(200)
        assert not r.app.leases.holds_lease("scope", r.session.token)
        await poll(r, kind="lease_end", restore_trigger_mode="auto")
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"
        assert [c for c in r.sent if "?" not in c][-2:] == [STOP, MODE]
        assert not r.worker.background_scheduled(KEY)
        status = await tool(r, "scope_status")
        notes = " ".join(status["notes"])
        assert LEASE_ENDED in notes and STOPPED_NOTICE in notes
        # Told once.
        status = await tool(r, "scope_status")
        assert LEASE_ENDED not in " ".join(status["notes"])
        assert r.store.list() == []


@pytest.mark.parametrize("polled", ["after", "before", "before, leased again"])
async def test_lease_gone_as_the_arm_returns(bench, polled):
    """The arm's lease ends between its last item and its call's return, which says
    so, even if another began. The watch's first poll stops the scope, whether it
    comes after the return or just before it."""
    async with bench() as r:
        finished, services, seen = r.worker._finished, r.driver.services, []

        def released(*args, **kwargs):
            finished(*args, **kwargs)
            r.app.leases.release(["scope"], r.session.token)
            if polled == "before, leased again":
                r.app.leases.touch("scope", r.session.token, "another lease")

        def holds_lease(*args):
            held = services.holds_lease(*args)
            if polled != "after" and not seen:
                seen.append(held)
                # Hold the call here until the watch has ended the arm.
                r.clock.sleep(0.25)
                with r.worker._lock:
                    r.worker._wake()
                for _ in range(500):
                    if srv.idle(r.app) and r.driver.pending_arm is None:
                        break
                    time.sleep(0.01)
            return held

        r.quiet()
        r.worker._finished = released
        r.driver._services = replace(services, holds_lease=holds_lease)
        out = await r.client.call_tool("scope_arm", {"channels": ["CH4"]})
        r.worker._finished, r.driver._services = finished, services
        assert out.is_error and LEASE_ENDED in srv.text(out), srv.text(out)
        await cleaned_up(r, None if polled == "after" else srv.text(out))


@pytest.mark.parametrize("saves", ["never", "after the STOP"])
async def test_a_fetch_that_sends_no_stop_keeps_the_arm(bench, saves):
    """Under a new lease the setup is saved before the STOP. If that fails, the arm
    stays for the watch, which needs no saved setup, even if a later write went."""
    async with bench() as r:
        await arm(r)
        r.app.leases.release(["scope"], r.session.token)
        save = r.driver.setups.save

        def fails(*args, **kwargs):
            if saves != "never":
                r.driver.setups.save = save
            raise OSError(5, "Input/output error")

        r.driver.setups.save = fails
        out = await r.client.call_tool("scope_fetch", {})
        assert out.is_error and "still pending" in srv.text(out), srv.text(out)
        await cleaned_up(r)


async def test_completed_arm_never_fetched_is_cleaned_up_at_lease_end(bench):
    async with bench() as r:
        await armed(r)
        await triggered(r)
        record = r.sim.record
        assert record.complete
        r.clock.sleep(200)
        r.mark = len(r.tap.received)
        await poll(r, kind="lease_end", restore_trigger_mode="auto")
        # Seen stopped: the mode alone is put back.
        assert [c for c in r.sent if "?" not in c and c != "HEADer OFF"] == [MODE]
        assert r.driver.pending_arm is None and r.sim.trigger_mode == "AUTO"
        assert r.sim.record is record and r.store.list() == []
        status = await tool(r, "scope_status")
        assert LEASE_ENDED in " ".join(status["notes"])


async def test_lease_epoch_change_disarms(bench):
    async with bench() as r:
        await armed(r)
        arm_record = r.driver.pending_arm
        # Held still while the session's lease lapses and a new one begins.
        r.worker.cancel_background(KEY)
        r.clock.sleep(200)
        reserved = await r.client.call_tool(
            "bench_reserve",
            {
                "instruments": ["scope"],
                "minutes": 10.0,
                "purpose": "a new lease",
                "label": "session A",
            },
        )
        assert not reserved.is_error, srv.text(reserved)
        assert r.app.leases.holds_lease("scope", r.session.token)
        assert r.app.leases.lease_epoch("scope") != arm_record.lease_epoch
        start_watch(r.driver, "scope", arm_record)
        await poll(r, kind="lease_end", restore_trigger_mode="auto")
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"
        status = await tool(r, "scope_status")
        assert LEASE_ENDED in " ".join(status["notes"])


async def test_bench_release_while_armed_ends_the_arm(bench):
    async with bench() as r:
        await armed(r)
        await poll(r, 2)
        released = await r.client.call_tool("bench_release", {"instruments": ["scope"]})
        assert not released.is_error, srv.text(released)
        attribute(r, "watch")
        await poll(r, kind="lease_end", restore_trigger_mode="auto")
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"
        assert RUN not in r.sent
        other = srv.new_session("session B")
        await srv.open_connection(r.app, other)
        async with srv.connected(r.app, "2026-07-28", other) as client:
            out = await client.call_tool("scope_configure", {"run": False})
            attribute(r, "scope_configure", lease=r.observer.lease())
            assert not out.is_error, srv.text(out)
            assert LEASE_ENDED in srv.text(out)


# Review round 1


async def test_cancelled_arm_expires(bench):
    """An arm kept when scope_arm's call is cancelled after the Single is
    recorded is watched too: the lease's end cleans it up."""
    async with bench() as r:
        r.quiet()
        entered, resume = gate(r, "*ESR?")
        task = start(r, "scope_arm", channels=["CH4"])
        try:
            await srv.wait_for(entered.is_set)
            assert r.driver.pending_arm and r.sim.running
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            resume.set()
        await srv.settle(r.app)
        assert r.app.leases.holds_lease("scope", r.session.token)
        r.clock.sleep(200)
        await caught_up(r, "lease_end")
        assert not r.app.leases.holds_lease("scope", r.session.token)
        ended = (r.driver.pending_arm is None, r.sim.running, r.sim.trigger_mode)
        assert ended == (True, False, "AUTO")


async def test_cancel_last_ready(bench):
    """An arm whose call is cancelled while its sequence still runs (at the hold's
    last READY) is set after the call has gone: it is watched all the same, so
    the lease's end cleans it up."""
    async with bench() as r:
        r.quiet()
        entered, resume = threading.Event(), threading.Event()
        ready = []

        def pause(cmd):
            if cmd == TRIGGER and r.sim.trigger_state == "READY":
                ready.append(r.clock.now)
                if ready[-1] - ready[0] >= 0.5:
                    entered.set()
                    assert resume.wait(5)

        r.tap.after = pause
        task = start(r, "scope_arm", channels=["CH4"])
        try:
            await srv.wait_for(entered.is_set)
            assert r.sim.running and r.driver.pending_arm is None
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            resume.set()
        await srv.settle(r.app)
        r.clock.sleep(200)
        await caught_up(r, "lease_end")
        assert not r.app.leases.holds_lease("scope", r.session.token)
        ended = (r.driver.pending_arm is None, r.sim.running, r.sim.trigger_mode)
        assert ended == (True, False, "AUTO")


async def test_partial_single_after_lease(bench):
    async with bench() as r:
        await armed(r)
        r.sim.turn("ACQuire:MODe", "AVErage")
        r.sim.turn("ACQuire:NUMAVg", "4")
        r.sim.press_single()
        r.sim.press_force()
        await poll(r, step=181, kind="lease_end", restore_trigger_mode="auto")
        assert r.events("stop")[-1].detail["origin"] == "remote"
        assert not r.sim.record.complete
        status = await tool(r, "scope_status")
        assert status["acquisition"]["numacq"] == 1
        r.clock.sleep(5)
        assert stop_warning(r) in (await screen(r))["warnings"]


@pytest.mark.parametrize(
    "case", ["completed", "panel", "panel_after_stop", "running", "restarted"]
)
async def test_first_screen_a_minute_after_lease_end(bench, case):
    async with bench() as r:
        r.sim.acquire()  # stays on screen after a Single stopped in READY
        warning = ZERO
        if case == "panel_after_stop":
            await interrupted(r)
            warning = stop_warning(r)
        await armed(r)
        if case in {"completed", "restarted"}:
            await triggered(r)
            assert r.sim.record.complete
            if case == "restarted":
                r.sim.press_single()
                await poll(r)
                assert r.sim.running
                r.sim.signals["CH4"] = Signal()
        elif case != "running":
            r.sim.press_stop()
            await poll(r)
            assert not r.sim.acquisitions[-1].complete
            assert r.events("stop")[-1].detail["origin"] == "panel"
        r.mark = len(r.tap.received)
        await poll(r, step=181, kind="lease_end", restore_trigger_mode="auto")
        if case in {"running", "restarted"}:
            assert STOP in r.sent and r.events("stop")[-1].detail["origin"] == "remote"
            warning = stop_warning(r)
        else:
            # Seen stopped without a restart. The watch only restores the
            # mode, so a panel stop cannot create a new Beamfind warning.
            assert STOP not in r.sent
        r.clock.sleep(60)
        assert r.sim.numacq == 0
        warnings = [ZERO] if warning == ZERO else [warning, ZERO]
        assert (await screen(r))["warnings"] == warnings


async def test_lease_stop_then_screen(bench):
    """The lease-end STOP of a waiting Single is recorded: the on-screen record
    after it carries the stopped warning, not the count-zero one."""
    async with bench() as r:
        r.sim.acquire()
        await armed(r)
        await poll(r, step=200, kind="lease_end", restore_trigger_mode="auto")
        assert not r.sim.running and not r.sim.acquisitions[-1].complete
        data = await screen(r)
        stopped = "Beamfind stopped an unfinished Single at "
        assert [w[: len(stopped)] for w in data["warnings"]][:1] == [stopped], data


async def test_lease_stop_then_panel_single_then_screen(bench):
    """An arm left to its lease's end, then a Single at the panel that completes,
    then the on-screen record: the panel's record is whole, so no stopped
    warning (oracle rule 19 agrees)."""
    async with bench() as r:
        await armed(r)
        await poll(r, step=200, kind="lease_end", restore_trigger_mode="auto")
        assert not r.sim.running and not r.sim.record.complete
        record = panel_single(r)
        data = await screen(r)
        assert r.sim.record is record and record.complete
        stopped = "Beamfind stopped an unfinished Single"
        assert not any(w.startswith(stopped) for w in data["warnings"]), data


@pytest.mark.parametrize("scale, wait", [(1, 0.25), (0.1, 0.75)])
async def test_trigger_reply_time(bench, scale, wait):
    """The fetch reports the first TRIG the driver saw, the watch's here, so its
    trigger_wall is its bracket's upper end."""
    async with bench() as r:
        r.sim.time_scale = scale
        await armed(r)
        r.sim.signals["CH4"] = LINE
        await poll(r)
        assert r.sim.running and r.sim.trigger_state == "TRIG"
        first = r.driver.pending_arm.watch.first_triggered_wall
        await poll(r, step=wait)
        d = await tool(r, "scope_fetch")
        assert d["trigger"] == "triggered" and d["bracket"][1] == first
        assert d["trigger_wall"] == first
