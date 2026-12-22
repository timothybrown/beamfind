"""An arm that outlasts its call: scope_arm leaves a Single waiting, scope_fetch
takes its record, and every other write is refused in between."""

import dataclasses
import errno

import pytest
import test_server as srv
from scope import test_capture
from scope.test_capture import ALL, FORCE, LIMIT, RUN, STOP, TRIGGER, WAVE
from scope_oracle import kept_words

from beamfind.effects import Effect
from beamfind.instruments.base import CallContext
from beamfind.scope.captures import CaptureStaging
from beamfind.sim.tek_mso2000 import LINE, Signal
from beamfind.workers import Authority

pytestmark = pytest.mark.anyio
bench = test_capture.bench

PENDING = "pending arm"
NO_ARM = "no pending arm for this session"
TRIGGERING = (
    "the trigger source is already triggering, so a transient can't be caught this way"
)
RECONNECTED = (
    "the scope reconnected (unplugged, power-cycled or re-authorized), so the arm"
    " was lost; arm again"
)
LEASE_ENDED = "the arm ended with the lease"
MAY_BE_ARMED = "the scope may still be armed in Normal trigger mode"
MODE = "TRIGger:A:MODe AUTO"
PATTERN = {
    "type": "pattern",
    "pattern": {"D8": "low"},
    "when": {"longer_than_s": 1e-6},
}
STATE = {
    "type": "state",
    "pattern": {"D9": "low"},
    "clock": {"line": "D8", "edge": "falling"},
}


async def tool(r, name, *, refusal=None, client=None, **args):
    r.mark = len(r.tap.received)
    out = await (client or r.client).call_tool(name, args)
    if client is None:
        r.observer.check(args, out, name)
    if refusal is not None:
        assert out.is_error, out.structured_content
        assert refusal in srv.text(out), srv.text(out)
        assert not out.structured_content
        assert not list(r.store.root.glob(".staging/*"))
        return srv.text(out)
    assert not out.is_error, srv.text(out)
    return out.structured_content


async def arm(r, **args):
    """A Single left waiting on a source that doesn't trigger."""
    r.quiet()
    data = await tool(r, "scope_arm", channels=["CH4"], **args)
    assert r.driver.pending_arm is not None
    assert r.sim.running and r.sim.trigger_mode == "NORM"
    assert r.sim.trigger_state == "READY"
    return data


def disarmed(r):
    """No data, the arm over, the scope stopped with its trigger mode put back."""
    assert r.driver.pending_arm is None
    assert not r.sim.running
    assert r.sim.trigger_mode == "AUTO"
    assert WAVE not in r.sent
    assert r.store.list() == []


async def test_arm_then_fetch_triggered_without_stimulus(bench):
    async with bench() as r:
        for name in ("scope_arm", "scope_fetch"):
            spec = r.app.registry.get(name)
            assert spec.effect == Effect.CONFIGURE and not spec.marked
        data = await arm(r)
        assert data["channels_turned_on"] == []
        assert data["armed_wall"] <= r.clock.wall()
        assert data["ready_after_s"] >= r.sim.stale_s
        assert r.sent.count(RUN) == 1 and r.sent.index(STOP) < r.sent.index(RUN)
        r.sim.signals["CH4"] = LINE
        r.clock.sleep(1)
        fetched = await tool(r, "scope_fetch")
        assert fetched["trigger"] == "triggered" and fetched["stimulus"] is None
        assert r.store.get(fetched["capture_id"]).label == "triggered"
        assert fetched["summaries"]["CH4"]["points"] == r.sim.record.length
        assert r.sim.record.complete and not r.sim.record.untriggered
        assert RUN not in r.sent and FORCE not in r.sent
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"
        assert MODE in r.sent


async def test_arm_after_a_completed_single_still_arms(bench):
    async with bench(stale_s=1.4, linger_s=5) as r:
        await r.call()
        assert r.sim.trigger_state == "TRIG"
        await arm(r)
        data = await tool(r, "scope_fetch", timeout_s=0, if_no_trigger="force")
        assert data["trigger"] == "forced"
        assert r.sim.record.id == 2 and r.sim.record.complete


async def test_arm_refuses_a_source_already_triggering(bench):
    # READY counts as the fill ends, but doesn't hold: the next polls read TRIG
    # or stopped.
    async with bench() as r:
        r.quiet()
        r.sim.signals["CH4"] = Signal("sine", 0.3, 3000)
        await tool(r, "scope_arm", channels=["CH4"], refusal=TRIGGERING)
        disarmed(r)
        r.stopped()


async def test_arm_refuses_a_source_already_triggering_before_ready(bench):
    # The fill ends between two polls, so TRIG is read before any READY.
    async with bench(fill_s=1.55) as r:
        r.quiet()
        r.sim.signals["CH4"] = Signal("sine", 0.3, 3000)
        await tool(r, "scope_arm", channels=["CH4"], refusal=TRIGGERING)
        disarmed(r)
        r.stopped()


async def test_fetch_without_arm_refused(bench):
    async with bench() as r:
        await tool(r, "scope_fetch", refusal=NO_ARM)
        assert r.sent == []


async def test_fetch_waits_for_a_running_single(bench):
    async with bench() as r:
        await arm(r)
        r.after(
            TRIGGER,
            lambda: r.sim.signals.__setitem__("CH4", LINE),
            when=lambda: r.sent.count(TRIGGER) == 5,
        )
        start = r.clock.monotonic()
        data = await tool(r, "scope_fetch", timeout_s=5)
        assert data["trigger"] == "triggered"
        assert r.sim.record.complete and r.sim.record.trigger_t > start + 0.3
        assert r.driver.pending_arm is None and not r.sim.running


async def test_replug_while_armed_loses_the_arm(bench):
    async with bench() as r:
        await arm(r)
        # Task 23's watch would end the arm at the replug: held still here.
        r.worker.cancel_background("arm-watch:scope")
        generation = r.worker.state.generation
        r.sim.gone = True
        assert (await r.client.call_tool("scope_status", {})).is_error
        r.sim.gone = False
        status = await r.client.call_tool("scope_status", {})
        assert not status.is_error, srv.text(status)
        lost = status.structured_content["pending_arm"]["lost"]
        assert lost.startswith(RECONNECTED) and MAY_BE_ARMED in lost, lost
        r.mark = len(r.tap.received)
        out = await r.client.call_tool("scope_fetch", {})
        assert out.is_error and RECONNECTED in srv.text(out), srv.text(out)
        assert r.worker.state.generation > generation
        disarmed(r)


async def test_an_arm_whose_lease_is_gone_as_it_returns_is_cleaned_up(bench):
    # The lease manager says the session holds no lease once the claim is
    # given up: the race with an expiry, without its timing.
    async with bench() as r:
        r.quiet()
        r.driver._services = dataclasses.replace(
            r.driver.services, holds_lease=lambda unit, session: False
        )
        text = await tool(
            r, "scope_arm", channels=["CH4"], refusal="the arm wasn't recorded"
        )
        assert "stopped and its trigger mode put back" in text, text
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"


async def test_a_write_after_a_replug_ends_the_lost_arm_and_goes_ahead(bench):
    async with bench() as r:
        await arm(r)
        # Task 23's watch would end the arm at the replug: held still here.
        r.worker.cancel_background("arm-watch:scope")
        r.sim.gone = True
        assert (await r.client.call_tool("scope_status", {})).is_error
        r.sim.gone = False
        assert not (await r.client.call_tool("scope_status", {})).is_error
        assert r.driver.pending_arm is not None
        data = await tool(r, "scope_configure", timebase={"seconds_per_div": 0.001})
        notes = " ".join(data["notes"])
        assert RECONNECTED in notes and MAY_BE_ARMED in notes, notes
        assert r.driver.pending_arm is None
        # Nothing sent for the arm: the scope is left as it is.
        assert STOP not in r.sent and MODE not in r.sent
        assert r.sim.running and r.sim.trigger_mode == "NORM"
        status = await tool(r, "scope_status")
        assert status["pending_arm"] is None


@pytest.mark.parametrize(
    "name, args",
    [
        ("scope_configure", {"run": False, "trigger": {"mode": "auto"}}),
        ("scope_configure", {"run": False, "channels": {"CH1": {}}}),
        ("scope_configure", {"run": True}),
        ("scope_configure", {"channels": {"CH1": {"enabled": True}}}),
        ("scope_capture", {"channels": ["CH4"]}),
        ("scope_arm", {"channels": ["CH4"]}),
        ("command_set", {"instrument": "scope", "command": MODE}),
    ],
)
async def test_every_write_refused_while_armed_except_exact_run_false(
    bench, name, args
):
    async with bench() as r:
        await arm(r)
        text = await tool(r, name, refusal=PENDING, **args)
        assert "scope_fetch" in text and '{"run": false}' in text
        assert r.sent == []
        assert r.driver.pending_arm is not None
        assert r.sim.running and r.sim.trigger_mode == "NORM"
        # The arm still waits, and is still fetched.
        r.sim.signals["CH4"] = LINE
        assert (await tool(r, "scope_fetch"))["trigger"] == "triggered"


async def test_restore_refused_while_armed(bench):
    async with bench() as r:
        snapshot = await tool(r, "scope_setup_snapshot")
        await arm(r)
        await tool(
            r, "scope_setup_restore", setup_id=snapshot["setup"]["id"], refusal=PENDING
        )
        assert r.sent == []
        assert r.sim.running and r.driver.pending_arm is not None


async def test_screenshot_allowed_while_armed(bench):
    """The screenshot's own permit passes the guard; with none, the same sequence
    is refused. Its settings' forms come with its task, so this one only reads."""
    async with bench() as r:
        await arm(r)
        call = CallContext(
            r.session,
            r.app,
            Authority(r.session.token, r.session.label, "none"),
            None,
        )

        def shot(ctx):
            return r.driver.trigger_state(ctx)

        async def run(permit):
            return await r.driver.sequence_call(
                call,
                shot,
                label="screenshot",
                deadline_s=10,
                writes=True,
                arm_permit=permit,
            )

        r.mark = len(r.tap.received)
        assert await run("screenshot") == "ready"
        assert r.sent[0] == "HEADer OFF"
        with pytest.raises(Exception, match=PENDING):
            await run(None)
        assert r.sim.running and r.driver.pending_arm is not None
        r.sim.signals["CH4"] = LINE
        assert (await tool(r, "scope_fetch"))["trigger"] == "triggered"


@pytest.mark.parametrize(
    "args",
    [
        {"run": False},
        {"run": False, "channels": {}, "timebase": {}, "trigger": {}},
        {"run": False, "acquisition": {"mode": None}, "trigger": {"mode": None}},
    ],
)
async def test_run_false_cancels_the_arm(bench, args):
    async with bench() as r:
        await arm(r)
        data = await tool(r, "scope_configure", **args)
        assert data["run"] == {"requested": False, "accepted": False}
        assert any("arm" in note for note in data["notes"]), data["notes"]
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"
        assert r.driver.stopped_single(r.worker.state.generation)
        await tool(r, "scope_fetch", refusal=NO_ARM)
        await tool(r, "scope_configure", trigger={"mode": "auto"})


async def test_a_cancel_sends_an_ignored_stop_again(bench):
    async with bench() as r:
        await arm(r)
        r.tap.drop = lambda c: c == STOP and r.sent.count(STOP) == 1
        data = await tool(r, "scope_configure", run=False)
        assert r.sent.count(STOP) == 2
        assert data["run"] == {"requested": False, "accepted": False}
        assert r.driver.pending_arm is None
        assert not r.sim.running and r.sim.trigger_mode == "AUTO"


async def test_a_cancel_not_seen_to_stop_keeps_the_arm_and_its_mode(bench):
    async with bench() as r:
        await arm(r)
        r.tap.drop = lambda c: c == STOP
        text = await tool(r, "scope_configure", run=False, refusal="still running")
        assert "still pending" in text and "may still be armed in Normal" in text
        assert r.sent.count(STOP) == 2 and MODE not in r.sent
        assert r.driver.pending_arm is not None
        assert r.sim.running and r.sim.trigger_mode == "NORM"
        # The guard still holds, and a cancel that stops ends the arm.
        await tool(r, "scope_configure", trigger={"mode": "auto"}, refusal=PENDING)
        r.tap.drop = None
        await tool(r, "scope_configure", run=False)
        disarmed(r)


async def test_run_false_without_an_arm_is_unchanged(bench):
    async with bench() as r:
        r.quiet()
        r.sim.trigger_mode = "NORM"
        r.sim.press_single()
        data = await tool(r, "scope_configure", run=False)
        assert not any("arm" in note for note in data["notes"])
        assert r.sim.trigger_mode == "NORM"
        assert MODE not in r.sent


async def test_other_session_status_answers_capture_refused(bench):
    async with bench() as r:
        await arm(r)
        holder = f"held by session A ({r.session.public_id})"
        other = srv.new_session("session B")
        await srv.open_connection(r.app, other)
        async with srv.connected(r.app, "2026-07-28", other) as client:
            status = await tool(r, "scope_status", client=client)
            assert status["pending_arm"]["session_public_id"] == r.session.public_id
            for name, args in [
                ("scope_capture", {"channels": ["CH4"]}),
                ("scope_fetch", {}),
                ("scope_configure", {"run": False}),
                ("scope_arm", {"channels": ["CH4"]}),
            ]:
                await tool(r, name, refusal=holder, client=client, **args)
        assert r.driver.pending_arm is not None and r.sim.running


async def test_fetch_timeout_returns_nothing(bench):
    async with bench() as r:
        await arm(r)
        start = r.clock.monotonic()
        await tool(
            r,
            "scope_fetch",
            timeout_s=2,
            refusal="no trigger in 2 s; scope stopped; nothing captured",
        )
        assert FORCE not in r.sent
        assert not r.sim.record.complete
        assert r.events("stop")[-1].t - start == pytest.approx(2, abs=0.21)
        disarmed(r)
        assert r.driver.stopped_single(r.worker.state.generation)


@pytest.mark.parametrize("natural", [False, True])
async def test_fetch_force_label(bench, natural):
    async with bench() as r:
        await arm(r)
        if natural:
            r.sim.signals["CH4"] = LINE
            r.clock.sleep(1)
        data = await tool(r, "scope_fetch", timeout_s=0, if_no_trigger="force")
        assert data["trigger"] == ("triggered" if natural else "forced")
        assert (FORCE in r.sent) is not natural
        assert r.sim.record.complete
        assert r.driver.pending_arm is None and not r.sim.running
        assert r.sim.trigger_mode == "AUTO"


async def test_a_fetched_record_clears_the_interrupted_single(bench):
    async with bench() as r:
        r.quiet()
        r.sim.trigger_mode = "NORM"
        r.sim.press_single()
        await tool(r, "scope_configure", run=False)
        generation = r.worker.state.generation
        assert r.driver.stopped_single(generation)
        r.sim.trigger_mode = "AUTO"
        await arm(r)
        assert r.driver.stopped_single(generation)
        await tool(r, "scope_fetch", timeout_s=0, if_no_trigger="force")
        assert not r.driver.stopped_single(generation)


async def test_status_shows_the_pending_arm(bench):
    async with bench() as r:
        assert (await tool(r, "scope_status"))["pending_arm"] is None
        armed = await arm(r)
        # Task 23's watch would poll in the half second: held still here.
        r.worker.cancel_background("arm-watch:scope")
        r.clock.sleep(0.5)
        status = await tool(r, "scope_status")
        view = status["pending_arm"]
        assert view["session_public_id"] == r.session.public_id
        assert view["armed_wall"] == armed["armed_wall"]
        assert view["last_ready_wall"] is not None
        assert view["last_ready_wall"] <= armed["armed_wall"]
        assert view["first_triggered_wall"] is None and view["done_wall"] is None
        assert view["bracket"] is None and view["lost"] is None
        assert [cmd for cmd in r.sent if "?" not in cmd] == ["HEADer OFF"]
        assert r.sim.running and r.driver.pending_arm is not None
        await tool(r, "scope_fetch", timeout_s=0, if_no_trigger="force")
        assert (await tool(r, "scope_status"))["pending_arm"] is None


@pytest.mark.parametrize("mode", ["AVE", "PEAKDETECT"])
async def test_arm_refused_in_average_or_another_mode(bench, mode):
    async with bench() as r:
        r.sim.acq_mode = mode
        r.quiet()
        text = await tool(r, "scope_arm", channels=["CH4"], refusal="Sample")
        assert mode in text
        r.unchanged()
        assert r.driver.pending_arm is None


async def test_arm_refused_when_the_delay_is_unreadable(bench):
    async with bench() as r:
        r.quiet()
        r.reply("HORizontal:DELay:TIMe?", b"??")
        await tool(r, "scope_arm", channels=["CH4"], refusal="horizontal delay")
        r.unchanged()


@pytest.mark.parametrize(
    "trigger, setting, value, changed",
    [
        ({}, "MODe", "AUTO", None),
        ({}, "ACQuire:MODe", "AVErage", None),
        ({}, "EDGE:SOUrce", "LINE", "source"),
        ({}, "EDGE:SOUrce", "D0", "source, level_v"),
        ({}, "EDGE:SLOpe", "FALL", "slope"),
        ({}, "LEVel:CH4", "0.5", "level_v"),
        ({}, "HOLDoff:TIMe", "1e-6", "holdoff_s"),
        ({}, "TYPe", "LOGic", "type"),
        (PATTERN, "TYPe", "EDGe", "type"),
        (PATTERN, "LOGIc:INPut:D8", "HIGH", "pattern"),
        (PATTERN, "LOGIc:PATtern:DELTatime", "2e-6", "when"),
        (STATE, "LOGIc:INPut:CLOCk:EDGE", "RISe", "clock"),
    ],
)
async def test_fetch_refused_after_a_change_at_the_panel(
    bench, trigger, setting, value, changed
):
    async with bench() as r:
        if trigger:
            await tool(r, "scope_configure", trigger=trigger)
        await arm(r)
        r.sim.signals["CH4"] = LINE
        r.sim.turn(setting if "ACQ" in setting else f"TRIGger:A:{setting}", value)
        r.sim.script_logic_trigger(1000)  # used only by a logic trigger
        r.clock.sleep(4)
        if changed:  # a record that the new setting triggered
            assert not r.sim.running and r.sim.record.complete
        refusal = f"the trigger's {changed} changed since the arm" if changed else ""
        await tool(r, "scope_fetch", refusal=refusal)
        assert r.driver.pending_arm is None and not r.sim.running
        assert r.sim.trigger_mode == "AUTO"
        assert r.store.list() == []


async def test_arm_trusts_a_held_ready_after_a_missed_armed_window(bench):
    async with bench(stale_s=1.4, fill_s=1.0, linger_s=5) as r:
        r.quiet()
        await r.call(timeout_s=1, refusal="no trigger")
        assert r.sim.trigger_state == "READY"
        seen = []
        r.tap.after = lambda text: (
            seen.append(r.sim.trigger_state) if text == TRIGGER else None
        )
        await arm(r)
        r.tap.after = None
        # The fill ended inside the stale interval: ARMED was never shown.
        assert seen and set(seen) == {"READY"}
        data = await tool(r, "scope_fetch", timeout_s=0, if_no_trigger="force")
        assert data["trigger"] == "forced"


async def test_arm_neither_ready_nor_triggered_refuses(bench):
    async with bench(fill_s=100) as r:
        r.quiet()
        text = await tool(
            r, "scope_arm", channels=["CH4"], refusal="the scope didn't reach READY in"
        )
        assert "nothing armed" in text
        # The bound: the pre-trigger fill with its margin and 3 s more. The delay
        # is on at 0 s, so half the 0.4 s record comes before the trigger.
        assert r.sim.delay_mode and r.sim.delay_time == 0
        assert r.events("stop")[-1].t - r.events("run")[-1].t == pytest.approx(
            0.2 + 1.5 + 3, abs=0.11
        )
        disarmed(r)
        r.stopped()
        assert r.driver.stopped_single(r.worker.state.generation)


async def test_panel_single_after_done_before_fetch_refused(bench):
    async with bench() as r:
        await arm(r)
        # The fetch's own refusal: the watch held still, a due poll would see
        # the restart first.
        r.worker.cancel_background("arm-watch:scope")
        r.sim.signals["CH4"] = LINE
        r.clock.sleep(1)
        assert not r.sim.running and r.sim.record.complete
        # Task 23's watch records the Single done; this stands in for its poll.
        r.driver.pending_arm.watch.done_wall = r.clock.wall()
        r.sim.signals["CH4"] = Signal()
        r.sim.press_single()
        r.clock.sleep(0.2)
        await tool(r, "scope_fetch", refusal="started again")
        disarmed(r)


async def test_command_set_has_no_permit_while_armed(bench):
    async with bench() as r:
        await arm(r)
        args = {"instrument": "scope", "command": MODE}
        await tool(r, "command_set", refusal=PENDING, **args)
        assert r.sent == []
        query = await tool(
            r, "command_query", instrument="scope", command="TRIGger:A:MODe?"
        )
        assert query["reply"].strip().upper().startswith("NORM")
        assert r.sim.running and r.driver.pending_arm is not None


async def test_turn_offs_go_through_while_armed(bench):
    async with bench(supply=True) as r:
        await arm(r)
        supply = r.app.sims["supply"]
        for name in ("supply_output_off", "bench_safe"):
            supply.channels["CH1"].enabled = supply.master = True
            assert supply.live() == {"CH1"}
            result = await r.client.call_tool(name, {})
            assert not result.is_error, srv.text(result)
            assert supply.live() == set()
        assert r.sim.running and r.driver.pending_arm is not None


@pytest.mark.parametrize("full", [None, "prune", "check_space", "stage"])
async def test_fetch_after_the_lease_ended_disarms(bench, monkeypatch, full):
    # Even with no room on the disk: that clean-up stores nothing.
    def refuse(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    async with bench() as r:
        await arm(r)
        if full:
            monkeypatch.setattr(r.store, full, refuse)
        # Task 23's watch would clean up at the lease's end: held still here.
        r.worker.cancel_background("arm-watch:scope")
        r.clock.sleep(200)
        assert not r.app.leases.holds_lease("scope", r.session.token)
        lost = (await tool(r, "scope_status"))["pending_arm"]["lost"]
        assert lost.startswith(LEASE_ENDED)
        await tool(r, "scope_fetch", refusal=LEASE_ENDED)
        disarmed(r)
        # The clean-up's writes are the new lease's first: its setup is kept.
        assert r.sent.index("SET?") < r.sent.index(STOP)


@pytest.mark.parametrize(
    ("refuses", "kept"),
    [("check_space", True), ("stage", True), ("transfer", False)],
)
async def test_a_full_disk_costs_the_arm_only_once_the_scope_was_stopped(
    bench, monkeypatch, refuses, kept
):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    async with bench() as r:
        await arm(r)
        if not kept:
            r.sim.signals["CH4"] = LINE
        with monkeypatch.context() as patch:
            if kept:
                patch.setattr(r.store, refuses, full)
            else:
                patch.setattr(CaptureStaging, "add_channel", full)
            text = await tool(r, "scope_fetch", refusal="No space left on device")
        if not kept:
            assert "the scope was stopped and the arm ended" in text
            assert r.driver.pending_arm is None and not r.sim.running
            assert 'record="on_screen"' in text
            again = {"channels": ["CH4"], "record": "on_screen"}
            saved = await r.client.call_tool("scope_capture", again)
            assert not saved.is_error, srv.text(saved)
            return
        assert "The arm is still pending" in text and '{"run": false}' in text
        assert "call bench_reserve for scope now" in text
        assert [c for c in r.sent if "?" not in c] == ["HEADer OFF"]
        assert r.driver.pending_arm is not None
        assert r.sim.running and r.sim.trigger_mode == "NORM"
        reserved = {"instruments": ["scope"], "minutes": 5}
        await tool(r, "bench_reserve", **reserved, purpose="disk", label="disk")
        r.sim.signals["CH4"] = LINE
        assert (await tool(r, "scope_fetch"))["trigger"] == "triggered"


async def test_fetch_over_the_limit_refused_before_any_write(bench):
    async with bench() as r:
        r.sim.time_scale = 5
        r.sim.delay_mode = True
        r.sim.delay_time = 25
        await arm(r)
        await tool(r, "scope_fetch", timeout_s=60, refusal="over the 120 s limit")
        assert r.sent == []
        assert r.sim.running and r.driver.pending_arm is not None
        await tool(r, "scope_configure", run=False)
        assert r.driver.pending_arm is None


@pytest.mark.parametrize("query", ["ACQuire:STATE?", "ACQuire:NUMACq?", TRIGGER])
async def test_unknown_state_reply_during_a_fetch_quarantines(bench, query):
    async with bench() as r:
        await arm(r)
        previous = r.worker.state.generation
        r.reply(query, b"?", when=lambda: r.sim.connection == 0)
        await tool(r, "scope_fetch", refusal="while waiting")
        assert r.worker.state.generation > previous
        assert r.driver.pending_arm is None


# --- The digital lines ----------------------------------------------------------------


async def arm_lines(r, *names):
    """D0 and D9 on, D9 rising after READY, and a Single left waiting on CH4."""
    r.digital("D0", "D9")
    r.quiet()
    await tool(r, "scope_arm", channels=list(names))
    # The watch is held still, so what the fetch reads is the only evidence.
    r.worker.cancel_background("arm-watch:scope")
    r.sim.signals["CH4"] = LINE
    r.clock.sleep(1)
    assert not r.sim.running and r.sim.record.complete


async def test_the_arm_keeps_the_lines_it_was_asked_for(bench):
    async with bench() as r:
        await arm_lines(r, "digital", "CH4")
        r.sim.turn("SELect:D3", "ON")  # after the record: not one of the arm's
        data = await tool(r, "scope_fetch")
        assert data["trigger"] == "triggered"
        record = r.store.get(data["capture_id"])
        assert record.digital.lines.asked == ("D0", "D9")
        assert record.digital.lines.on == ("D0", "D3", "D9")
        words = r.store.load(record.id, "digital").tobytes()
        assert words == kept_words(r.sim.record) and any(words)
        assert [w.detail["source"] for w in r.events("waveform")] == ["CH4", "DIG"]


@pytest.mark.parametrize(
    ("at", "query", "reply", "refusal"),
    [
        ("fetch", "D9:THREshold?", b"2.0000", "D9's threshold changed since the arm"),
        ("fetch", "D9:LABel?", b'"CLK"', "D9's label changed since the arm"),
        ("fetch", "SELect:D9?", b"0", "D9 is off"),
        ("fetch", "D9:THREshold?", b"?", None),
        ("fetch", "D9:LABel?", b"?", None),
        ("fetch", "TRIGger:A:EDGE:SLOpe?", b"?", "couldn't read the trigger's slope"),
        ("arm", "TRIGger:A:EDGE:SLOpe?", b"?", None),
    ],
)
async def test_a_line_or_trigger_changed_while_armed_refuses_the_fetch(
    bench, at, query, reply, refusal
):
    # A label or threshold that can't be read shows no change, so it costs nothing.
    # Neither does a trigger setting that wasn't read at the arm.
    async with bench() as r:
        call = "arm"
        r.reply(query, reply, when=lambda: call == at)
        await arm_lines(r, "D0", "D9")
        call = "fetch"
        await tool(r, "scope_fetch", refusal=refusal)
        assert (WAVE in r.sent) == (refusal is None)
        assert r.driver.pending_arm is None


async def test_the_largest_fetch_with_lines_takes_42_seconds(bench):
    async with bench() as r:
        r.sim.time_scale = 0.001
        r.sim.record_length = 1_000_000
        r.quiet()
        await tool(r, "scope_arm", channels=ALL)
        message = await tool(r, "scope_fetch", timeout_s=43, refusal=LIMIT)
        assert "1250000 points × 4 bytes for the digital lines" in message
        assert r.sent == [] and r.driver.pending_arm is not None
        await tool(r, "scope_fetch", timeout_s=42, refusal="no trigger in 42 s")
