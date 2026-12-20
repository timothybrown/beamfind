"""Run a generator family's contract through its tools and a real worker.

The adapter supplies the simulator, the family's transport, panel operations,
wire probes, a way to jam the link so that it can't be cleared, and a pair of
settings that exercise a documented side effect. The fixture uses the first
channel, a High Z load and an initially off output.
"""

import asyncio
import errno
import hashlib
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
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
from beamfind.generator.levels import format_range, resolve_limits
from beamfind.instruments.base import ToolError
from beamfind.journal import Journal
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
from tests.test_server import connected, new_session, running, settle, text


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


class Rig:
    def __init__(self, adapter, tmp_path, *, limit=0.25, **options):
        self.adapter = adapter
        family = adapter.family
        self.channel = family.models[0].channels[0]
        unit = make_unit_config(
            name="wave",
            driver=family.model,
            wiring=adapter.wiring,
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
        return await fn(self.call, CommandArgs(unit="wave", command=command))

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
    assert "bench_safe" in refused.value.next_step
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


async def bench_safe_turns_off_past_leases_and_quarantine_and_lists_fixed_outputs(r):
    r.adapter.turn_on(r.sim)
    await r.tool("status")
    r.held = True
    with pytest.raises(Refused) as refused:
        await r.tool("output_off")
    assert any("bench_safe" in note for note in refused.value.__notes__)
    assert r.adapter.is_on(r.sim)

    # A lost reply on a link that can't be cleared quarantines the unit.
    r.adapter.jam_link(r)
    r.lose_next(r.adapter.output)
    with pytest.raises(AmbiguousIO):
        await r.tool("status")
    assert r.worker.state.health is Health.QUARANTINED
    r.adapter.unjam_link(r)
    r.tap.drop = None

    # A stop admitted just before a drain is refused by the worker.
    r.worker.drain()
    with pytest.raises(UnitUnavailable) as refused:
        await r.tool("output_off")
    shown = str(refused.value) + "".join(getattr(refused.value, "__notes__", ()))
    assert "bench_safe" in shown

    report = await r.bench_safe()
    assert report.outputs == {r.channel: "off"}, report
    assert not r.adapter.is_on(r.sim)
    assert report.cannot_switch == r.fixed()
    assert r.worker.state.health is Health.OK


async def a_turn_off_after_a_lost_reply_clears_the_link_first(r):
    r.adapter.turn_on(r.sim)
    await r.tool("status")

    # bench_safe's own verifying read is lost: it escalates once, and its
    # emergency route clears the link and identifies before sending again.
    r.lose_next(r.adapter.output)
    mark = len(r.tap.received)
    report = await r.bench_safe()
    sent = r.sent(mark)
    assert sent[:2] == [r.adapter.off, r.adapter.output]
    again = sent.index(r.adapter.off, 1)
    between = sent[2:again]
    assert len(between) >= 2 and set(between) == {r.adapter.identify}
    assert sent[again:] == [r.adapter.off, r.adapter.output]
    assert report.outputs == {r.channel: "off"}
    assert any("escalated" in note for note in report.notes)
    assert r.worker.state.health is Health.OK

    # The output_off route recovers in place: the resync, then a fresh read.
    r.adapter.turn_on(r.sim)
    r.lose_next(r.adapter.output)
    mark = len(r.tap.received)
    with pytest.raises(AmbiguousIO) as lost:
        await r.tool("output_off")
    assert any("bench_safe" in note for note in lost.value.__notes__)
    sent = r.sent(mark)
    assert sent[:2] == [r.adapter.off, r.adapter.output]
    assert set(sent[2:-1]) == {r.adapter.identify} and len(sent[2:-1]) >= 2
    assert sent[-1] == r.adapter.output
    assert r.worker.state.health is Health.OK
    assert r.worker.state.snapshot["channels"][r.channel]["live"] == "off"
    mark = len(r.tap.received)
    assert (await r.tool("output_off")).outputs == {r.channel: "off"}
    assert r.sent(mark) == [r.adapter.off, r.adapter.output]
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
    with pytest.raises(UnitUnavailable) as refused:
        await r.tool("output_off")
    notes = getattr(refused.value, "__notes__", [])
    assert "bench_safe" in str(refused.value) + "".join(notes)
    # The notice stands, but this caller may not have seen it.
    assert stop in str(refused.value) + "".join(notes)

    # Once the link clears, the notice goes, even with the output unread.
    r.adapter.unjam_link(r)
    r.garble(r.adapter.output)
    report = await r.bench_safe()
    assert report.outputs == {r.channel: "unknown"}
    assert not any(stop in notice for notice in r.worker.state.notices)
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
    with pytest.raises(TransportError) as failure:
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
    r.lose_next(r.adapter.output)
    with pytest.raises(AmbiguousIO) as failure:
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
        name="wave", driver=adapter.family.model, limits=before, wiring=adapter.wiring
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

    async def check_preview(state):
        preview = await r.client.call_tool("wave_status", {"after": after})
        assert not preview.is_error, text(preview)
        data = preview.structured_content
        assert data["channels"][ch]["output"] == state and data["change"] == change
        assert any(
            "wave_limits_raise" in n and "every output" in n and "wave_output_off" in n
            for n in data["notices"]
        )

    await check_preview("unknown")
    r.tap.rewrite = None
    r.adapter.turn_on(r.sim)
    await check_preview("on")
    live = await r.client.call_tool("wave_limits_raise", args)
    assert live.is_error and "wave_output_off" in text(live)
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
        bench_safe_turns_off_past_leases_and_quarantine_and_lists_fixed_outputs,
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
    )
}


async def run_conformance(adapter, *, tmp_path, only):
    make_rig = _limits_rig if CHECKS[only] in _LIMITS_CHECKS else generator_rig
    async with make_rig(adapter, tmp_path) as rig:
        await CHECKS[only](rig)
