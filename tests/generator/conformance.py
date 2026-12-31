"""Run a generator family's contract through its tools and a real worker.

The adapter supplies the simulator, the family's transport, panel operations,
wire probes, a way to jam the link so that it can't be cleared, and a pair of
settings that exercise a documented side effect. The fixture uses the first
channel, a High Z load and an initially off output.
"""

import asyncio
import errno
import hashlib
import json
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
import tomlkit

from beamfind.bench_tools import _turn_off
from beamfind.benchfile import BenchFileChanged
from beamfind.catalog.model import load_catalog
from beamfind.command_tools import CommandArgs, _command_query, _command_set
from beamfind.config import ChannelLimit, load_bench
from beamfind.daemon import build_app
from beamfind.effects import Effect
from beamfind.generator.driver import GeneratorDriver
from beamfind.generator.levels import Levels, format_range, resolve_limits
from beamfind.generator.live import TimerBook, approval_notes
from beamfind.instruments.base import ToolError
from beamfind.journal import Journal
from beamfind.service_timer import TIMER_LABEL
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports.base import AmbiguousIO, TransportError
from beamfind.workers import (
    Authority,
    Health,
    InstrumentWorker,
    Refused,
    UnitUnavailable,
)
from tests.conftest import FakeClock, make_unit_config
from tests.scope.conformance import DeviceTap
from tests.test_benchfile import write_bench
from tests.test_server import (
    WAIT_S,
    call_as,
    connected,
    new_session,
    running,
    settle,
    text,
    wait_for,
)


@dataclass(frozen=True)
class Adapter:
    family: type[GeneratorDriver]
    make_sim: Callable
    transport: type
    lock: Callable
    turn_on: Callable
    turn_off: Callable
    is_on: Callable
    jam_link: Callable
    unjam_link: Callable
    identify: str
    output: str
    off: str
    errors: str
    amplitude: str
    unlock: str
    panel_load: float
    displayed_vpp: float
    change: dict
    frequency_after: float
    external: dict
    wiring: dict
    selection: str
    edit: Callable
    slot: str
    saved: Callable
    lock_slot: Callable
    slot_lock: str
    copy: str
    offset: str
    on: str
    trigger: str
    entry: dict = field(default_factory=dict)  # more of its bench-file entry
    # What a stop on a jammed link raises.
    stop_failure: type[Exception] = TransportError
    # Whether a link counts as clear while the output's reply makes no sense.
    clear_when_garbled: bool = True


class Rig:
    def __init__(self, adapter, tmp_path, *, limit=0.25, **options):
        self.adapter = adapter
        self.tmp_path = tmp_path
        family = adapter.family
        self.channel = family.models[0].channels[0]
        unit = make_unit_config(
            name="wave",
            driver=family.model,
            wiring=adapter.wiring,
            **adapter.entry,
            limits={
                ch: {"high": limit, "low": -limit, "load": "high_z"}
                for ch in family.models[0].channels
            },
        )
        # Another session's lease: it refuses every write but bench_safe's.
        self.held = False
        self.clock = clock = FakeClock()
        self.sim = adapter.make_sim(
            clock=clock.monotonic, serial=unit.instrument_serial, **options
        )
        self.tap = DeviceTap(self.sim)
        self.driver = family(unit, sleep=clock.sleep)
        self.catalog = load_catalog(family.catalog_path())
        self.journal = Journal(tmp_path)
        self.worker = InstrumentWorker(
            unit,
            self.driver,
            self.open_transport,
            self.catalog,
            self.journal,
            admit=self.admit,
            authorize=lambda *a, **kw: pytest.fail("unexpected approval"),
            finished=lambda *a, **kw: None,
            on_generation=lambda *a: None,
            clock=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
            kernel_log=lambda *a: [],
        )
        self.call = SimpleNamespace(
            authority=Authority("session", "test", "none"),
            app=SimpleNamespace(
                config=SimpleNamespace(units={unit.name: unit}),
                workers={unit.name: self.worker},
                drivers={unit.name: self.driver},
                catalogs={unit.name: self.catalog},
            ),
        )
        self.tools = {spec.name: spec for spec in self.driver.tool_specs(unit.name)}

    def admit(self, authority, unit, *, label):
        if self.held and authority.route != "safe":
            raise Refused(f"another session holds {unit}")

    def open_transport(self):
        return self.adapter.transport(
            lambda: SimKernelPort(
                self.tap, self.clock.monotonic, sleep=self.clock.sleep
            ),
            self.adapter.family.stb_mode,
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    @property
    def writes(self):
        # A block may contain a question mark in its sample data.
        return [m for m in self.tap.received if "?" not in m.partition(" ")[0]]

    def garble(self, *queries):
        self.tap.rewrite = lambda m: (
            (lambda _: b"unreadable\n") if m in queries else None
        )

    async def tool(self, name, **args):
        spec = self.tools[f"wave_{name}"]
        return await spec.handler(self.call, spec.input_model.model_validate(args))

    async def direct(self, command):
        fn = _command_query if "?" in command else _command_set
        return await fn(self.call, CommandArgs(instrument="wave", command=command))

    async def bench_safe(self):
        authority = Authority("other", "another session", "safe")
        return await _turn_off(self.call.app, "wave", authority)

    def sent(self, mark):
        """What went to the device since ``mark``, but the worker's error reads."""
        return [m for m in self.tap.received[mark:] if m != self.adapter.errors]

    def fixed(self):
        return list(self.driver.fixed_outputs().values())

    def lose_next(self, query):
        """The next ``query`` gets no reply: the device never sees it."""
        lost = []

        def drop(message):
            if message == query and not lost:
                lost.append(message)
                return True
            return False

        self.tap.drop = drop

    async def run(self, fn):
        return await self.worker.submit(
            fn, label="test", authority=self.call.authority, writes=True, deadline_s=30
        )


@asynccontextmanager
async def generator_rig(adapter, tmp_path, **options):
    rig = Rig(adapter, tmp_path, **options)
    rig.worker.start()
    try:
        yield rig
    finally:
        await rig.worker.stop(drain_s=5)
        await asyncio.to_thread(rig.worker._thread.join, 5)
        assert not rig.worker._thread.is_alive()


async def connect_identifies_before_any_write(r):
    await r.tool("configure", frequency=1000)
    assert r.tap.received[0] == r.adapter.identify
    assert r.writes
    assert r.worker.state.identity.row in r.driver.models


async def a_model_or_serial_mismatch_writes_nothing(r):
    r.adapter.lock(r.sim)

    def mismatch(message):
        # The worker's identity check, not the transport's resync probes.
        if message == r.adapter.identify and r.worker.state.connected:
            return lambda data: data.replace(b"1234567", b"mismatch")

    r.tap.rewrite = mismatch
    with pytest.raises(ToolError, match="serial"):
        await r.tool("configure", frequency=1000)
    # The transport's own resync may use the identity query too.
    assert set(r.tap.received) == {r.adapter.identify}
    assert r.worker.state.identity is None


async def a_panel_lock_found_on_is_released_and_reported(r):
    r.adapter.lock(r.sim)
    status = await r.tool("status")
    assert r.writes == [r.adapter.unlock]
    assert r.tap.received.index(r.adapter.identify) < r.tap.received.index(
        r.adapter.unlock
    )
    assert status.panel_locked is False
    assert any("released" in n for n in status.notices + status.notes)


async def status_reports_unknown_for_what_it_could_not_read(r):
    await r.tool("status")
    r.garble(r.adapter.output, r.adapter.amplitude)
    current = (await r.tool("status")).channels[r.channel]
    assert current.output == "unknown" and current.output_reason
    assert current.settings["amplitude"] is None
    assert current.peaks is None and current.peaks_reason
    assert not r.worker.state.off_verified
    r.garble(r.adapter.amplitude)
    with pytest.raises(ToolError, match="peaks"):
        await r.tool("configure", frequency=1234)
    assert not r.writes

    # Losing a reading does not establish that the setting changed.
    r.tap.rewrite = None
    await r.tool("configure")
    r.tap.after = lambda message: (
        r.garble(r.adapter.amplitude) if "?" not in message else None
    )
    result = await r.tool("configure", frequency=1234)
    assert result.after.peaks is None
    assert "amplitude" not in result.side_effects + result.unexpected


async def status_peaks_follow_the_declared_load_not_the_panel_setting(r):
    status = await r.tool("status")
    ch = status.channels[r.channel]
    assert ch.output == "off"
    assert ch.settings["load"] == r.adapter.panel_load
    assert ch.settings["amplitude"] == r.adapter.displayed_vpp
    peak = (
        r.adapter.displayed_vpp
        * (1 + status.row.source_ohms / r.adapter.panel_load)
        / 2
    )
    assert (ch.nominal_peaks.low, ch.nominal_peaks.high) == pytest.approx((-peak, peak))
    assert ch.peaks.low <= -peak and ch.peaks.high >= peak
    assert ch.limits == f"{r.channel} −0.25 V to +0.25 V at High Z"
    assert "not managed by Beamfind" in ch.instrument_limits["notice"]
    assert not r.writes


async def configure_while_off_reads_back_and_reports_side_effects(r):
    # A dropped display change must be caught before the first signal write.
    r.tap.drop = lambda m: "?" not in m
    with pytest.raises(ToolError, match="did not read back"):
        await r.tool("configure", **r.adapter.change)
    assert len(r.writes) == 1
    r.tap.drop = None
    result = await r.tool("configure", **r.adapter.change)
    assert result.before.settings["load"] == r.adapter.panel_load
    assert result.after.settings["load"] == "high_z"
    assert result.after.settings["unit"] == "Vpp"
    assert result.after.settings["frequency"] == r.adapter.frequency_after
    assert result.after.settings["shape"] == r.adapter.change["shape"]
    assert "frequency" in result.side_effects
    assert any("wave_output_on" in n for n in result.notes)
    assert '"side_effects"' in result.summary()
    assert result.after.limits in result.summary()
    assert result.after == (await r.tool("status")).channels[r.channel]


async def configure_stops_after_an_ignored_signal_setting(r):
    await r.tool("configure")
    before = len(r.writes)
    r.tap.drop = lambda m: "?" not in m
    with pytest.raises(ToolError, match="shape.*did not read back"):
        await r.tool("configure", **r.adapter.change, amplitude=4)
    assert len(r.writes) == before + 1


async def configure_refuses_an_external_input(r):
    with pytest.raises(ToolError, match="external"):
        await r.tool("configure", frequency=1000, **r.adapter.external)
    assert not r.writes


async def a_write_to_an_on_or_unknown_channel_is_refused_naming_the_way(r):
    r.adapter.turn_on(r.sim)
    with pytest.raises(ToolError, match="wave_set_live"):
        await r.tool("configure", frequency=1000)
    r.garble(r.adapter.output)
    with pytest.raises(ToolError, match="wave_status"):
        await r.tool("configure", frequency=1000)
    assert not r.writes
    restored = await r.tool("configure")
    assert restored.after.output == "unknown"
    assert restored.after.settings["load"] == "high_z"
    assert restored.after.settings["frequency"] == restored.before.settings["frequency"]


async def arb_load_uploads_to_edit_memory(r):
    assert not r.tools["wave_arb_load"].marked
    points = [1, 10, 59, 255, 256]
    await r.tool("configure", shape="edit")
    loaded = await r.tool("arb_load", points=points)
    assert loaded.points == len(points)
    assert list(r.adapter.edit(r.sim)) == points
    assert not r.journal.operations()
    # An unrelated live waveform can keep playing.
    await r.tool("configure", shape="sine")
    r.adapter.turn_on(r.sim)
    await r.tool("arb_load", points=points[::-1])
    assert list(r.adapter.edit(r.sim)) == points[::-1]
    ch = (await r.tool("status")).channels[r.channel]
    assert ch.output == "on" and ch.settings["shape"] == "sine"


async def arb_load_is_refused_while_edit_memory_may_play_on_an_on_or_unknown_channel(r):
    await r.tool("configure", shape="edit")
    r.adapter.turn_on(r.sim)
    before = r.writes
    for output in ("on", "unknown"):
        for unreadable in (False, True):
            queries = [r.adapter.output] if output == "unknown" else []
            if unreadable:
                queries.append(r.adapter.selection)
            r.garble(*queries)
            with pytest.raises(ToolError, match=f"{r.channel}.*{output}.*edit"):
                await r.tool("arb_load", points=[1, 2])
            assert r.writes == before


async def arb_save_commits_before_copy_and_is_refused_while_its_slot_may_play(r):
    spec = r.tools["wave_arb_save"]
    assert spec.effect is Effect.DESTRUCTIVE and spec.marked and not spec.armable
    slot = r.adapter.slot
    points = [2, 4, 8]
    await r.tool("arb_load", points=points)
    before = r.writes
    r.call.authority = Authority("session", "test", "prompt")
    with pytest.raises(ToolError, match="slot"):
        await r.tool("arb_save")
    with pytest.raises(ToolError, match="slot"):
        await r.tool("arb_save", slot="edit")
    for query, reason in ((r.adapter.slot_lock, "lock"), (r.adapter.selection, "play")):
        r.garble(query)
        with pytest.raises(ToolError, match=reason):
            await r.tool("arb_save", slot=slot)
    r.tap.rewrite = None
    r.adapter.lock_slot(r.sim, True)
    with pytest.raises(ToolError, match="locked"):
        await r.tool("arb_save", slot=slot)
    r.adapter.lock_slot(r.sim, False)
    assert r.writes == before and not r.journal.operations()

    approvals = []
    at_copy = []

    def approve(authority, unit, generation, effect, values, *, timer_s):
        assert authority.route == "prompt" and effect is Effect.DESTRUCTIVE
        assert not values and timer_s is None
        approvals.append(len(r.tap.received))

    def observe(message):
        if message == r.adapter.copy:
            at_copy.append(r.journal.incomplete())

    r.worker._authorize = approve
    r.tap.before = observe
    start = len(r.tap.received)
    result = await r.tool("arb_save", slot=slot)
    checks = r.tap.received[start : approvals[0]]
    assert r.adapter.slot_lock in checks and r.adapter.selection in checks
    [[intent]] = at_copy
    assert intent["route"] == "prompt" and intent["tool"] == "wave_arb_save"
    assert intent["op_id"] == result.op_id and result.slot == slot
    assert intent["effect"] == "DESTRUCTIVE" and intent["detail"]["slot"] == slot
    assert r.writes[len(before) :] == [r.adapter.copy]
    [copy] = [
        row
        for row in r.journal.recent_audit(100)
        if row.get("command") == r.adapter.copy
    ]
    assert copy["op_id"] == result.op_id
    assert list(r.adapter.saved(r.sim)) == points
    [operation] = r.journal.operations()
    assert operation["status"] == "done"

    # The selection can change between calls, even with the output off.
    r.call.authority = Authority("session", "test", "none")
    await r.tool("configure", shape=slot)
    r.call.authority = Authority("session", "test", "prompt")
    before = r.writes
    for live in (False, True):
        if live:
            r.adapter.turn_on(r.sim)
        with pytest.raises(ToolError, match=f"{r.channel}.*play.*{slot}"):
            await r.tool("arb_save", slot=slot)
        assert r.writes == before
        assert r.journal.operations() == [operation]


async def output_off_sends_off_then_verifies(r):
    r.adapter.turn_on(r.sim)
    await r.tool("status")
    mark = len(r.tap.received)
    report = await r.tool("output_off", channels=[r.channel, "CH9"])
    assert r.sent(mark) == [r.adapter.off, r.adapter.output]
    assert not r.adapter.is_on(r.sim)
    assert report.outputs == {r.channel: "off"}
    assert r.worker.state.snapshot["channels"][r.channel]["live"] == "off"
    assert report.cannot_switch == r.fixed()
    # The name the model lacks is explained once the others have stopped.
    assert "CH9" in report.notes[-1] and "nothing to turn off" in report.notes[-1]

    # Names are matched without regard to case, and none means all.
    for channels in ([r.channel.lower()], None, []):
        r.adapter.turn_on(r.sim)
        report = await r.tool("output_off", channels=channels)
        assert report.outputs == {r.channel: "off"} and not r.adapter.is_on(r.sim)

    # With no channel the model has, nothing is sent and bench_safe is named.
    r.adapter.turn_on(r.sim)
    mark = len(r.tap.received)
    with pytest.raises(ToolError, match="CH9") as refused:
        await r.tool("output_off", channels=["CH9"])
    assert "bench_safe" in refused.value.__notes__[-1]
    assert r.sent(mark) == [] and r.adapter.is_on(r.sim)


async def the_timer_turn_off_gives_the_channels_reading(r):
    r.adapter.turn_on(r.sim)
    reading = await r.run(
        lambda ctx: r.driver.turn_off_channel(ctx, r.channel, emergency=False)
    )
    assert reading == "off" and not r.adapter.is_on(r.sim)


async def off_is_only_a_read_of_off(r):
    r.adapter.turn_on(r.sim)
    r.garble(r.adapter.output)
    report = await r.tool("output_off")
    assert r.adapter.off in r.tap.received and not r.adapter.is_on(r.sim)
    assert report.outputs == {r.channel: "unknown"}
    assert "unknown" in report.details[r.channel]
    assert any("bench_safe" in note for note in report.notes)
    assert r.worker.state.snapshot["channels"][r.channel]["live"] == "unknown"
    assert not r.worker.state.off_verified

    r.tap.rewrite = None
    assert (await r.tool("status")).channels[r.channel].output == "off"
    assert r.worker.state.snapshot["channels"][r.channel]["live"] == "off"

    # A new connection forgets the old reading. Still off at the device,
    # the channel is unknown until it is read off on this connection.
    r.sim.power_cycle()
    r.clock.sleep(30)
    r.garble(r.adapter.output)
    status = await r.tool("status")
    assert status.channels[r.channel].output == "unknown"
    assert r.worker.state.generation == 2
    assert r.worker.state.snapshot["channels"][r.channel]["live"] == "unknown"
    assert not r.adapter.is_on(r.sim)


async def every_stop_goes_past_leases_and_quarantine_and_lists_fixed_outputs(r):
    async def own_stop():
        return await r.tool("output_off")

    async def off(stop):
        report = await stop()
        assert report.outputs == {r.channel: "off"}, report
        assert not r.adapter.is_on(r.sim)
        assert report.cannot_switch == r.fixed()
        assert r.worker.state.health is Health.OK

    for stop in (own_stop, r.bench_safe):
        r.held = False
        r.adapter.turn_on(r.sim)
        await r.tool("status")
        r.held = True
        await off(stop)

        # A lost reply on a link that can't be cleared quarantines the unit.
        r.adapter.turn_on(r.sim)
        r.adapter.jam_link(r)
        r.lose_next(r.adapter.output)
        with pytest.raises(AmbiguousIO):
            await r.tool("status")
        assert r.worker.state.health is Health.QUARANTINED
        r.adapter.unjam_link(r)
        r.tap.drop = None
        await off(stop)

    # A drain keeps neither out.
    r.worker.drain()
    for stop in (own_stop, r.bench_safe):
        r.adapter.turn_on(r.sim)
        await off(stop)


async def a_turn_off_after_a_lost_reply_clears_the_link_first(r):
    async def own_stop():
        return await r.tool("output_off")

    await r.tool("status")
    # The stop's own verifying read is lost: it escalates once, and its
    # emergency route clears the link and identifies before sending again.
    for stop in (r.bench_safe, own_stop):
        r.adapter.turn_on(r.sim)
        r.lose_next(r.adapter.output)
        mark = len(r.tap.received)
        report = await stop()
        sent = r.sent(mark)
        assert sent[:2] == [r.adapter.off, r.adapter.output]
        again = sent.index(r.adapter.off, 1)
        between = sent[2:again]
        assert len(between) >= 2 and set(between) == {r.adapter.identify}
        assert sent[again:] == [r.adapter.off, r.adapter.output]
        assert report.outputs == {r.channel: "off"}
        assert any("escalated" in note for note in report.notes)
        assert r.worker.state.health is Health.OK
    assert not (await r.tool("status")).errors


async def a_link_that_cannot_be_cleared_leaves_the_output_unknown_with_the_panel_way(
    r,
):
    stop = r.driver.panel_stop()
    r.adapter.turn_on(r.sim)
    await r.tool("status")

    # bench_safe sends OFF, but its read is lost and the link stays jammed:
    # however the device stands now, nothing read it off.
    r.adapter.jam_link(r)
    r.lose_next(r.adapter.output)
    report = await r.bench_safe()
    assert r.tap.received.count(r.adapter.off) == 1
    assert report.outputs == {r.channel: "unknown"}
    assert report.cannot_switch == r.fixed()
    # The panel way survives the compact summary, which leaves errors out.
    assert any(stop in note for note in report.notes)
    [notice] = [n for n in r.worker.state.notices if stop in n]
    assert "sent no" not in notice  # its OFF went out, unverified
    assert r.worker.state.health is Health.QUARANTINED

    # Turned on again at the panel, a link that can't be reopened sends nothing.
    r.tap.drop = None
    r.adapter.turn_on(r.sim)
    report = await r.bench_safe()
    assert r.tap.received.count(r.adapter.off) == 1 and r.adapter.is_on(r.sim)
    assert report.outputs == {r.channel: "unknown"}
    assert report.cannot_switch == r.fixed()
    assert any(stop in note for note in report.notes)
    with pytest.raises(r.adapter.stop_failure) as refused:
        await r.tool("output_off")
    notes = getattr(refused.value, "__notes__", [])
    assert "bench_safe" in str(refused.value) + "".join(notes)
    # The notice stands, but this caller may not have seen it.
    assert stop in str(refused.value) + "".join(notes)

    # Once the link counts as clear, the notice goes, even with the output unread.
    r.adapter.unjam_link(r)
    r.garble(r.adapter.output)
    report = await r.bench_safe()
    assert report.outputs == {r.channel: "unknown"}
    stands = any(stop in notice for notice in r.worker.state.notices)
    assert stands is not r.adapter.clear_when_garbled
    # Then bench_safe reads it off.
    r.tap.rewrite = None
    report = await r.bench_safe()
    assert report.outputs == {r.channel: "off"} and not r.adapter.is_on(r.sim)
    assert not any(stop in notice for notice in r.worker.state.notices)
    assert r.worker.state.health is Health.OK


async def busy_reasons_name_on_and_unknown_outputs(r):
    state = r.worker.state
    [reason] = [x for x in r.driver.busy_reasons(state) if r.channel in x]
    assert "unknown" in reason and "wave_status" in reason
    await r.tool("status")
    assert r.driver.busy_reasons(state) == []
    r.adapter.turn_on(r.sim)
    assert r.driver.busy_reasons(state) == []  # cached: nothing read it on yet
    await r.tool("status")
    [reason] = r.driver.busy_reasons(state)
    assert r.channel in reason and " on" in reason
    assert "wave_status" in reason and "wave_output_off" in reason
    r.garble(r.adapter.output)
    await r.tool("status")
    [reason] = r.driver.busy_reasons(state)
    assert "unknown" in reason and "wave_status" in reason


async def outputs_not_off_reads_afresh(r):
    await r.tool("status")
    r.adapter.turn_on(r.sim)
    mark = len(r.tap.received)
    [line] = await r.run(r.driver.outputs_not_off)
    assert r.sent(mark) == [r.adapter.output]
    assert r.channel in line and "on" in line
    assert r.worker.state.snapshot["channels"][r.channel]["live"] == "on"
    r.garble(r.adapter.output)
    [line] = await r.run(r.driver.outputs_not_off)
    assert "unknown" in line
    r.tap.rewrite = None
    r.adapter.turn_on(r.sim)  # the panel turns it off again
    assert await r.run(r.driver.outputs_not_off) == []
    assert r.worker.state.snapshot["channels"][r.channel]["live"] == "off"


def _live(r):
    return r.worker.state.snapshot["channels"][r.channel]["live"]


async def a_bare_channel_name_still_turns_off(r):
    r.adapter.turn_on(r.sim)
    report = await r.tool("output_off", channels=r.channel)
    assert report.outputs == {r.channel: "off"} and not r.adapter.is_on(r.sim)


async def a_stop_on_first_contact_with_a_jammed_link_names_the_panel_way(r):
    r.adapter.turn_on(r.sim)
    r.adapter.jam_link(r)
    with pytest.raises(r.adapter.stop_failure) as failure:
        await r.tool("output_off")
    shown = str(failure.value) + "".join(getattr(failure.value, "__notes__", ()))
    assert r.driver.panel_stop() in shown and "bench_safe" in shown
    assert r.adapter.off not in r.tap.received


async def a_direct_reading_of_on_is_the_latest_reading(r):
    await r.tool("status")
    assert _live(r) == "off"
    r.adapter.turn_on(r.sim)
    await r.direct(r.adapter.output)
    assert _live(r) == "on" and r.driver.busy_reasons(r.worker.state)


async def a_failed_output_read_leaves_it_unknown(r):
    await r.tool("status")
    r.tap.rewrite = lambda m: (
        (lambda _: b"x" * 256 + b"\n") if m == r.adapter.output else None
    )
    with pytest.raises(TransportError):
        await r.tool("status")
    assert _live(r) == "unknown"
    r.tap.rewrite = None
    await r.tool("status")
    assert _live(r) == "off"


async def a_refused_identity_leaves_the_outputs_unknown(r):
    await r.tool("status")
    r.garble(r.adapter.identify)
    with pytest.raises(ToolError):
        await r.direct(r.adapter.identify)
    assert r.worker.state.identity is None and _live(r) == "unknown"

    def approve(authority, unit, generation, effect, values, *, timer_s):
        assert authority.route == "prompt" and effect is Effect.ENERGIZE

    r.tap.rewrite = None
    r.driver.timer = TimerBook(
        "wave",
        r.driver.unit.instrument_serial,
        [r.channel],
        r.tmp_path,
        clock=r.clock.monotonic,
        wall=r.clock.wall,
    )
    await r.tool("configure", amplitude=0.2)
    wide = {r.channel: {"high": 0.15, "low": -0.15}}
    on = (await r.tool("preview_output_on", envelope=wide, timer_s=600)).arguments
    r.worker._authorize = approve
    r.call.authority = Authority("session", "test", "prompt")
    await r.tool("output_on", **on.model_dump())
    r.call.authority = Authority("session", "test", "none")
    # An accepted identity keeps the cover. A refusal ends it even if the
    # next call identifies the generator again on this same connection.
    await r.direct(r.adapter.identify)
    await r.tool("configure", amplitude=0.22)
    generation = r.worker.state.generation
    r.garble(r.adapter.identify)
    with pytest.raises(ToolError):
        await r.direct(r.adapter.identify)
    assert r.worker.state.identity is None and _live(r) == "unknown"
    r.tap.rewrite = None
    before = r.writes
    with pytest.raises(ToolError, match="wave_set_live"):
        await r.tool("configure", amplitude=0.24)
    assert r.worker.state.identity is not None
    assert r.worker.state.generation == generation and r.writes == before


async def a_write_not_checked_after_leaves_the_output_unknown(r):
    await r.tool("status")
    r.tap.after = lambda m: r.garble(r.adapter.errors) if "?" not in m else None
    with pytest.raises(ToolError):
        await r.tool("configure", frequency=2000)
    assert _live(r) == "unknown"


def _shown(error):
    return " ".join(
        [
            str(error),
            getattr(error, "next_step", None) or "",
            *getattr(error, "__notes__", ()),
        ]
    )


async def a_mixed_list_keeps_its_unknown_names_when_the_stop_fails(r):
    await r.tool("status")
    r.adapter.jam_link(r)
    r.lose_next(r.adapter.output)
    with pytest.raises((ToolError, TransportError)) as failure:
        await r.tool("output_off", channels=[r.channel, "CH9"])
    assert "CH9" in _shown(failure.value)


async def a_reading_from_a_connection_dropped_in_recovery_isnt_kept(r):
    # The identity check's reply is lost; recovery reads the output off,
    # then the worker closes the connection, since it was never identified.
    lost = []

    def lose_identity(message):
        # The first *IDN? once open: the worker's check, not the resync's.
        if message == r.adapter.identify and r.worker.state.connected and not lost:
            lost.append(message)
            return lambda _: b""
        return None

    r.tap.rewrite = lose_identity
    with pytest.raises(TransportError):
        await r.tool("status")
    state = r.worker.state
    assert not state.connected and state.identity is None
    assert state.snapshot is None or _live(r) == "unknown"


async def a_confirmed_identity_keeps_the_output_readings(r):
    await r.tool("status")
    assert r.driver.busy_reasons(r.worker.state) == []
    await r.direct(r.adapter.identify)
    assert r.worker.state.identity is not None
    assert _live(r) == "off" and r.driver.busy_reasons(r.worker.state) == []


async def a_configure_whose_link_is_lost_at_the_end_reports_no_off(r):
    await r.tool("configure")
    r.adapter.jam_link(r)
    r.tap.after = lambda m: (
        r.lose_next(r.adapter.errors) if m == r.adapter.output else None
    )
    try:
        result = await r.tool("configure")
    except TransportError:
        result = None
    assert r.worker.state.health is Health.QUARANTINED
    assert _live(r) == "unknown"
    assert result is None or result.after.output == "unknown"


async def a_stop_that_meets_an_os_error_still_names_bench_safe(r):
    await r.tool("status")
    r.adapter.turn_on(r.sim)
    original = SimKernelPort.set_timeout
    failed = []

    def fail_once(port, ms):
        if not failed:
            failed.append(ms)
            raise OSError(errno.EIO, "SET_TIMEOUT")
        return original(port, ms)

    SimKernelPort.set_timeout = fail_once
    try:
        with pytest.raises(Exception) as failure:
            await r.tool("output_off")
    finally:
        SimKernelPort.set_timeout = original
    assert failed
    # The server shows only errors it knows; never a bare OSError.
    assert isinstance(failure.value, (ToolError, TransportError, UnitUnavailable))
    assert "bench_safe" in _shown(failure.value)


async def a_link_lost_after_the_stop_reads_off_leaves_it_unknown(r):
    r.adapter.turn_on(r.sim)
    await r.tool("status")
    # The stop reads off, then the error queue's reply is lost on a link
    # that can't be cleared: the verdict must not stay off.
    r.adapter.jam_link(r)
    r.lose_next(r.adapter.errors)
    report = await r.bench_safe()
    assert not r.adapter.is_on(r.sim)
    assert report.outputs == {r.channel: "unknown"}
    assert r.worker.state.health is Health.QUARANTINED
    assert not r.worker.state.off_verified
    assert r.worker.state.snapshot["channels"][r.channel]["live"] == "unknown"


@asynccontextmanager
async def _limits_rig(adapter, tmp_path):
    """Exercise the running service's gate, journal and file writer together."""
    row = adapter.family.models[0]
    before = {ch: {"low": -2, "high": 2, "load": "high_z"} for ch in row.channels}
    unit = make_unit_config(
        name="wave",
        driver=adapter.family.model,
        limits=before,
        wiring=adapter.wiring,
        **adapter.entry,
    )
    table = unit.model_dump(exclude={"name"}, exclude_none=True)
    path = write_bench(tmp_path, tomlkit.dumps({"units": {"wave": table}}))
    clock = FakeClock()
    sim = adapter.make_sim(clock=clock.monotonic, serial=unit.instrument_serial)
    tap = DeviceTap(sim)
    app = build_app(
        path,
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"wave": tap},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = new_session()
    async with running(app, session), connected(app, "legacy", session) as client:
        await settle(app)
        yield SimpleNamespace(
            adapter=adapter,
            row=row,
            channel=row.channels[0],
            sim=sim,
            tap=tap,
            app=app,
            path=path,
            before=before,
            session=session,
            client=client,
        )


def _track_grants(r):
    # Seed a grant directly in the store. The shared arm tool cannot yet
    # authorize a signed range. Even a grant within the new limits must end.
    worker = r.app.workers["wave"]
    store = r.app.arming
    store.grant(
        r.session.token,
        r.session.label,
        {"wave": {r.channel: ChannelLimit(volts=0.1, amps=0)}},
        5,
        {"wave": worker.state.generation},
    )
    events = []
    revoke = store.revoke_unit

    def observe(unit, *args, **kwargs):
        events.append((unit, r.app.limits_revision[unit], threading.current_thread()))
        revoke(unit, *args, **kwargs)

    store.revoke_unit = observe
    return events


async def limits_lower_tightens_publishes_and_ends_the_units_grants(r):
    original = r.path.read_bytes()
    events = _track_grants(r)
    ch = r.channel
    r.adapter.turn_on(r.sim)
    changes = {ch: {"low": -1.5, "high": 1.25}}
    result = await r.client.call_tool("wave_limits_lower", {"limits": changes})
    assert not result.is_error, text(result)
    data = result.structured_content
    expected = r.before | {ch: r.before[ch] | changes[ch]}
    assert load_bench(r.path).units["wave"].limits == expected
    assert r.app.config.units["wave"].limits == expected
    assert r.app.drivers["wave"].policy(ch) == expected[ch]
    assert (
        data["change"]
        == f"wave {ch} −2 V to +2 V at High Z → −1.5 V to +1.25 V at High Z"
    )
    assert events == [("wave", 1, r.app.workers["wave"]._thread)]
    assert r.app.arming.active(r.session.token) is None
    [op] = r.app.journal.operations()
    assert (op["effect"], op["route"], op["status"]) == ("CONFIGURE", "none", "done")
    assert op["op_id"] == data["op_id"]
    assert op["detail"]["sha256_before"] == hashlib.sha256(original).hexdigest()
    assert (
        op["detail"]["sha256_after"] == hashlib.sha256(r.path.read_bytes()).hexdigest()
    )
    assert op["outcome_detail"]["file"] == "written"


async def limits_lower_accepts_a_live_peak_at_the_displayed_limit(r):
    configured = await r.client.call_tool(
        "wave_configure", {"amplitude": 2, "offset": 0}
    )
    assert not configured.is_error, text(configured)
    r.adapter.turn_on(r.sim)
    result = await r.client.call_tool(
        "wave_limits_lower", {"limits": {r.channel: {"low": -1, "high": 1}}}
    )
    assert not result.is_error, text(result)


async def limits_lower_refuses_a_live_output_outside_the_new_limits_naming_the_way(r):
    original = r.path.read_bytes()
    events = _track_grants(r)
    # The previous status said off. A lower must read the signal again.
    await r.client.call_tool("wave_status")
    r.adapter.turn_on(r.sim)
    for garbled, fields in (
        (None, {"high": 0.25}),
        (None, {"low": -0.25}),
        (r.adapter.output, {"low": -0.25}),
        (r.adapter.amplitude, {"high": 1.5}),
    ):
        r.tap.rewrite = lambda m, query=garbled: (
            (lambda _: b"unreadable\n") if m == query else None
        )
        result = await r.client.call_tool(
            "wave_limits_lower", {"limits": {r.channel: fields}}
        )
        assert result.is_error and "wave_configure" in text(result)
        if garbled == r.adapter.amplitude:
            assert "peaks are unknown" in text(result)
            assert "wave_status" in text(result) and "empty" in text(result)
            assert "wave_output_off" not in text(result)
        else:
            assert "outside the proposed range" in text(result)
            assert "wave_output_off" in text(result)
    assert r.path.read_bytes() == original and not events
    assert r.app.arming.active(r.session.token) and not r.app.journal.operations()


async def limits_raise_needs_the_prompt_its_change_line_and_the_gate(r):
    events = _track_grants(r)
    ch = r.channel
    after = r.before | {ch: r.before[ch] | {"high": 2.0001}}
    preview = await r.client.call_tool("wave_status", {"after": after})
    assert not preview.is_error, text(preview)
    change = preview.structured_content["change"]
    assert change == f"wave {ch} −2 V to +2 V at High Z → −2 V to +2.0001 V at High Z"
    args = {"before": r.before, "after": after, "change": change}
    spec = r.app.registry.get("wave_limits_raise")
    for route in ("none", "arming"):
        call = SimpleNamespace(
            app=r.app, authority=Authority(r.session.token, r.session.label, route)
        )
        with pytest.raises((ToolError, Refused), match="prompt"):
            await spec.handler(call, spec.input_model(**args))
    for wrong, why in (
        ({"change": change + " "}, change),
        ({"change": change.replace("−", "+")}, change),
        ({"change": change.replace("+", "＋")}, "＋"),
        ({"before": after}, "in force"),
        ({"after": after | {ch: {"high": 3}}}, "required"),
        ({"after": r.before | {ch: after[ch] | {"low": -1}}}, "split"),
        (
            {"after": r.before | {ch: after[ch] | {"high": r.row.open_peak_v + 1}}},
            "rated window",
        ),
        ({"after": r.before}, "nothing to raise"),
    ):
        result = await r.client.call_tool("wave_limits_raise", args | wrong)
        assert result.is_error and why in text(result), text(result)
    assert not r.app.journal.operations() and not r.app.limits_revision["wave"]

    # A known failure after commit still needs a failed journal outcome.
    notices = [
        f"{ch} high raised by hand: 1.0 → 2.0",
        f"{ch} low raised by hand: -1.0 → -2.0",
    ]
    r.app.hand_raised["wave"] = notices.copy()
    r.app.workers["wave"]._edit_notices(lambda standing: [*standing, *notices])

    def changed(*args, **kwargs):
        raise BenchFileChanged("changed while writing")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(r.app.bench_file, "commit", changed)
        refused = await r.client.call_tool("wave_limits_raise", args)
    assert refused.is_error and "changed while writing" in text(refused)
    assert r.app.hand_raised["wave"] == notices and "cleared" not in text(refused)
    [failure] = r.app.journal.operations()
    assert (
        failure["status"] == "failed"
        and failure["outcome_detail"]["file"] == "unchanged"
    )
    assert (
        not r.app.limits_revision["wave"]
        and load_bench(r.path).units["wave"].limits == r.before
    )
    r.adapter.turn_on(r.sim)
    copied = change.replace("−", "-").replace(" ", "\u00a0")
    result = await r.client.call_tool("wave_limits_raise", args | {"change": copied})
    assert not result.is_error, text(result)
    assert result.structured_content["change"] == change
    assert "wave" not in r.app.hand_raised
    status = await r.client.call_tool("wave_status")
    for line in notices:
        assert line not in status.structured_content["notices"]
        assert any(
            "cleared" in note and line in note
            for note in result.structured_content["notes"]
        )
    [_, op] = r.app.journal.operations()
    assert (op["effect"], op["route"], op["status"]) == ("ENERGIZE", "prompt", "done")
    assert op["detail"]["change"] == change
    assert op["op_id"] == result.structured_content["op_id"]
    assert op["outcome_detail"]["file"] == "written"
    assert op["detail"]["before"] == r.before and op["detail"]["after"] == after
    assert r.app.arming.active(r.session.token) and not events
    assert load_bench(r.path).units["wave"].limits == after


async def a_load_change_needs_every_output_read_off_and_ends_the_units_grants(r):
    ch = r.channel
    unbounded = {"low": "none", "high": "none", "load": "high_z"}
    before = r.before | {ch: unbounded}
    r.adapter.turn_on(r.sim)
    status = await r.client.call_tool("wave_status", {"after": before})
    assert not status.is_error, text(status)
    assert not any("wave_output_off" in n for n in status.structured_content["notices"])
    r.adapter.turn_off(r.sim)
    first = {
        "before": r.before,
        "after": before,
        "change": status.structured_content["change"],
    }
    raised = await r.client.call_tool("wave_limits_raise", first)
    assert not raised.is_error, text(raised)
    state = r.app.workers["wave"].state
    assert state.snapshot["channels"][ch]["live"] == "off"
    assert r.app.drivers["wave"].busy_reasons(state) == []
    events = _track_grants(r)
    after = before | {ch: unbounded | {"load": r.adapter.panel_load}}
    status = await r.client.call_tool("wave_status", {"after": after})
    assert not status.is_error, text(status)
    assert not any("wave_output_off" in n for n in status.structured_content["notices"])
    change = status.structured_content["change"]
    old = status.structured_content["channels"][ch]["limits"]
    bounds = resolve_limits(r.row, after[ch])
    new = format_range(r.row, ch, bounds.limits, bounds.load, none=bounds.none)
    assert change == f"wave {old} → {new.removeprefix(ch + ' ')}"
    assert '"none"' in change and "0 A" not in change
    args = {"before": before, "after": after, "change": change}
    original = r.path.read_bytes()
    # Change the verdict only after the intent has been synced.
    intent = r.app.journal.intent
    rechecked = []

    def interrupt(*a, **kw):
        intent(*a, **kw)
        r.tap.before = rechecked.append
        r.tap.rewrite = lambda m: (
            (lambda _: b"unreadable\n") if m == r.adapter.output else None
        )

    r.app.journal.intent = interrupt
    unknown = await r.client.call_tool("wave_limits_raise", args)
    assert unknown.is_error and "unknown" in text(unknown)
    assert rechecked.index(r.adapter.identify) < rechecked.index(r.adapter.output)
    assert r.app.journal.operations()[-1]["status"] == "failed"
    r.app.journal.intent = intent
    r.tap.before = None

    # The family names its own fixed outputs as live.
    fixed = [f"{line}." for line in r.app.drivers["wave"].always_live()]

    async def check_preview(state):
        preview = await r.client.call_tool("wave_status", {"after": after})
        assert not preview.is_error, text(preview)
        data = preview.structured_content
        assert data["channels"][ch]["output"] == state and data["change"] == change
        assert any(
            "wave_limits_raise" in n
            and "every switchable output" in n
            and "wave_output_off" in n
            and all(line in n for line in fixed)
            for n in data["notices"]
        )

    await check_preview("unknown")
    r.tap.rewrite = None
    r.adapter.turn_on(r.sim)
    await check_preview("on")
    live = await r.client.call_tool("wave_limits_raise", args)
    assert live.is_error and "wave_output_off" in text(live)
    assert all(line in text(live) for line in fixed), text(live)
    assert r.path.read_bytes() == original and not events
    assert r.app.arming.active(r.session.token)
    r.adapter.turn_off(r.sim)
    result = await r.client.call_tool("wave_limits_raise", args)
    assert not result.is_error, text(result)
    assert result.structured_content["change"] == change
    assert events == [("wave", 2, r.app.workers["wave"]._thread)]
    assert r.app.arming.active(r.session.token) is None
    assert r.app.drivers["wave"].signed_limits(ch) == bounds
    assert load_bench(r.path).units["wave"].limits == after
    assert all("?" in msg for msg in r.tap.received)


async def limits_yield_to_a_waiting_turn_off_before_disk_work(r):
    original = r.path.read_bytes()
    after = r.before | {r.channel: r.before[r.channel] | {"high": 3}}
    preview = await r.client.call_tool("wave_status", {"after": after})
    raise_args = {
        "before": r.before,
        "after": after,
        "change": preview.structured_content["change"],
    }
    lower_args = {"limits": {r.channel: {"high": 1}}}
    worker = r.app.workers["wave"]
    file = r.app.bench_file
    steps = [
        (file, "unchanged"),
        (file, "prepare"),
        (r.app.journal, "intent"),
        (file, "commit"),
    ]
    calls = []

    def track(obj, name):
        fn = getattr(obj, name)

        def record(*args, **kwargs):
            calls.append((obj, name))
            return fn(*args, **kwargs)

        return record

    with pytest.MonkeyPatch.context() as patch:
        for obj, name in steps:
            patch.setattr(obj, name, track(obj, name))
        for tool, args in (
            ("wave_limits_lower", lower_args),
            ("wave_limits_raise", raise_args),
        ):
            # Simulate a stop waiting just before each successive disk operation.
            for index in range(len(steps)):
                calls.clear()
                patch.setattr(
                    worker, "_turn_off_waiting", lambda i=index: len(calls) >= i
                )
                result = await r.client.call_tool(tool, args)
                assert (
                    result.is_error
                    and "a turn-off was waiting, so the limits weren't changed"
                    in text(result)
                )
                assert calls == steps[:index]
                assert (
                    r.path.read_bytes() == original
                    and not r.app.limits_revision["wave"]
                )
    operations = r.app.journal.operations()
    assert len(operations) == 2
    assert all(op["status"] == "failed" for op in operations)


_LIMITS_CHECKS = (
    limits_yield_to_a_waiting_turn_off_before_disk_work,
    limits_lower_accepts_a_live_peak_at_the_displayed_limit,
    limits_lower_tightens_publishes_and_ends_the_units_grants,
    limits_lower_refuses_a_live_output_outside_the_new_limits_naming_the_way,
    limits_raise_needs_the_prompt_its_change_line_and_the_gate,
    a_load_change_needs_every_output_read_off_and_ends_the_units_grants,
)

# Turning on and live changes, through the running service: the prompt's route
# when a marked tool is called directly, and an arming grant's through
# bench_armed_call.

LIVE_LIMITS = {"high": 1.0, "low": -0.5, "load": "high_z"}
# Peaks of ±0.5 V at High Z, from a 1 Vpp sine at 0 V offset, give a proposed
# envelope of −0.5 V to +0.55 V: the peaks and a margin of 0.05 V, clipped to the
# limits' low.
# What most checks approve: more than the peaks, which are all that a preview proposes.
APPROVED = {"high": 0.55, "low": -0.5}
# Past the automatic lease a session's last write leaves it.
AFTER_WRITE_S = 200


@asynccontextmanager
async def _live_rig(adapter, tmp_path, *, policy=LIVE_LIMITS):
    row = adapter.family.models[0]
    limits = {ch: dict(policy) for ch in row.channels}
    unit = make_unit_config(
        name="wave",
        driver=adapter.family.model,
        limits=limits,
        wiring=adapter.wiring,
        **adapter.entry,
    )
    table = unit.model_dump(exclude={"name"}, exclude_none=True)
    path = write_bench(tmp_path, tomlkit.dumps({"units": {"wave": table}}))
    clock = FakeClock()
    sim = adapter.make_sim(clock=clock.monotonic, serial=unit.instrument_serial)
    tap = DeviceTap(sim)
    app = build_app(
        path,
        drivers_dir=tmp_path / "drivers",
        simulate=True,
        sims={"wave": tap},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session, other = new_session(), new_session("session B")
    async with (
        running(app, session, other),
        connected(app, "legacy", session) as client,
    ):
        await settle(app)
        driver = app.drivers["wave"]
        if driver.timer is None:
            # The service gives each generator its timer book; this one has none.
            driver.timer = TimerBook(
                "wave",
                unit.instrument_serial,
                row.channels,
                tmp_path,
                clock=clock.monotonic,
                wall=clock.wall,
            )
        yield SimpleNamespace(
            adapter=adapter,
            row=row,
            channel=row.channels[0],
            sim=sim,
            tap=tap,
            app=app,
            clock=clock,
            driver=driver,
            session=session,
            other=other,
            client=client,
        )


async def _call(r, name, arguments=None, *, session=None):
    if session is None:
        return await r.client.call_tool(name, arguments or {})
    results = {}
    async with connected(r.app, "legacy", session) as client:
        await call_as(session, client, name, arguments or {}, results, "result")
    return results["result"]


def _ok(result):
    assert not result.is_error, text(result)
    return result.structured_content


def _refused(result, *words):
    assert result.is_error, result.structured_content
    for word in words:
        assert word in text(result), (word, text(result))
    return text(result)


def _writes(r, mark=0):
    return [m for m in r.tap.received[mark:] if "?" not in m.partition(" ")[0]]


def _ops(r):
    return r.app.journal.operations(unit="wave")


async def _timer_turns_off(r):
    """Once a deadline has passed on the fake clock, the service timer's loop
    fires within a second of real time: wait until its OFF is read and no
    channel owes a turn-off."""
    await wait_for(
        lambda: all(r.driver.timer.view(ch) is None for ch in r.row.channels)
    )
    assert not r.adapter.is_on(r.sim)


async def _ready(r, amplitude=1, offset=0):
    """The display basis set back, and a sine whose peaks are ±amplitude/2."""
    _ok(await _call(r, "wave_configure", {"amplitude": amplitude, "offset": offset}))


async def _preview(r, **arguments):
    preview = _ok(await _call(r, "wave_preview_output_on", arguments))
    assert preview["arguments"], preview
    return preview["arguments"]


async def _with_room(r, **arguments):
    """A turn-on with a timer and, unless ``arguments`` says, a tenth of the peaks more on
    each side, at least 0.05 V, as far as the limits go."""
    arguments = {"timer_s": 600} | arguments
    if "envelope" in arguments:
        return await _preview(r, **arguments)
    wide = {}
    found = _ok(await _call(r, "wave_preview_output_on", arguments))
    for name, now in found["peaks"].items():
        limits = r.driver.signed_limits(name).limits
        room = max(0.1 * max(abs(now["low"]), abs(now["high"])), 0.05)
        wide[name] = {
            "high": min(round(now["high"] + room, 3), limits.high),
            "low": max(round(now["low"] - room, 3), limits.low),
        }
    return await _preview(r, envelope=wide, **arguments)


async def _turn_on(r, **arguments):
    """Turn the channel on through the prompt's route (``_with_room``)."""
    on = await _with_room(r, **arguments)
    return _ok(await _call(r, "wave_output_on", on)), on


async def _arm(r, grant, minutes=10):
    preview = _ok(await _call(r, "wave_preview_output_on", {"grant": grant}))
    arguments = {
        "envelope": {"wave": grant},
        "minutes": minutes,
        "label": "a sweep",
        "notes": preview["grant_notes"],
    }
    return _ok(await _call(r, "bench_arm", arguments))


async def _armed(r, tool, arguments):
    return await _call(
        r, "bench_armed_call", {"tool": f"wave_{tool}", "arguments": arguments}
    )


def _armed_ok(result):
    return _ok(result)["result"]


async def _live_preview(r, change, **arguments):
    preview = _ok(
        await _call(r, "wave_preview_set_live", {"change": change, **arguments})
    )
    assert preview["arguments"], preview
    return preview["arguments"]


def _order(r, mark, *queries):
    """The index in what was written since ``mark`` of each setting's write,
    named by the query that reads it."""
    writes = _writes(r, mark)
    found = []
    for query in queries:
        header = query.removesuffix("?") + " "
        [index] = [i for i, m in enumerate(writes) if m.startswith(header)]
        found.append(index)
    return found


async def preview_proposes_envelope_expect_and_notes(r):
    await _ready(r)
    mark = len(r.tap.received)
    preview = _ok(await _call(r, "wave_preview_output_on"))
    assert _writes(r, mark) == [] and not _ops(r)
    assert preview["blocked"] == []
    on = preview["arguments"]
    ch = r.channel
    # The peaks, and at most what the display rounds away.
    [envelope] = on["envelope"].values()
    assert on["channels"] == [ch] and envelope["low"] == -0.5
    assert 0.5 <= envelope["high"] <= 0.501
    assert on["timer_s"] == "none"
    assert on["expect"][ch].endswith(": peaks −0.5 V to +0.5 V at High Z")
    assert "1 Vpp, offset 0 V" in on["expect"][ch]
    assert on["notes"][0] == f"Beamfind won't turn {ch} off by itself."
    assert on["notes"][1] == (
        f"Within {ch} −0.5 V to +{envelope['high']:g} V at High Z, levels, frequency, shape and"
        " modulation may change without asking."
    )
    assert on["notes"][2:] == [f"{line}." for line in r.driver.always_live()]
    # A caller's own envelope and timer are proposed as given.
    own = await _preview(r, envelope={ch: {"high": 0.75, "low": -0.5}}, timer_s=600)
    assert own["envelope"] == {ch: {"high": 0.75, "low": -0.5}}
    starts = f"Beamfind starts the 600 s timer before turning {ch} on."
    assert own["notes"][0].startswith(starts)
    # One outside the limits proposes nothing, and says why.
    blocked = _ok(
        await _call(
            r,
            "wave_preview_output_on",
            {"envelope": {ch: {"high": 1.25, "low": -0.5}}},
        )
    )
    assert blocked["arguments"] is None
    assert "isn't within the limits" in blocked["blocked"][0]
    assert _writes(r, mark) == [] and not _ops(r)


async def preview_gives_the_grant_notes_bench_arm_requires(r):
    await _ready(r)
    ch = r.channel
    grant = {ch: {"high": 0.6, "low": -0.5}}
    # Without a grant in force, the one asked about clips the proposal.
    preview = _ok(await _call(r, "wave_preview_output_on", {"grant": grant}))
    own = preview["arguments"]["envelope"]
    tight, wide = ({ch: {"high": high, "low": -0.5}} for high in (0.52, 0.6))
    clipped = await _preview(r, grant=tight, envelope=wide)
    assert clipped["envelope"] == tight
    # Its notes are what bench_arm requires, word for word.
    notes = preview["grant_notes"]
    assert notes[0] == f"wave {ch} −0.5 V to +0.6 V at High Z"
    _ok(
        await _call(
            r,
            "bench_arm",
            {
                "envelope": {"wave": grant},
                "minutes": 10,
                "label": "a sweep",
                "notes": notes,
            },
        )
    )
    # A grant bench_arm would refuse is refused here, before any I/O.
    mark = len(r.tap.received)
    _refused(
        await _call(
            r, "wave_preview_output_on", {"grant": {ch: {"high": 1.5, "low": -0.5}}}
        ),
        "bench_arm",
    )
    assert r.tap.received[mark:] == []
    # Under the session's grant, the proposal is clipped to it and its timer
    # ends inside it with room to spare.
    r.clock.sleep(100)
    under = _ok(
        await _call(
            r, "wave_preview_output_on", {"envelope": {ch: {"high": 1, "low": -0.5}}}
        )
    )
    # About 500 s are left: the timer leaves 30 s of it.
    timer_s = under["arguments"]["timer_s"]
    assert 460 <= timer_s <= 470
    assert any(f"{timer_s:.0f} s" in note for note in under["notes"])
    under = await _preview(r)
    assert under["envelope"] == own and under["timer_s"] <= timer_s
    result = _armed_ok(await _armed(r, "output_on", under))
    assert result["outputs"] == {ch: "on"}
    [op] = _ops(r)
    assert (op["route"], op["status"]) == ("arming", "done")


async def an_armed_live_change_keeps_every_state_inside_the_grant_and_stops_past_its_deadline(
    r,
):
    await _ready(r)
    ch = r.channel
    await _arm(r, {ch: {"high": 0.6, "low": -0.5}})
    _ok(await _armed(r, "output_on", await _preview(r)))
    # Amplitude first would take the low peak to −0.525 V, below the grant: the
    # offset goes first, and every state stays inside.
    change = {"amplitude": 1.05, "offset": 0.025}
    live = await _live_preview(r, change)
    assert live["envelope"]["low"] == -0.5 and 0.55 <= live["envelope"]["high"] < 0.552
    mark = len(r.tap.received)
    result = _armed_ok(await _armed(r, "set_live", live))
    assert result["sent"] == ["offset", "amplitude"]
    offset, amplitude = _order(r, mark, r.adapter.offset, r.adapter.amplitude)
    assert offset < amplitude
    assert r.adapter.on not in r.tap.received[mark:]
    assert _ops(r)[-1]["route"] == "arming"

    # The change's timer stops it between writes once its deadline passes.
    live = await _live_preview(r, {"amplitude": 1, "offset": 0}, timer_s=60)
    write = r.driver.write_setting

    def slow(ctx, channel, name, value, current):
        moved = write(ctx, channel, name, value, current)
        r.clock.sleep(61)
        return moved

    # The timer's turn-off is due from then on. The worker holds it until the
    # clock has moved past the grant's end: moving the clock while it runs would
    # use up its time, and its retry never comes due on a clock that stands still.
    worker = r.app.workers["wave"]
    run_item, moved_on = worker._run_item, threading.Event()

    def hold_the_timer(item, *, queued=False):
        if item.label == TIMER_LABEL:
            assert moved_on.wait(WAIT_S)
        run_item(item, queued=queued)

    r.driver.write_setting = slow
    worker._run_item = hold_the_timer
    mark = len(r.tap.received)
    try:
        stopped = await _armed(r, "set_live", live)
        _refused(stopped, "deadline")
        assert len(_order(r, mark, r.adapter.amplitude)) == 1
        assert not any(m.startswith(r.adapter.offset[:-1]) for m in _writes(r, mark))
        assert _ops(r)[-1]["status"] == "unknown"
        assert r.adapter.is_on(r.sim)
        r.clock.sleep(600)
    finally:
        del r.driver.write_setting
        moved_on.set()

    # Past the grant's end and every deadline, the service timer turns the
    # output off: a live change never reaches an output still on, and no cover
    # is left.
    await _timer_turns_off(r)
    status = _ok(await _call(r, "wave_status"))["channels"][ch]
    assert status["output"] == "off" and status["cover"] is None
    after = _ok(await _call(r, "wave_configure", {"frequency": 2000}))["after"]
    assert after["output"] == "off"


async def preview_refuses_until_the_display_basis_is_the_bench_files_naming_configure(
    r,
):
    # The simulator starts at a 50 Ω display; the bench file declares High Z.
    mark = len(r.tap.received)
    preview = _ok(await _call(r, "wave_preview_output_on"))
    assert preview["arguments"] is None
    assert "wave_configure" in preview["blocked"][0]
    assert _writes(r, mark) == []
    _ok(await _call(r, "wave_configure"))
    preview = _ok(await _call(r, "wave_preview_output_on"))
    assert not any("display" in why for why in preview["blocked"]), preview
    await _ready(r)
    assert _ok(await _call(r, "wave_preview_output_on"))["arguments"]
    assert r.sim.panel_set_unit("VRMS")
    preview = _ok(await _call(r, "wave_preview_output_on"))
    assert preview["arguments"] is None
    assert "Vpp" in preview["blocked"][0] and "wave_configure" in preview["blocked"][0]


async def turn_on_refuses_arguments_that_differ_from_the_preview_naming_the_right_values(
    r,
):
    await _ready(r)
    ch = r.channel
    on = await _preview(r)
    right_notes = json.dumps(on["notes"], ensure_ascii=False)
    for wrong, shown in (
        ({"expect": {ch: on["expect"][ch].replace("+0.5", "+0.6")}}, on["expect"][ch]),
        ({"notes": on["notes"][:-1]}, right_notes),
        ({"notes": [on["notes"][1], on["notes"][0], *on["notes"][2:]]}, right_notes),
        ({"timer_s": 300}, f"300 s timer before turning {ch} on"),
        ({"envelope": {ch: {"high": 0.6, "low": -0.5}}}, "+0.6 V at High Z"),
    ):
        mark = len(r.tap.received)
        message = _refused(await _call(r, "wave_output_on", on | wrong), shown)
        assert "wave_preview_output_on" in message
        assert r.adapter.on not in r.tap.received[mark:]
    assert not _ops(r) and not r.adapter.is_on(r.sim)
    # A minus typed as a hyphen is the same text.
    copied = on | {"expect": {ch: on["expect"][ch].replace("−", "-")}}
    _ok(await _call(r, "wave_output_on", copied))


async def turn_on_refuses_peaks_outside_the_envelope_or_an_envelope_outside_the_limits(
    r,
):
    await _ready(r)
    ch = r.channel
    on = await _preview(r)
    for envelope, why in (
        ({"high": 0.45, "low": -0.5}, "aren't inside the envelope"),
        ({"high": 0.55, "low": -0.45}, "aren't inside the envelope"),
        ({"high": 1.05, "low": -0.5}, "isn't within the limits"),
        ({"high": 0.55, "low": -0.75}, "isn't within the limits"),
    ):
        # With the notes that belong to this envelope, only its bounds are wrong.
        levels = {ch: Levels(envelope["low"], envelope["high"])}
        notes = approval_notes(
            r.row, levels, {ch: "high_z"}, on["timer_s"], r.driver.always_live()
        )
        asked = on | {"envelope": {ch: envelope}, "notes": notes}
        mark = len(r.tap.received)
        result = await _call(r, "wave_output_on", asked)
        assert r.adapter.on not in r.tap.received[mark:]
        _refused(result, why)
        preview = _ok(
            await _call(r, "wave_preview_output_on", {"envelope": {ch: envelope}})
        )
        assert preview["arguments"] is None and why in preview["blocked"][0]
    # Peaks outside the limits: set while off, they are proposed nothing.
    await _ready(r, amplitude=1.2)
    preview = _ok(await _call(r, "wave_preview_output_on"))
    assert preview["arguments"] is None
    assert (
        "limits" in preview["blocked"][0] and "wave_configure" in preview["blocked"][0]
    )
    assert not _ops(r) and not r.adapter.is_on(r.sim)


async def turn_on_accepts_an_envelope_equal_to_the_peaks_or_the_limits(r):
    await _ready(r)
    ch = r.channel
    for envelope in ({"high": 0.5, "low": -0.5}, {"high": 1.0, "low": -0.5}):
        result, _ = await _turn_on(r, envelope={ch: envelope})
        assert result["outputs"] == {ch: "on"} and result["envelope"] == {ch: envelope}
        _ok(await _call(r, "wave_output_off"))


async def turn_on_commits_records_unknown_and_the_timer_before_on_then_verifies(r):
    await _ready(r)
    ch = r.channel
    worker = r.app.workers["wave"]
    seen = []
    send_on = r.driver.send_on

    def observed(ctx, channel):
        # Before the commit there is no operation to find.
        op = next((o for o in _ops(r) if o["op_id"] == ctx.op_id), None)
        seen.append(
            (
                op and op["status"],
                worker.state.snapshot["channels"][channel]["live"],
                [o.op_id for o in r.driver.timer.obligations(channel)],
                ctx.op_id,
            )
        )
        send_on(ctx, channel)

    r.driver.send_on = observed
    on = await _with_room(r)
    mark = len(r.tap.received)
    result = _ok(await _call(r, "wave_output_on", on))
    op_id = result["op_id"]
    assert seen == [("pending", "unknown", [op_id], op_id)]
    sent = r.tap.received[mark:]
    assert sent.index(r.adapter.on) < len(sent) - 1 - sent[::-1].index(r.adapter.output)
    [op] = _ops(r)
    assert (op["effect"], op["route"], op["status"]) == ("ENERGIZE", "prompt", "done")
    assert op["detail"]["envelope"] == {ch: APPROVED}
    assert op["detail"]["service_timer"]["timer_s"] == 600
    assert "grant_range" not in op["detail"]
    assert result["outputs"] == {ch: "on"} and result["deadline"]
    _ok(await _call(r, "wave_output_off"))

    # ON that doesn't read back on is unknown, never off.
    r.tap.rewrite = lambda m: (
        (lambda _: b"unreadable\n")
        if m == r.adapter.output and r.adapter.is_on(r.sim)
        else None
    )
    result = _ok(await _call(r, "wave_output_on", await _preview(r, timer_s=600)))
    r.tap.rewrite = None
    assert result["outputs"] == {ch: "unknown"}
    assert _ops(r)[-1]["status"] == "unknown"
    _ok(await _call(r, "wave_output_off"))

    # Nor does a reply lost after ON end its timer: the output may be on.
    r.tap.drop = lambda m: m == r.adapter.output and r.adapter.is_on(r.sim)
    lost = await _call(r, "wave_output_on", await _preview(r, timer_s=600))
    r.tap.drop = None
    assert lost.is_error and r.adapter.is_on(r.sim)
    op = _ops(r)[-1]
    assert op["status"] == "unknown"
    assert [o.op_id for o in r.driver.timer.obligations(ch)] == [op["op_id"]]
    _ok(await _call(r, "wave_output_off"))

    # A deadline passed before ON sends nothing, and the commit failed.
    begin = r.driver.timer.begin

    def late(op_id, plan):
        begin(op_id, plan)
        r.clock.sleep(601)

    r.driver.timer.begin = late
    mark = len(r.tap.received)
    try:
        late_result = await _call(r, "wave_output_on", await _preview(r, timer_s=600))
    finally:
        del r.driver.timer.begin
    _refused(late_result, "deadline")
    assert r.adapter.on not in r.tap.received[mark:]
    assert _ops(r)[-1]["status"] == "failed" and not r.adapter.is_on(r.sim)


async def turn_on_refuses_a_channel_already_on_naming_set_live(r):
    await _ready(r)
    on = await _preview(r)
    r.adapter.turn_on(r.sim)
    preview = _ok(await _call(r, "wave_preview_output_on"))
    assert preview["arguments"] is None and "wave_set_live" in preview["blocked"][0]
    mark = len(r.tap.received)
    _refused(await _call(r, "wave_output_on", on), "wave_set_live")
    assert _writes(r, mark) == [] and not _ops(r)


async def live_configure_inside_the_cover_needs_no_prompt(r):
    await _ready(r)
    await _turn_on(r)
    approved = {"low": -0.5, "high": 0.55}
    # The empty change restores the display, and is no exception.
    for change in ({"amplitude": 0.9}, {"frequency": 2000}, {"offset": 0.05}, {}):
        result = _ok(await _call(r, "wave_configure", change))
        assert result["after"]["output"] == "on"
        assert result["before"]["cover"] == result["after"]["cover"] == approved
    assert len(_ops(r)) == 1 and r.adapter.is_on(r.sim)
    status = _ok(await _call(r, "wave_status"))
    assert status["channels"][r.channel]["cover"] == approved


async def live_configure_orders_writes_so_no_state_leaves_the_cover(r):
    await _ready(r)
    await _turn_on(r)
    mark = len(r.tap.received)
    _ok(await _call(r, "wave_configure", {"amplitude": 1.05, "offset": 0.025}))
    offset, amplitude = _order(r, mark, r.adapter.offset, r.adapter.amplitude)
    assert offset < amplitude
    # No order keeps a change whose end is outside the cover inside it.
    mark = len(r.tap.received)
    message = _refused(
        await _call(r, "wave_configure", {"amplitude": 1.2, "offset": 0}),
        "wave_set_live",
        "wave_output_off",
        "wave_preview_output_on",
    )
    assert (
        "cannot make these changes one at a time" in message and _writes(r, mark) == []
    )
    assert len(_ops(r)) == 1 and r.adapter.is_on(r.sim)


async def live_configure_skips_an_impossible_intermediate_swing(r):
    await _ready(r, amplitude=0.5, offset=0.25)
    await _turn_on(r, envelope={r.channel: {"low": -0.5, "high": 0.5}})
    # High first would collapse the swing to zero. Moving low first gives
    # a full swing inside the cover, then the requested lower half.
    mark = len(r.tap.received)
    result = _ok(await _call(r, "wave_configure", {"high": 0, "low": -0.5}))
    assert len(_writes(r, mark)) == 2
    assert result["after"]["nominal_peaks"] == {"low": -0.5, "high": 0}


async def a_live_write_is_refused_when_the_present_signal_is_outside_the_cover(r):
    await _ready(r)
    await _turn_on(r)
    assert r.sim.panel_set_amplitude(1.2)
    mark = len(r.tap.received)
    for name, arguments in (
        ("wave_configure", {"frequency": 2000}),
        ("wave_trigger", {}),
    ):
        _refused(await _call(r, name, arguments), "present peaks", "wave_set_live")
    assert _writes(r, mark) == []


async def live_configure_outside_the_cover_or_another_sessions_is_refused_naming_set_live(
    r,
):
    await _ready(r)
    await _turn_on(r)
    mark = len(r.tap.received)
    _refused(await _call(r, "wave_configure", {"amplitude": 1.2}), "wave_set_live")
    r.clock.sleep(AFTER_WRITE_S)
    _refused(
        await _call(r, "wave_configure", {"frequency": 2000}, session=r.other),
        "another session",
        "wave_set_live",
    )
    theirs = _ok(await _call(r, "wave_status", session=r.other))["channels"][r.channel]
    assert theirs["output"] == "on" and theirs["cover"] is None
    assert _writes(r, mark) == []
    # A channel found on at the panel has no cover.
    _ok(await _call(r, "wave_output_off"))
    r.adapter.turn_on(r.sim)
    _refused(await _call(r, "wave_configure", {"frequency": 2000}), "wave_set_live")


async def the_cover_ends_at_off_bench_safe_deadline_or_reconnect(r):
    await _ready(r)

    async def ended(*words):
        _refused(await _call(r, "wave_configure", {"frequency": 2000}), *words)

    await _turn_on(r)
    _ok(await _call(r, "wave_output_off"))
    r.adapter.turn_on(r.sim)
    await ended("wave_set_live")
    _ok(await _call(r, "wave_output_off"))

    await _turn_on(r)
    _ok(await _call(r, "bench_safe"))
    r.adapter.turn_on(r.sim)
    await ended("wave_set_live")
    _ok(await _call(r, "wave_output_off"))

    await _turn_on(r, timer_s=60)
    r.clock.sleep(61)
    await ended("deadline", "wave_set_live")
    _ok(await _call(r, "wave_output_off"))

    await _turn_on(r)
    r.sim.power_cycle()
    r.clock.sleep(30)
    await _call(r, "wave_status")
    _ok(await _call(r, "wave_configure"))
    r.adapter.turn_on(r.sim)
    await ended("wave_set_live")


async def a_failed_output_read_ends_the_cover_on_the_direct_and_waveform_routes(r):
    """An output read that fails ends the channel's cover on every route, even
    one that leaves the link usable, and a later reading of on doesn't bring it
    back: an unmarked live change is then refused."""
    await _ready(r)

    def oversized(message):
        if message == r.adapter.output:
            return lambda _: b"x" * 256 + b"\n"
        return None

    query = {"instrument": "wave", "command": r.adapter.output}
    for route in ("direct", "waveform"):
        await _turn_on(r)
        # A read of on keeps the cover, on either route.
        if route == "direct":
            _ok(await _call(r, "command_query", query))
        else:
            _ok(await _call(r, "wave_arb_load", {"points": [1, 2]}))
        _ok(await _call(r, "wave_configure", {"frequency": 2000}))
        r.tap.rewrite = oversized
        if route == "direct":
            failed = await _call(r, "command_query", query)
        else:
            failed = await _call(r, "wave_arb_load", {"points": [1, 2]})
        r.tap.rewrite = None
        assert failed.is_error, (route, failed.structured_content)
        status = _ok(await _call(r, "wave_status"))["channels"][r.channel]
        assert status["output"] == "on" and status["cover"] is None, (route, status)
        mark = len(r.tap.received)
        _refused(await _call(r, "wave_configure", {"frequency": 3000}), "wave_set_live")
        assert _writes(r, mark) == [], route
        _ok(await _call(r, "wave_output_off"))


async def a_limits_raise_keeps_the_cover_unless_its_identity_check_fails(r):
    """A raise rechecks the identity on the same connection. Accepted, the
    session's approved range still bounds unmarked changes; refused, the
    cover ends."""
    await _ready(r)
    await _turn_on(r)
    ch = r.channel
    before = {c: dict(LIVE_LIMITS) for c in r.row.channels}

    async def raise_high(frm, high):
        after = frm | {ch: frm[ch] | {"high": high}}
        change = _ok(await _call(r, "wave_status", {"after": after}))["change"]
        args = {"before": frm, "after": after, "change": change}
        return after, await _call(r, "wave_limits_raise", args)

    after, raised = await raise_high(before, 2.0)
    _ok(raised)
    result = _ok(await _call(r, "wave_configure", {"frequency": 2000}))
    assert result["after"]["output"] == "on" and len(_ops(r)) == 2
    status = _ok(await _call(r, "wave_status"))["channels"][ch]
    assert status["cover"] == APPROVED

    def garbled(message):
        return (lambda _: b"unreadable\n") if message == r.adapter.identify else None

    r.tap.rewrite = garbled
    _, failed = await raise_high(after, 3.0)
    r.tap.rewrite = None
    assert failed.is_error, failed.structured_content
    # It failed at the recheck, after its intent.
    assert len(_ops(r)) == 3 and _ops(r)[-1]["status"] == "failed", _ops(r)[-1]
    mark = len(r.tap.received)
    _refused(await _call(r, "wave_configure", {"frequency": 3000}), "wave_set_live")
    assert _writes(r, mark) == []


async def set_live_never_sends_on_and_replaces_the_timer_and_cover(r):
    await _ready(r)
    ch = r.channel
    first, _ = await _turn_on(r)
    wide = {"high": 0.6, "low": -0.5}
    live = await _live_preview(
        r, {"amplitude": 1.08, "offset": 0.04}, timer_s=300, envelope=wide
    )
    assert live["change"] == {"amplitude": 1.08, "offset": 0.04}  # and nothing else
    mark = len(r.tap.received)
    result = _ok(await _call(r, "wave_set_live", live))
    assert r.adapter.on not in r.tap.received[mark:]
    assert result["after"]["output"] == "on"
    assert result["before"]["cover"] == APPROVED
    assert result["after"]["cover"] == live["envelope"]
    op = _ops(r)[-1]
    assert (op["effect"], op["status"]) == ("ENERGIZE", "done")
    assert op["detail"]["service_timer"]["timer_s"] == 300
    assert [o.op_id for o in r.driver.timer.obligations(ch)] == [result["op_id"]]
    assert result["op_id"] != first["op_id"]
    # The new cover: inside it, though outside the first.
    _ok(await _call(r, "wave_configure", {"amplitude": 1.1, "offset": 0.05}))
    # A change that names no timer keeps the one that stands.
    [stood] = r.driver.timer.obligations(ch)
    r.clock.sleep(5)
    kept = await _live_preview(r, {"frequency": 2000}, envelope=wide)
    assert kept["timer_s"] is None and "stays as it is" in kept["notes"][0]
    changed = _ok(await _call(r, "wave_set_live", kept))
    assert 0 < changed["timer_s"] < 300  # what's left of it
    [stands] = r.driver.timer.obligations(ch)
    assert stands.op_id != stood.op_id and stands.deadline == stood.deadline
    # Off, it names the turn-on and sends nothing.
    _ok(await _call(r, "wave_output_off"))
    mark = len(r.tap.received)
    _refused(await _call(r, "wave_set_live", live), "wave_output_on")
    assert r.adapter.on not in r.tap.received[mark:]


async def set_live_refuses_a_stale_before(r):
    await _ready(r)
    await _turn_on(r)
    live = await _live_preview(r, {"amplitude": 0.9})
    assert r.sim.panel_set_amplitude(0.8)
    count = len(_ops(r))
    mark = len(r.tap.received)
    message = _refused(await _call(r, "wave_set_live", live), "before", "0.8 Vpp")
    assert "wave_preview_set_live" in message
    assert len(_ops(r)) == count and _writes(r, mark) == []


async def set_live_can_bring_a_found_on_channel_inside_the_limits(r):
    await _ready(r, amplitude=1.2)
    r.adapter.turn_on(r.sim)
    live = await _live_preview(r, {"amplitude": 1})
    assert live["envelope"]["low"] == -0.5 and live["envelope"]["high"] <= 0.501
    result = _ok(await _call(r, "wave_set_live", live))
    assert result["after"]["nominal_peaks"] == {"low": -0.5, "high": 0.5}, result
    # Then it is covered.
    _ok(await _call(r, "wave_configure", {"frequency": 2000}))


async def trigger_is_judged_as_a_live_write(r):
    await _ready(r)
    mark = len(r.tap.received)
    assert _ok(await _call(r, "wave_trigger"))["output"] == "off"
    assert r.adapter.trigger in r.tap.received[mark:]
    r.adapter.turn_on(r.sim)
    mark = len(r.tap.received)
    _refused(await _call(r, "wave_trigger"), "wave_set_live")
    assert r.adapter.trigger not in r.tap.received[mark:]
    _ok(await _call(r, "wave_output_off"))
    await _turn_on(r)
    r.clock.sleep(AFTER_WRITE_S)
    _refused(await _call(r, "wave_trigger", session=r.other), "another session")
    mark = len(r.tap.received)
    assert _ok(await _call(r, "wave_trigger"))["output"] == "on"
    assert r.adapter.trigger in r.tap.received[mark:]


_LIVE_CHECKS = (
    preview_proposes_envelope_expect_and_notes,
    preview_gives_the_grant_notes_bench_arm_requires,
    an_armed_live_change_keeps_every_state_inside_the_grant_and_stops_past_its_deadline,
    preview_refuses_until_the_display_basis_is_the_bench_files_naming_configure,
    turn_on_refuses_arguments_that_differ_from_the_preview_naming_the_right_values,
    turn_on_refuses_peaks_outside_the_envelope_or_an_envelope_outside_the_limits,
    turn_on_accepts_an_envelope_equal_to_the_peaks_or_the_limits,
    turn_on_commits_records_unknown_and_the_timer_before_on_then_verifies,
    turn_on_refuses_a_channel_already_on_naming_set_live,
    live_configure_inside_the_cover_needs_no_prompt,
    live_configure_orders_writes_so_no_state_leaves_the_cover,
    live_configure_skips_an_impossible_intermediate_swing,
    a_live_write_is_refused_when_the_present_signal_is_outside_the_cover,
    live_configure_outside_the_cover_or_another_sessions_is_refused_naming_set_live,
    the_cover_ends_at_off_bench_safe_deadline_or_reconnect,
    a_failed_output_read_ends_the_cover_on_the_direct_and_waveform_routes,
    a_limits_raise_keeps_the_cover_unless_its_identity_check_fails,
    set_live_never_sends_on_and_replaces_the_timer_and_cover,
    set_live_refuses_a_stale_before,
    set_live_can_bring_a_found_on_channel_inside_the_limits,
    trigger_is_judged_as_a_live_write,
)


CHECKS = {
    fn.__name__: fn
    for fn in (
        connect_identifies_before_any_write,
        a_model_or_serial_mismatch_writes_nothing,
        a_panel_lock_found_on_is_released_and_reported,
        status_reports_unknown_for_what_it_could_not_read,
        status_peaks_follow_the_declared_load_not_the_panel_setting,
        configure_while_off_reads_back_and_reports_side_effects,
        configure_stops_after_an_ignored_signal_setting,
        configure_refuses_an_external_input,
        a_write_to_an_on_or_unknown_channel_is_refused_naming_the_way,
        arb_load_uploads_to_edit_memory,
        arb_load_is_refused_while_edit_memory_may_play_on_an_on_or_unknown_channel,
        arb_save_commits_before_copy_and_is_refused_while_its_slot_may_play,
        output_off_sends_off_then_verifies,
        off_is_only_a_read_of_off,
        every_stop_goes_past_leases_and_quarantine_and_lists_fixed_outputs,
        a_turn_off_after_a_lost_reply_clears_the_link_first,
        a_link_that_cannot_be_cleared_leaves_the_output_unknown_with_the_panel_way,
        busy_reasons_name_on_and_unknown_outputs,
        outputs_not_off_reads_afresh,
        the_timer_turn_off_gives_the_channels_reading,
        a_bare_channel_name_still_turns_off,
        a_stop_on_first_contact_with_a_jammed_link_names_the_panel_way,
        a_direct_reading_of_on_is_the_latest_reading,
        a_failed_output_read_leaves_it_unknown,
        a_refused_identity_leaves_the_outputs_unknown,
        a_write_not_checked_after_leaves_the_output_unknown,
        a_link_lost_after_the_stop_reads_off_leaves_it_unknown,
        a_mixed_list_keeps_its_unknown_names_when_the_stop_fails,
        a_reading_from_a_connection_dropped_in_recovery_isnt_kept,
        a_confirmed_identity_keeps_the_output_readings,
        a_configure_whose_link_is_lost_at_the_end_reports_no_off,
        a_stop_that_meets_an_os_error_still_names_bench_safe,
        *_LIMITS_CHECKS,
        *_LIVE_CHECKS,
    )
}


async def run_conformance(adapter, *, tmp_path, only):
    make_rig = generator_rig
    if CHECKS[only] in _LIMITS_CHECKS:
        make_rig = _limits_rig
    elif CHECKS[only] in _LIVE_CHECKS:
        make_rig = _live_rig
    async with make_rig(adapter, tmp_path) as rig:
        await CHECKS[only](rig)
