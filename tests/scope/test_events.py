"""``EventScope``, on a scope that nobody has: a simulated DS1000Z that keeps marks. The
simulator numbers its recordings, so what a result calls new is checked against the one
that the points came from."""

import dataclasses
import math
from unittest.mock import Mock

import pytest
from scope.conformance import CHECKS, run_conformance
from scope_bench import scope_bench, scope_unit

from beamfind.instruments.base import IdentitySequence, ToolError
from beamfind.instruments.rigol_ds1000z import RigolDS1000Z
from beamfind.scope.events import EventScope
from beamfind.sim._scope_records import Signal
from beamfind.sim.rigol_ds1000z import Answers, SimRigolDS1000Z

pytestmark = pytest.mark.anyio
DATA = ":WAVeform:DATA?"
NEVER = Signal("step", 2.0, 0.0, at=1e9, noise=2)
SQUARE = Signal("square", 2.0, 0.0, hz=333, noise=2)
MISSING = -128


class SimMarked(SimRigolDS1000Z):
    """A forced trigger leaves no mark."""

    clears = False  # whether a Single empties the memory, so that a part shows as one
    started = triggered = key = False
    armed_for = None
    never_armed = False

    def _start(self):
        self.started |= self._run is None
        if self.clears:
            self._memory = None
        super()._start()

    def _trigger(self, run, by):
        self.triggered |= not by.startswith("force")
        super()._trigger(run, by)

    def _press(self, key):
        self.key = True
        return super()._press(key)

    def panel_menu(self):
        self._panel_key("Help", lambda: None)

    def panel_run(self):
        """Run, while a Single waits: it never was stopped."""
        self._panel_key("Run", lambda: self._replace(sweep="NORM"))

    def program_stop(self):
        """Another program's stop."""
        with self._acting("server"):
            self._stop_key()

    def take_marks(self):
        with self._lock:
            self._advance()
            last = self._acquisitions[-1]
            armed = last.number != self.armed_for and self.clock() >= last.ready
            armed &= not self.never_armed
            if armed:
                self.armed_for = last.number
            marks = self.started, armed, self.triggered, self.key
            self.started = self.triggered = self.key = False
            return marks


class Marked(EventScope, RigolDS1000Z):
    model = "marked_scope"
    identity_sequence = IdentitySequence()
    sim = None
    ends_at = ()  # a turn-off ends the call right after a trigger's mark was read

    def read_marks(self, ctx, marks):
        read = self.sim.take_marks()
        marks.started, marks.armed, marks.triggered, marks.key = read
        if marks.triggered and self.ends_at:
            self.ends_at.pop()
            raise ToolError("a turn-off was waiting")

    def to_waveform(self, raw):
        wave = super().to_waveform(raw)
        kept = wave.provenance | {"sentinel_codes": [MISSING]}
        return dataclasses.replace(wave, provenance=kept)


def make_sim(clock, serial="1234567", **answers):
    Marked.sim = SimMarked(
        "DS1054Z",
        serial=serial,
        clock=clock,
        answers=Answers(**{"recovers_by": "reopen"} | answers),
    )
    return Marked.sim


@pytest.fixture(name="bench")
def marked_bench(tmp_path, unit_config, monkeypatch):
    return lambda: scope_bench(
        tmp_path, scope_unit(unit_config, Marked), Marked, make_sim, monkeypatch
    )


@pytest.mark.parametrize("check", list(CHECKS))
async def test_conformance(check, tmp_path):
    await run_conformance(
        Marked,
        lambda clock, serial: make_sim(clock, serial, stale_s=0.0, cut_after=math.inf),
        tmp_path=tmp_path,
        only=check,
        channel_off=lambda sim, ch: sim.panel_set(f"CHAN{ch[2:]}", on=False),
        error_read=(":SYSTem:ERRor?",),
        learn_add=lambda text, added: text + added,
    )


async def ready(call, sim, clock, signal, time_scale=1e-3):
    """The scope has run and triggered, so old marks stand."""
    await call("scope_status")  # the first result begins with the notice
    sim.panel_set(time_scale=time_scale, level=1.0)
    sim.put("CHAN1", SQUARE)
    clock.sleep(20 * time_scale + 1)
    sim.put("CHAN1", signal)


def true_of(sim, out, began):
    """The recording that a result is about. A yes has to be true."""
    record = sim.reads[-1].record
    if out["recording"] == "new":
        assert record.began >= began and record is sim.acquisitions[-1]
        assert record.filled == (0, record.settings.points)
        start = [e for e in sim.log if e.kind == "start"][-1]
        assert start.new == record.number and start.origin == "server"
        assert out["notes"][0].startswith("This is a new recording")
    else:
        assert "can't tell whether" in out["notes"][0]
    assert "Nobody has tried on a real one yet" in out["notes"][1]
    return record


def run_and_stop(sim, clock):
    sim.panel_run()
    sim.put("CHAN1", SQUARE)
    clock.sleep(1)
    sim.panel_run_stop()


# What's on the input, how long a division is, when somebody acts: so long after the Single
# went out, or as the points are asked for, or never. And what comes of it: what triggered
# a new recording, or a part of why it isn't known to be one.
@pytest.mark.parametrize(
    "signal,scale,when,act,found",
    [
        (SQUARE, 1e-3, None, None, "trigger"),
        (SQUARE, 0.5, None, None, "trigger"),
        (NEVER, 1e-3, None, None, "force command"),
        (NEVER, 1e-3, 1, lambda sim, _: sim.program_stop(), "nothing shows that a"),
        (NEVER, 1e-3, 1, lambda sim, _: sim.panel_run_stop(), "a key was pressed"),
        (NEVER, 1e-3, 1, run_and_stop, "a key was pressed"),
        (NEVER, 1e-3, 1, lambda sim, _: sim.panel_menu(), "force command"),
        (SQUARE, 1.0, 9, lambda sim, _: sim.program_stop(), "a part of its points"),
        (SQUARE, 1e-3, DATA, lambda sim, clock: (sim._panel_key("Single", sim._single),
            clock.sleep(1)), "started again"),
        (SQUARE, 0.2, 1.6, lambda sim, _: sim.panel_single(), "started again"),
        (SQUARE, 1e-3, DATA, lambda sim, _: sim.panel_menu(), "trigger"),
        (SQUARE, 1e-3, DATA, lambda sim, _: setattr(sim, "triggered", True),
            "started again"),
        (SQUARE, 1e-3, DATA, lambda sim, _: (sim.panel_single(), sim.program_stop()),
            "started again"),
        (SQUARE, 0.5, 2, lambda sim, _: sim.panel_set("CHAN1", offset=0.5),
            "CH1 offset from 0 V to 0.5 V"),
    ],
)  # fmt: skip
async def test_a_recording_is_new_only_if_the_marks_show_it(
    bench, signal, scale, when, act, found
):
    async with bench() as (call, sim, tap, _, clock):
        await ready(call, sim, clock, signal, scale)
        began, single, done = clock.now, [], []
        sim.clears = "a part" in found

        def before(message):
            if message == ":SINGle":
                single.append(clock.now)
            due = message == when or (
                single and when != DATA and clock.now > single[0] + (when or 1e9)
            )
            if due and not done:
                done.append(True)
                act(sim, clock)

        tap.before = before
        # A forced one's wait is over before the scope's late state shows that it runs.
        wait = 0.5 if found == "force command" else 2
        out = await call("scope_capture", timeout_s=wait, if_no_trigger="force")
        record = true_of(sim, out, began)
        assert len(single) == 1 and bool(done) is (act is not None)
        assert not sim.running and out["channels"]["CH1"]["points"] == 1200
        if found in ("trigger", "force command"):
            assert out["recording"] == "new" and record.by == found
            by = {"trigger": "trigger or Force key"}.get(found, "forced by Beamfind")
            assert out["trigger"] == by
        else:
            assert out["recording"] == "not known" and found in out["notes"][0]


async def test_an_arm_keeps_its_marks_to_the_end(bench, monkeypatch):
    """Also through fetches that read them and then ended early."""
    async with bench() as (call, sim, _, app, clock):
        await ready(call, sim, clock, NEVER)
        began = clock.now
        assert (await call("scope_arm"))["waiting"] is True
        assert clock.now - began < 5  # it looks, and doesn't wait for a time
        sim.panel_menu()  # a key, long before the event
        said = await call("scope_fetch", fails=True, timeout_s=1)
        assert "nothing triggered in 1 s. The scope still waits" in said and sim.running
        sim.put("CHAN1", Signal("step", 2.0, 0.0, at=clock.now + 0.5, noise=2))
        monkeypatch.setattr(Marked, "ends_at", [1])
        assert "a turn-off was waiting" in await call("scope_fetch", fails=True)
        with monkeypatch.context() as disk:
            disk.setattr(app.capture_store, "check_space", Mock(side_effect=OSError))
            assert "store failure" in await call("scope_fetch", fails=True)
        out = await call("scope_fetch")
        assert true_of(sim, out, began).by == "trigger" and out["recording"] == "new"
        assert "What caused it isn't known" in out["notes"][-1]


async def test_a_scope_that_triggers_at_once_or_runs_on_is_an_error(bench):
    async with bench() as (call, sim, tap, _, clock):
        await ready(call, sim, clock, SQUARE)
        assert "it triggered at once" in await call("scope_arm", fails=True)
        sim.put("CHAN1", NEVER)
        for sim.never_armed in (True, False):
            notes = str((await call("scope_arm"))["notes"])
            assert ("didn't show that it's ready" in notes) is sim.never_armed

        def before(message):
            if message == ":SINGle":
                done.append(True)
            elif done == [True] and sim.running and clock.now > began + 3:
                done.append(True)
                sim.panel_run()
                sim.put("CHAN1", SQUARE)

        began, done, tap.before = clock.now, [], before
        said = await call("scope_capture", fails=True, timeout_s=5)
        assert "triggered and ran on, as after Run" in said and not sim.running


async def test_what_such_a_scope_says_of_its_length_and_its_points(bench, monkeypatch):
    monkeypatch.setattr(Marked, "chooses_its_length", True)
    monkeypatch.setattr(Marked, "others_are", "These are condensed.")
    async with bench() as (call, sim, tap, _, clock):
        await ready(call, sim, clock, SQUARE)
        mark = len(tap.received)
        asked = {"timebase": {"record_length": 12_000}}
        said = await call("scope_configure", fails=True, **asked)
        assert "chooses its record length itself" in said
        assert not [m for m in tap.received[mark:] if not m.endswith("?")]
        for own in (True, False):
            monkeypatch.setattr(Marked, "own_points", lambda self, raw, own=own: own)
            notes = " ".join((await call("scope_capture"))["notes"])
            assert ("These are condensed." in notes) is not own
        whole = Marked.waveform_read
        for points, new in ((59, True), (57, False)):  # of 60, for the 12 divisions

            def few(self, *args, points=points, **width):
                raw = whole(self, *args, **width)
                kept = raw.preamble | {"XINCR": repr(12e-3 / 60)}
                return dataclasses.replace(raw, preamble=kept, codes=raw.codes[:points])

            monkeypatch.setattr(Marked, "waveform_read", few)
            out = await call("scope_capture")
            assert (out["recording"] == "new") is new
            assert new or "a part of its points is missing" in out["notes"][0]


def test_a_family_gives_the_marks_and_leaves_the_proof_alone():
    for name, value, why in (
        ("read_marks", EventScope.read_marks, "must implement read_marks"),
        ("_judge", lambda self, *_: None, "overrides _judge"),
    ):
        with pytest.raises(TypeError, match=why):
            type("Wrong", (Marked,), {name: value}).check_class()
