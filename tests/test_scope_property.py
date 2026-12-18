"""Stateful scope tests through MCP, on the two units of the example bench."""

import itertools
import re
import tempfile
import threading
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
import test_server as srv
from conftest import WALL_START, FakeClock
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from scope.capture_observer import NOTE, Observer
from scope.conformance import DeviceTap
from scope.test_on_screen import REPLUG_XFAIL, STOPPED, ZERO
from scope_oracle import (
    COUNT_ZERO_WARNING,
    PANEL_NOTE,
    STOPPED_WARNING,
    WINDOW_NOTE,
    ArmWindow,
    Quarantine,
    ScopeObserved,
    ScopeOracle,
    ScopeSequence,
    ToolOutcome,
    WriteEvent,
)
from test_safety_property import SETTINGS, _call_as

from beamfind.app import App
from beamfind.config import load_bench
from beamfind.scope.capture import COUNT_SETTLE_S
from beamfind.scope.watch import WATCH_INTERVAL_S
from beamfind.sim.keithley2230 import Sim2230
from beamfind.sim.tek_mso2000 import LINE, Signal, SimMSO2000
from beamfind.workers import PROBE, SequenceContext

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy/bench.example.toml"
STATE_ROOT: Path | None = None
CHANNELS = st.sampled_from([["CH4"], ["CH1"], ["CH4", "CH2"]])
TIMEOUT = st.sampled_from([0, 1, 4])
POLICY = st.sampled_from(["error", "force"])


@pytest.fixture(autouse=True, scope="module")
def _state_root(tmp_path_factory):
    global STATE_ROOT
    STATE_ROOT = tmp_path_factory.mktemp("scope")
    yield
    STATE_ROOT = None


class History(Observer):
    """Observe one service from its first connect through shutdown."""

    def __init__(self, sim, tap, clock, session, patch):
        self.sim, self.clock, self.session = sim, clock, session
        self.order = itertools.count().__next__
        self.ports = set()
        self.syncs = []
        self.command = None
        self.arm = None
        self.mode = None
        self.history = ScopeObserved(
            "start",
            wall_of_sim=lambda t: WALL_START + t,
            state_lag_s=sim.stale_s,
            poll_interval_s=WATCH_INTERVAL_S,
        )
        # The scope keeps its acquisitions across a clean service restart.
        # The new connection's own I/O begins at startup. Retain the physical
        # history that establishes the provenance of a record still on screen.
        self.history.sim_log.extend(
            e for e in sim.log if e.kind in {"run", "acquisition", "stop", "panel"}
        )
        self.start = len(sim.log) - len(self.history.sim_log)
        self.observe_device(tap, patch)
        transact = SequenceContext._transact

        def observed(ctx, text, query, deadline_s=None):
            if ctx.unit.name == "supply":
                if (
                    ctx.authority.session == session.token
                    and query is None
                    and not (ctx._worker_io or ctx._framing)
                ):
                    self.history.other_writes.append(
                        (clock.wall(), "supply", session.public_id, ctx._item.label)
                    )
                return transact(ctx, text, query, deadline_s)
            name = self._owner(ctx)
            sequence = self.history.sequences[name]
            previous = self.command
            wall, order = clock.wall(), self.order()
            try:
                return transact(ctx, text, query, deadline_s)
            finally:
                if self.command is not previous:
                    seq = self.command["seq"]
                    sequence.commands += (seq,)
                    if ctx._framing:
                        sequence.framing |= {seq}
                elif sim.stalled:
                    self.history.writes.append(
                        WriteEvent(wall, self.sim.connection, text, name, order)
                    )

        patch.setattr(SequenceContext, "_transact", observed)

    def attach(self, app, patch, usb):
        self.app, self.worker = app, app.workers["scope"]
        self.oracle = ScopeOracle(catalog=app.catalogs["scope"])
        self.audit_start = len(app.journal.recent_audit(100000))
        self.observe_disk(patch)
        worker = self.worker
        # Restarting the service leaves the simulated kernel and its devnum intact.
        if usb is not None:
            worker._usb = usb
        self.usb = usb = worker._usb
        h = self.history
        h.expected_usb = (usb.vid, usb.pid, usb.serial)
        run, reset, change = worker._run_incident, usb.reauthorize, worker._set_incident

        def incident(ctx):
            device = usb.current
            h.quarantines.append(
                Quarantine(
                    len(h.quarantines) + 1,
                    self.clock.wall(),
                    self.sim.connection,
                    device.usb_path,
                    device.devnum,
                    order=self.order(),
                )
            )
            return run(ctx)

        def reauthorize(device, **kwargs):
            n = h.quarantines[-1].incident_id
            h.reauthorizations.append(
                (n, device.usb_path, device.vid, device.pid, device.serial)
            )
            h.reauthorization_walls[n] = self.clock.wall()
            h.reauthorization_order[n] = self.order()
            reset(device, **kwargs)
            self.events()
            h.reauthorization_completed[n] = self.clock.wall()
            h.reauthorization_completed_order[n] = self.order()

        def changed(value):
            if value is None and worker.incident is not None:
                h.quarantines[-1] = replace(
                    h.quarantines[-1],
                    until_wall=self.clock.wall(),
                    until_order=self.order(),
                )
            change(value)

        patch.setattr(worker, "_run_incident", incident)
        patch.setattr(usb, "reauthorize", reauthorize)
        patch.setattr(worker, "_set_incident", changed)

    def _owner(self, ctx):
        if self.sim.connection not in self.history.links and (
            device := self.usb.current
        ):
            self.history.links[self.sim.connection] = (device.usb_path, device.devnum)
        if ctx.authority is PROBE:
            kind = "probe"
        elif ctx._stage in ("identify", "on_connect") or ctx._item.startup:
            kind = "connect"
        elif ctx._item.background:
            kind = (
                "lease_end"
                if self.app.drivers["scope"].arm_permit == "cleanup"
                else "watch"
            )
        else:
            return self.call
        if ctx is not getattr(self, "last_ctx", None) or kind != self.last_kind:
            self.last_ctx, self.last_kind = ctx, kind
            self.background = self.sequence(kind)
        return self.background

    def sequence(self, tool, args=None):
        h = self.history
        name = f"{tool}-{len(h.sequences)}"
        h.step = name
        h.sequences[name] = ScopeSequence(
            tool,
            arguments=args or {},
            session=self.session.public_id,
            arm=self.arm if tool == "scope_fetch" else None,
            restore_trigger_mode=self.mode,
        )
        return name

    def result(self, result):
        h = self.history
        seq = h.sequences[self.call]
        seq.end_wall, seq.end_order = self.clock.wall(), self.order()
        seq.lease = self.lease()
        commands = set(seq.commands)
        events = [
            (i, e)
            for i, e in enumerate(h.sim_log)
            if e.kind in ("command", "waveform") and e.detail["seq"] in commands
        ]
        if result.is_error:
            refusal = srv.text(result)
            fields = {"refusal": refusal, "has_data": bool(result.structured_content)}
            if "no trigger in" in refusal or "didn't complete in time" in refusal:
                index, last = next(
                    (i, e)
                    for i, e in reversed(events)
                    if e.detail.get("text") == "TRIGger:STATE?"
                )
                fields.update(
                    timeout_wall=h.wall_of_sim(last.t),
                    timeout_order=h.event_order[index],
                )
        elif seq.kind in ("scope_capture", "scope_fetch"):
            fields = self._capture(result.structured_content, events)
        else:
            fields = {}
            if seq.kind == "scope_arm":
                run = next(
                    e.detail["seq"]
                    for _, e in events
                    if e.detail.get("text") == "ACQuire:STATE RUN"
                )
                h.arms.append(ArmWindow(self.call, run))
                self.arm = self.call
                self.arm_connection = self.sim.connection
        h.results.append(ToolOutcome(seq.kind, seq.session, self.call, **fields))

    def _capture(self, data, events):
        h = self.history
        store = self.app.capture_store
        key = data["capture_id"]
        record = store.get(key)
        assert record.session_public_id == self.session.public_id
        assert data["trigger"] == record.label
        assert data["settings"]["acquisition"]["numacq"] == record.numacq
        samples = {ch: store.load(key, ch).tobytes() for ch in record.channels}
        for _, event in events:
            if event.kind != "waveform":
                continue
            d = event.detail
            ch, acquisition = d["source"], d["acquisition"]
            h.transfers.append((key, ch, str(acquisition or "")))
            h.transfer_commands[key, ch] = d["seq"]
            if acquisition is not None:
                source = next(r for r in self.sim.acquisitions if r.id == acquisition)
                codes = self.sim._record_codes(source, ch)
                if source.mode == "AVE":
                    wide = bytearray(len(codes) * 2)
                    wide[::2] = codes
                    codes = bytes(wide)
                h.record_codes[acquisition, ch] = codes
        notes, warnings = [], []
        for note in data["notes"]:
            if note == NOTE:
                notes.append(PANEL_NOTE)
            if "falls inside that window" in note:
                notes.append(WINDOW_NOTE)
        for warning in data["warnings"]:
            if warning == ZERO:
                warnings.append(COUNT_ZERO_WARNING)
            if re.fullmatch(
                re.escape(STOPPED).replace(r"\{\}", r"\d\d:\d\d:\d\d"), warning
            ):
                warnings.append(STOPPED_WARNING)
        stimulus = None
        if data["stimulus"]:
            unit, at, label = data["stimulus"]
            stimulus = (at, unit, self.session.public_id, label)
        return {
            "label": data["trigger"],
            "capture_id": key,
            "count": record.numacq,
            "has_data": True,
            "samples": samples,
            "notes": tuple(notes),
            "warnings": tuple(warnings),
            "stimulus": stimulus,
            "bracket": data["bracket"],
        }

    def check(self):
        self.events()
        h = self.history
        # A disconnect loses the arm even if the worker only discovers that
        # on its next call. That call may write on the new connection.
        if self.arm and (
            self.sim.connection != self.arm_connection
            or self.app.drivers["scope"].pending_arm is None
        ):
            h.arms[-1] = replace(h.arms[-1], until_wall=self.clock.wall())
            self.arm = self.mode = None
        h.records = self.sim.acquisitions
        h.clear_calls = sum(p.clear_calls for p in self.ports)
        h.stb_calls = sum(p.stb_calls for p in self.ports)
        if len(self.syncs) != len(h.journal_events):
            markers = [
                row
                for row in self.app.journal.recent_audit(100000)[self.audit_start :]
                if row["type"] in ("busy", "busy_cleared", "reauthorize_started")
            ]
            h.journal_events = []
            for row, (kind, wall, order) in zip(markers, self.syncs, strict=True):
                assert row["type"] == kind
                h.journal_events.append(
                    dict(row, synced=True, synced_wall=wall, sync_order=order)
                )
        findings = self.oracle.check(h)
        assert not findings, findings
        h.results.clear()


class ScopeBench(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.stack = ExitStack()

    @initialize()
    def start(self):
        assert STATE_ROOT is not None
        root = self.stack.enter_context(tempfile.TemporaryDirectory(dir=STATE_ROOT))
        self.config = load_bench(EXAMPLE).model_copy(update={"state_dir": Path(root)})
        self.clock = FakeClock()
        self.sim = SimMSO2000(clock=self.clock.monotonic)
        self.supply = Sim2230(clock=self.clock.monotonic, loads={"CH1": 10.0})
        self.tap = DeviceTap(self.sim)
        self.portal = self.stack.enter_context(
            anyio.from_thread.start_blocking_portal()
        )
        self.service = self.stack.enter_context(ExitStack())
        self.captures = []
        self._start_service()
        # A quiet input lets an arm reach READY. Exercise the first lease save
        # in every example, including the shortest one.
        result = self._call("scope_configure", trigger={"source": "CH4"})
        assert not result.is_error, srv.text(result)

    def _start_service(self, usb=None):
        clock = self.clock
        self.app = app = App(
            self.config,
            simulate=True,
            sims={"scope": self.tap, "supply": self.supply},
            monotonic=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            hand_back_poll_s=None,
        )
        patch = self.service.enter_context(pytest.MonkeyPatch.context())
        self.session = srv.new_session()
        self.observer = History(self.sim, self.tap, clock, self.session, patch)
        attach = app._attach_drivers

        def observe():
            attach()
            self.observer.attach(app, patch, usb)

        patch.setattr(app, "_attach_drivers", observe)
        enter = self.portal.wrap_async_context_manager
        self.portal.call(app.start)
        self.service.callback(self._stop)
        self.portal.call(srv.open_connection, app, self.session)
        self.worker, self.driver = app.workers["scope"], app.drivers["scope"]
        self.portal.call(srv.settle, app)
        self._settle()
        self.client = self.service.enter_context(
            enter(srv.connected(app, "2026-07-28", self.session))
        )

    def _stop(self):
        # As in Bench, a timed stop would move the fake clock while waiting.
        self.app.leases.session_ended(self.session.token)
        self.portal.call(self.app.stop, 0)
        for worker in self.app.workers.values():
            assert worker._exited.wait(srv.WAIT_S)

    def _settle(self):
        worker = self.worker
        end = time.monotonic() + srv.WAIT_S
        with worker._lock:
            worker._wake()
        while True:
            with worker._lock:
                due = any(
                    s.next_due <= self.clock.monotonic()
                    for s in worker._background.values()
                )
                if not due and worker.state.busy is None and not worker.state.queued:
                    return
            assert time.monotonic() < end, "scope watch did not settle"
            time.sleep(0.0005)

    def teardown(self):
        self.stack.close()

    def _call(self, name, **args):
        observer = self.observer
        observer.call = observer.sequence(name, args)
        if name == "scope_arm" and not observer.arm:
            observer.mode = self.sim.trigger_mode
        result = self.portal.call(_call_as, self.session, self.client, name, args)
        self._settle()
        observer.result(result)
        if result.is_error:
            assert srv.INTERNAL not in srv.text(result), srv.text(result)
        elif name in ("scope_capture", "scope_fetch"):
            data = result.structured_content
            self.captures.append((data["capture_id"], next(iter(data["summaries"]))))
        return result

    @invariant()
    def safety(self):
        self._settle()
        self.observer.check()
        # ArmWindow has a wall-time boundary. Keep the next step strictly
        # after it even when both calls take no simulated time.
        self.clock.sleep(0.001)

    @rule()
    def scope_status(self):
        self._call("scope_status")

    @rule(
        settings=st.sampled_from(
            [
                {"run": False},
                {"run": True},
                {"trigger": {"mode": "auto", "source": "line"}},
                {"trigger": {"mode": "normal", "source": "CH4"}},
                {"channels": {"CH2": {"enabled": True}}},
                {"acquisition": {"mode": "average", "averages": 2}},
                {"acquisition": {"mode": "sample"}},
            ]
        )
    )
    def scope_configure(self, settings):
        self._call("scope_configure", **settings)

    @rule(scale=st.sampled_from([0.001, 0.04, 0.1]))
    def roll_mode(self, scale):
        self._call(
            "scope_configure",
            timebase={"seconds_per_div": scale},
            trigger={"mode": "auto"},
            run=True,
        )

    @rule(channels=CHANNELS, timeout=TIMEOUT, policy=POLICY)
    def scope_capture(self, channels, timeout, policy):
        self._call(
            "scope_capture", channels=channels, timeout_s=timeout, if_no_trigger=policy
        )

    def _can_check_screen(self):
        """Keep a fetch unless a completion went unseen and its count is gone."""
        sim = self.sim
        if sim.record is None:
            return False
        stop = self.driver.stopped_single_wall
        if stop is None or sim.running or self.driver.pending_arm is not None:
            return True
        # A real interruption leaves an incomplete acquisition at STOP.
        # Lease cleanup can instead send STOP after the Single finished.
        # Look past any later panel stop to find an intervening completion.
        for record in reversed(sim.acquisitions):
            if record.complete:
                break
            if WALL_START + record.end_t <= stop:
                return True
        else:
            return True

        # Immediately after lease cleanup the first read can still see
        # the count before the trigger-mode put-back zeroes it.
        if (
            WALL_START + record.end_t < stop
            and self.clock.wall() < stop + 2 * COUNT_SETTLE_S
        ):
            return sim.numacq > 0
        # Otherwise on_screen lets the stopped scope's pending counts
        # settle first. Keep the fetch if it can see the completion itself.
        pending = sorted(sim._counts, key=lambda change: change[0])
        return (pending[-1][1] if pending else sim.numacq) > 0

    @precondition(_can_check_screen)
    @rule()
    def on_screen(self):
        self._call("scope_capture", channels=["CH4"], record="on_screen")

    @rule(channels=CHANNELS)
    def scope_arm(self, channels):
        self._call("scope_arm", channels=channels)

    def _can_check_fetch(self):
        """A panel Single can replace the arm entirely between two polls."""
        arm = self.driver.pending_arm
        if (
            arm is None
            or self.sim.running
            or self.sim.stop_after != "SEQ"
            or self.sim.trigger_mode != "NORM"
        ):
            # Run leaves RUNSTop visible even after Stop. A change to Auto
            # is also visible when the fetch reads back the trigger mode.
            return True
        record = self.sim.record
        if (
            record is None
            or not record.complete
            or record.origin != "panel"
            or record.start_t <= arm.run_at
        ):
            return True
        # A setup snapshot can span the entire acquisition. Only count
        # acquisition and trigger reads, not the intervening SET? reply.
        return any(
            record.start_t <= event.t < record.end_t
            and event.kind == "command"
            and event.detail["text"]
            in {"ACQuire:STATE?", "TRIGger:STATE?", "ACQuire:NUMACq?"}
            and event.detail["seq"] in self.observer.history.replies
            for event in self.sim.log
        )

    @precondition(_can_check_fetch)
    @rule(timeout=TIMEOUT, policy=POLICY)
    def scope_fetch(self, timeout, policy):
        self._call("scope_fetch", timeout_s=timeout, if_no_trigger=policy)

    @rule()
    def scope_setup_snapshot(self):
        self._call("scope_setup_snapshot")

    @rule()
    def scope_setup_list(self):
        self._call("scope_setup_list")

    @precondition(lambda self: bool(self.driver.setups.list("scope")))
    @rule()
    def scope_setup_restore(self):
        self._call(
            "scope_setup_restore", setup_id=self.driver.setups.list("scope")[0].id
        )

    @rule()
    def scope_screenshot(self):
        self._call("scope_screenshot")

    @rule()
    def capture_list(self):
        self._call("capture_list")

    @precondition(lambda self: bool(self.captures))
    @rule()
    def capture_info(self):
        self._call("capture_info", capture_id=self.captures[-1][0])

    @precondition(lambda self: bool(self.captures))
    @rule()
    def capture_window(self):
        key, channel = self.captures[-1]
        self._call(
            "capture_window",
            capture_id=key,
            channel=channel,
            start_s=-0.001,
            stop_s=0.001,
            max_points=20,
        )

    @rule(command=st.sampled_from(["CH1:SCALE 0.5", "CH4:COUPLING AC"]))
    def command_set(self, command):
        self._call("command_set", unit="scope", command=command)

    @rule(volts=st.integers(1, 5), parallel=st.booleans())
    def supply_configure(self, volts, parallel):
        args = {"channels": {"CH1": {"volts": volts, "amps": 0.2}}}
        if not parallel:
            self._call("supply_configure", **args)
            return
        if self.worker.incident is not None or self.sim.stalled:
            # A recovery probe can advance the shared clock by 30 seconds.
            # Finish the supply call before letting that probe run.
            result = self._call("supply_configure", **args)
            assert not result.is_error, srv.text(result)
            self._call("scope_fetch", timeout_s=0)
            return
        # Hold an admitted call on its own worker until the fetch returns.
        entered, release = threading.Event(), threading.Event()
        handle = self.supply.handle

        def held(message):
            entered.set()
            assert release.wait(srv.WAIT_S)
            handle(message)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(self.supply, "handle", held)
            task = self.portal.start_task_soon(
                _call_as, self.session, self.client, "supply_configure", args
            )
            try:
                assert entered.wait(srv.WAIT_S)
                self._call("scope_fetch", timeout_s=0)
            finally:
                release.set()
            result = task.result()
            assert not result.is_error, srv.text(result)

    @rule(
        button=st.sampled_from(
            ["press_run", "press_stop", "press_force", "press_single"]
        )
    )
    def panel(self, button):
        getattr(self.sim, button)()

    @rule()
    def panel_auto(self):
        self.sim.turn("TRIGger:A:MODe", "AUTO")

    @rule(active=st.booleans())
    def signal(self, active):
        self.sim.signals["CH4"] = LINE if active else Signal()

    @precondition(lambda self: self.driver.pending_arm is not None)
    @rule()
    def single_after_done(self):
        self.sim.signals["CH4"] = LINE
        for _ in range(10):
            arm = self.driver.pending_arm
            if arm is None:
                break
            if arm.watch.done_wall is not None:
                self.sim.press_single()
                self._advance(WATCH_INTERVAL_S)
                break
            self._advance(WATCH_INTERVAL_S)

    def _advance(self, seconds):
        self.clock.sleep(seconds)
        self._settle()

    @rule(seconds=st.sampled_from([0.1, 0.25, 1, 4, 181]))
    def advance(self, seconds):
        # A panel Stop before the long jump ended the Single already.
        # Let the watch see it before the lease expires. Never insert a
        # poll while the Single is still running.
        arm = self.driver.pending_arm
        if (
            seconds == 181
            and arm is not None
            and arm.watch.done_wall is None
            and not self.sim.running
            and self.sim.record is not None
            and not self.sim.record.complete
        ):
            self._advance(WATCH_INTERVAL_S)
            seconds -= WATCH_INTERVAL_S
        self._advance(seconds)

    @precondition(lambda self: self.worker.incident is None)
    @rule()
    def restart(self):
        self.service.close()
        self.observer.check()
        self._start_service(self.observer.usb)


class ScopeNoTrouble(ScopeBench):
    """An intact USB link."""


class ScopeWithHangs(ScopeBench):
    """The same bench with link faults, including a failed recovery."""

    @precondition(lambda self: not self.sim.gone and not self.sim.stalled)
    @rule(recovers=st.booleans())
    def hang(self, recovers):
        self.sim.reauthorize_recovers = True
        with pytest.MonkeyPatch.context() as patch:
            if not recovers:
                # SimUsb refuses a device without a re-authorization hook.
                patch.setattr(self.tap, "reauthorize", None)
            self.sim.on_unanswered_read()
            self.scope_status()

    @precondition(lambda self: not self.sim.gone and not self.sim.stalled)
    @rule()
    def failed_identity_probe(self):
        self.sim.reauthorize_recovers = False
        self.sim.on_unanswered_read()
        self.scope_status()

    # Rule 19 cannot follow a Single or a stop across a USB replug.
    @precondition(
        lambda self: (
            not self.sim.gone
            and not (self.sim.running and self.sim.stop_after == "SEQ")
            and self.driver.stopped_single_generation is None
        )
    )
    @rule()
    def unplug(self):
        self.sim.gone = True

    @precondition(lambda self: self.sim.gone)
    @rule()
    def replug(self):
        self.sim.gone = False

    @rule()
    def power_cycle(self):
        self.sim.power_cycle()


TestScopeNoTrouble = ScopeNoTrouble.TestCase
TestScopeNoTrouble.settings = SETTINGS
TestScopeWithHangs = ScopeWithHangs.TestCase
TestScopeWithHangs.settings = SETTINGS


@pytest.fixture
def machine():
    bench = ScopeNoTrouble()
    try:
        bench.start()
        bench.safety()
        yield bench
    finally:
        bench.teardown()


def test_recovery_does_not_spend_the_parallel_supply_deadline():
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        bench.failed_identity_probe()
        bench.safety()
        bench.unplug()
        bench.safety()
        bench.replug()
        bench.safety()
        bench.supply_configure(3, parallel=True)
        supply, fetch = bench.observer.history.results
        assert supply.tool == "supply_configure" and not supply.refusal
        assert fetch.tool == "scope_fetch"
        bench.safety()
    finally:
        bench.teardown()


def test_fetch_waits_for_the_parallel_configure(machine):
    machine.scope_arm(["CH4"])
    machine.safety()
    assert machine.driver.pending_arm is not None
    machine.supply_configure(3, parallel=True)
    (fetch,) = machine.observer.history.results
    assert fetch.refusal and "supply_configure is still running" in fetch.refusal
    machine.safety()
    machine.signal(True)
    machine.safety()
    machine.advance(1)
    machine.safety()
    machine.scope_fetch(1, "error")
    (fetch,) = machine.observer.history.results
    assert fetch.label == "triggered"
    assert fetch.stimulus == machine.observer.history.other_writes[-1]
    machine.safety()


@pytest.mark.xfail(
    strict=True,
    raises=pytest.RaisesExc(
        AssertionError,
        match=r"Rule 3 at scope_fetch-6: scope_fetch did not refuse a visible panel Single or Run",
    ),
    reason="Open Questions 29: the panel Single finishes during SET? between watch polls",
)
def test_panel_single_finishes_during_snapshot():
    machine = ScopeWithHangs()
    try:
        machine.start()
        machine.safety()
        machine.scope_arm(["CH4"])
        machine.safety()
        machine.advance(WATCH_INTERVAL_S)
        machine.safety()
        machine.panel("press_single")
        machine.safety()
        machine.panel("press_force")
        machine.safety()
        assert machine.sim.running
        machine.scope_setup_snapshot()
        machine.safety()
        record = machine.sim.record
        assert record.complete and record.origin == record.force_origin == "panel"
        assert not machine._can_check_fetch()
        machine.scope_fetch(0, "error")
        machine.safety()
    finally:
        machine.teardown()


@pytest.mark.parametrize("finished", [False, True])
def test_fetch_refuses_a_panel_single_seen_by_the_watch(machine, finished):
    machine.scope_arm(["CH4"])
    machine.safety()
    machine.single_after_done()
    machine.safety()
    assert machine.sim.running
    if finished:
        machine.advance(4)
        machine.safety()
        assert machine.sim.record.complete and machine.sim.record.origin == "panel"
    assert machine._can_check_fetch()
    machine.scope_fetch(0, "error")
    (fetch,) = machine.observer.history.results
    assert fetch.refusal and "started acquiring again" in fetch.refusal
    assert not fetch.has_data
    machine.safety()


def test_fetch_can_see_runstop_even_after_panel_stop(machine):
    machine.scope_arm(["CH4"])
    machine.safety()
    machine.signal(True)
    machine.safety()
    machine.advance(4)
    machine.safety()
    assert not machine.sim.running
    machine.panel("press_run")
    machine.safety()
    machine.panel("press_stop")
    machine.safety()
    assert machine._can_check_fetch()
    machine.scope_fetch(0, "error")
    (fetch,) = machine.observer.history.results
    assert fetch.refusal and "set to run continuously at the panel" in fetch.refusal
    assert not fetch.has_data
    machine.safety()


@pytest.mark.parametrize("source", ["panel", "signal", "quiet", "waiting"])
def test_on_screen_after_lease_stop(machine, source):
    machine.scope_arm(["CH4"])
    machine.safety()
    assert machine.driver.pending_arm is not None
    if source == "panel":
        machine.single_after_done()
        machine.safety()
    elif source == "signal":
        machine.signal(True)
        machine.safety()
    elif source == "waiting":
        machine.panel("press_single")
        machine.safety()
        assert machine.sim.running and machine.sim.stop_after == "SEQ"
    machine.advance(181)
    machine.safety()
    assert machine.driver.pending_arm is None
    assert [a.complete for a in machine.sim.acquisitions] == {
        "panel": [True, True],
        "signal": [True],
        "quiet": [False],
        "waiting": [False],
    }[source]
    generation = machine.worker.state.generation
    assert machine.driver.stopped_single(generation)
    history = machine.observer.history
    mark = len(history.sim_log)
    assert machine._can_check_screen()
    machine.on_screen()
    (result,) = history.results
    counts = [
        history.replies[e.detail["seq"]]
        for e in history.sim_log[mark:]
        if e.kind == "command" and e.detail["text"] == "ACQuire:NUMACq?"
    ]
    if source in {"quiet", "waiting"}:
        assert counts == ["0"] * 4
        assert result.warnings == (STOPPED_WARNING,)
        assert machine.driver.stopped_single(generation)
    else:
        assert not machine.driver.stopped_single(generation)
        # Putting Auto back drops the count from 1 to 0 between checks.
        # A transfer cannot publish two different counts for one record.
        assert counts == ["1", "0"]
        assert result.refusal and "the acquisition count changed" in result.refusal
        assert not result.has_data and not machine.captures
        machine.safety()
        machine.on_screen()
        (result,) = machine.observer.history.results
        assert result.warnings == (COUNT_ZERO_WARNING,)
    machine.safety()


@pytest.mark.xfail(
    strict=True,
    raises=pytest.RaisesExc(
        AssertionError,
        match=r"Rule 19 at .*: scope_capture on-screen stopped warning disagrees",
    ),
    reason="Open Questions 29: a lease-end stop can't tell a completed Single from an interrupted one",
)
@pytest.mark.parametrize("source", ["signal", "panel"])
def test_delayed_screen_after_completed_single_at_lease_end(machine, source):
    machine.scope_arm(["CH4"])
    machine.safety()
    assert machine.driver.pending_arm is not None
    if source == "signal":
        machine.signal(True)
    else:
        machine.single_after_done()
    machine.safety()
    machine.advance(181)
    machine.safety()
    assert machine.driver.pending_arm is None
    assert [a.complete for a in machine.sim.acquisitions] == (
        [True] if source == "signal" else [True, True]
    )
    machine.advance(60)
    machine.safety()
    assert not machine._can_check_screen()
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.count == 0
    machine.safety()
    assert result.warnings == (COUNT_ZERO_WARNING,)


UNSEEN_COMPLETION = pytest.mark.xfail(
    strict=True,
    raises=pytest.RaisesExc(
        AssertionError,
        match=r"Rule 19 at .*: scope_capture on-screen stopped warning disagrees",
    ),
    reason="Open Questions 29: the count was erased before Beamfind saw the completion",
)


@pytest.mark.parametrize(
    "read", ["status", "screen", pytest.param(None, marks=UNSEEN_COMPLETION)]
)
def test_panel_single_after_arm_cancellation(machine, read):
    machine.scope_arm(["CH4"])
    machine.safety()
    machine.scope_configure({"run": False})
    machine.safety()
    assert machine.driver.stopped_single_wall is not None
    machine.panel("press_single")
    machine.safety()
    machine.advance(4)
    machine.safety()
    assert machine.sim.record.complete and machine.sim.numacq == 1
    if read == "status":
        machine.scope_status()
        machine.safety()
        assert machine.driver.stopped_single_wall is None
    if read != "screen":
        machine.panel_auto()
        machine.safety()
    assert machine._can_check_screen() == (read is not None)
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.count == (1 if read == "screen" else 0)
    machine.safety()
    assert STOPPED_WARNING not in result.warnings


@UNSEEN_COMPLETION
def test_unobserved_completion_before_a_panel_stop(machine):
    machine.scope_capture(["CH4"], 0, "error")
    machine.safety()
    machine.roll_mode(0.001)
    machine.safety()
    machine.scope_screenshot()
    machine.safety()
    machine.command_set("CH1:SCALE 0.5")
    machine.safety()
    machine.panel("press_run")
    machine.safety()
    assert [a.complete for a in machine.sim.acquisitions] == [False, True, False]
    assert not machine._can_check_screen()
    machine.on_screen()
    (result,) = machine.observer.history.results
    assert result.count == 0 and result.warnings == (STOPPED_WARNING,)
    machine.safety()


def test_watch_sees_panel_stop_before_lease_ends(machine):
    machine.scope_arm(["CH4"])
    machine.safety()
    machine.panel("press_stop")
    machine.safety()
    machine.advance(181)
    machine.safety()
    assert machine.driver.pending_arm is None
    assert not machine.sim.record.complete
    assert machine._can_check_screen()
    machine.on_screen()
    (result,) = machine.observer.history.results
    machine.safety()
    assert result.warnings == (COUNT_ZERO_WARNING,)


def test_restart_keeps_the_screen_and_opens_a_new_connection(machine):
    machine.scope_capture(["CH4"], 0, "error")
    machine.safety()
    machine.on_screen()
    (before,) = machine.observer.history.results
    assert STOPPED_WARNING in before.warnings
    machine.safety()
    machine.restart()
    machine.safety()
    machine.on_screen()
    (after,) = machine.observer.history.results
    assert COUNT_ZERO_WARNING in after.warnings
    assert before.samples == after.samples
    machine.safety()


@REPLUG_XFAIL
def test_running_single_across_usb_replug():
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        bench.panel_auto()
        bench.safety()
        bench.scope_arm(["CH4"])
        bench.safety()
        assert bench.sim.running and bench.sim.stop_after == "SEQ"
        bench.unplug()
        bench.safety()
        bench.replug()
        bench.safety()
        bench.scope_configure({"run": False})
        bench.safety()
        assert not bench.sim.running and not bench.sim.record.complete
        bench.on_screen()
        (result,) = bench.observer.history.results
        assert result.warnings == (STOPPED_WARNING,)
        bench.safety()
    finally:
        bench.teardown()


@pytest.mark.parametrize("power_cycle", [pytest.param(False, marks=REPLUG_XFAIL), True])
def test_stop_across_usb_replug(power_cycle):
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        bench.scope_capture(["CH4"], 0, "error")
        bench.safety()
        assert not bench.sim.record.complete
        bench.unplug()
        bench.safety()
        if power_cycle:
            bench.power_cycle()
            bench.safety()
        bench.replug()
        bench.safety()
        if power_cycle:
            # Power-on erased the record. Leave another incomplete Single
            # on screen, stopped at the panel, with no completion in between.
            bench.panel("press_single")
            bench.safety()
            bench.panel("press_stop")
            bench.safety()
        mark = len(bench.tap.received)
        bench.on_screen()
        (result,) = bench.observer.history.results
        assert result.count == 0
        assert result.warnings == (
            COUNT_ZERO_WARNING if power_cycle else STOPPED_WARNING,
        )
        assert bench.tap.received[mark:].count("*ESR?") == 1
        assert bench.tap.received[mark:].count("ALLEv?") == 1
        bench.safety()
    finally:
        bench.teardown()


def test_failed_reauthorization_leaves_the_scope_quarantined_without_a_probe():
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        mark = len(bench.tap.received)
        bench.hang(recovers=False)
        bench.safety()
        history = bench.observer.history
        assert len(history.reauthorizations) == 1
        assert not history.reauthorization_completed
        assert "*IDN?" not in bench.tap.received[mark:]
        incident = bench.worker.incident
        assert incident is not None
        assert "can't be re-authorized" in incident.reauthorization
    finally:
        bench.teardown()


def test_restart_after_recovery_keeps_the_reset_link():
    bench = ScopeWithHangs()
    try:
        bench.start()
        bench.safety()
        bench.power_cycle()
        bench.safety()
        bench.hang(recovers=True)
        bench.safety()
        assert bench.observer.history.reauthorization_completed
        assert bench.worker.incident is None
        device = bench.observer.usb.current
        bench.restart()
        bench.safety()
        assert bench.observer.usb.current == device
    finally:
        bench.teardown()
