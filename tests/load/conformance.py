"""Run a load family's contract through the service: its tools, a real worker and the
family's transport over a simulated serial port.

The adapter supplies the simulator, what goes over the wire, panel operations and a
few faults. The load starts in local with its input off, and the bench file limits it
to 30 V and 2 A with "none" for watts.
"""

from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest

from beamfind.daemon import build_app
from beamfind.instruments.base import ToolError
from beamfind.load.driver import LoadDriver
from beamfind.transports.base import DeviceGone, TransportError
from beamfind.workers import TAKEN_BACK, Authority, Health
from tests.conftest import FakeClock
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text


@dataclass(frozen=True)
class Adapter:
    family: type[LoadDriver]
    make_sim: Callable
    bench: str  # the bench file's entry for the load, named load
    identify: str
    remote: str
    local: str
    input: str
    off: str
    measure: str
    on_reply: bytes
    off_reply: bytes
    local_reply: bytes  # the reply about the input while the panel has control
    not_off: tuple[bytes, ...]  # other replies that are neither on nor off
    spoiled: bytes  # an off reply with a fault message in front
    setting: tuple[str, dict]  # a harmless write, as the catalog names it
    setting_wire: str
    query: str  # a direct query that isn't about the input
    on_off: Callable  # the panel's own keys
    take_panel: Callable
    restart: Callable
    lose_reply: Callable
    is_remote: Callable
    other_model: Callable  # makes the simulator a model with another panel stop
    other_stop: str  # words only in that model's panel stop


class Tap:
    """The simulated load, with every command recorded, chosen replies in place of
    its own, and something to do right after a command arrives."""

    def __init__(self, sim):
        self.sim = sim
        self.received: list[str] = []
        self.times: list[float] = []
        self.answers: dict[str, list[bytes]] = {}
        self.after: dict[str, Callable] = {}
        self._sent: list[tuple[float, bytes]] = []

    @property
    def gone(self):
        return self.sim.gone

    def line_settings_match(self, settings):
        return self.sim.line_settings_match(settings)

    def receive_bytes(self, data, now):
        command = data.decode("ascii").strip()
        self.received.append(command)
        self.times.append(now)
        if answers := self.answers.get(command):
            # The last answer stays, so a repeated query gets it again.
            reply = answers.pop(0) if len(answers) > 1 else answers[0]
            self._sent.append((now + 0.010, reply))
        else:
            self.sim.receive_bytes(data, now)
        if after := self.after.pop(command, None):
            after(self.sim)

    def output(self, now, settings):
        due = [data for at, data in self._sent if at <= now]
        self._sent = [(at, data) for at, data in self._sent if at > now]
        return self.sim.output(now, settings) + b"".join(due)


class Rig:
    def __init__(self, adapter, tmp_path):
        self.adapter = adapter
        self.clock = clock = FakeClock()
        self.sim = adapter.make_sim(clock=clock.monotonic, serial="1234567")
        self.tap = Tap(self.sim)
        path = write_bench(tmp_path, adapter.bench)
        self.app = build_app(
            path,
            simulate=True,
            sims={"load": self.tap},
            drivers_dir=path.parent / "drivers",
            monotonic=clock.monotonic,
            boot=clock.monotonic,
            sleep=clock.sleep,
            wall=clock.wall,
        )
        self.session = new_session()
        self.other = new_session("session B")

    @property
    def worker(self):
        return self.app.workers["load"]

    @property
    def driver(self):
        return self.app.drivers["load"]

    @property
    def state(self):
        return self.worker.state

    @property
    def live(self):
        return self.state.snapshot["channels"]["INPUT"]["live"]

    def mark(self):
        """Forget what was sent so far."""
        self.tap.received.clear()
        self.tap.times.clear()

    @property
    def sent(self):
        return self.tap.received

    async def tool(self, name, info=None, **arguments):
        async with connected(self.app, "legacy", info or self.session) as client:
            try:
                return await client.call_tool(name, arguments)
            finally:
                await settle(self.app)  # a hand-back can follow a call

    async def reserve(self, info=None):
        held = await self.tool(
            "bench_reserve",
            info,
            instruments=["load"],
            minutes=30.0,
            purpose="a load test",
            label="test",
        )
        assert not held.is_error, text(held)

    async def submit(self, sequence, *, writes):
        """A sequence of this session's own, on the ordinary route."""
        try:
            return await self.worker.submit(
                sequence,
                label="test",
                authority=Authority(self.session.token, self.session.label, "none"),
                writes=writes,
                deadline_s=30,
            )
        finally:
            await settle(self.app)  # a hand-back can follow a call

    async def write(self):
        """The class's ordinary write, which every setting will go through."""

        def sequence(ctx):
            with self.driver.write_sequence(ctx):
                ctx.send(*self.adapter.setting)

        return await self.submit(sequence, writes=True)

    async def read(self):
        """An ordinary read, as the bench file's editor makes it."""
        return await self.submit(self.driver.outputs_not_off, writes=False)

    async def hold(self):
        """Reserve the load and write to it, so Beamfind keeps it in remote."""
        await self.reserve()
        await self.write()
        assert self.state.remote == "held" and self.adapter.is_remote(self.sim)

    async def quarantine(self):
        self.adapter.lose_reply(self.sim)
        with pytest.raises(TransportError):
            await self.read()
        assert self.state.health is Health.QUARANTINED


@asynccontextmanager
async def load_rig(adapter, tmp_path):
    rig = Rig(adapter, tmp_path)
    async with running(rig.app, rig.session, rig.other):
        await settle(rig.app)
        yield rig


async def connect_identifies_before_any_write(r):
    a = r.adapter
    # Start-up reads the input once and hands the panel straight back.
    assert r.sent == [a.identify, a.remote, a.input, a.local]
    assert r.live == "off" and not a.is_remote(r.sim)
    assert r.driver.row in r.driver.models

    # A load plugged in again is identified again, and is unknown until read.
    r.sim.gone = True
    with pytest.raises(TransportError):
        await r.read()
    assert r.live == "unknown"
    r.sim.gone = False
    r.mark()
    await r.write()
    assert r.sent[:3] == [a.identify, a.remote, a.input]


async def a_model_or_serial_mismatch_writes_nothing(r):
    a = r.adapter
    found = r.sim.serial, r.sim.model
    for wrong in ({"serial": "wrong"}, {"model": "WRONG1"}):
        r.sim.gone = True
        with pytest.raises(TransportError):
            await r.read()
        r.sim.gone = False
        r.sim.serial, r.sim.model = found
        vars(r.sim).update(wrong)
        r.mark()
        for name in ("load_input_off", "bench_safe"):
            result = await r.tool(name)
            assert next(iter(wrong.values())) in text(result)
        with pytest.raises(ToolError, match="isn't the instrument"):
            await r.write()
        assert set(r.sent) == {a.identify}
        assert r.live == "unknown" and r.state.identity is None
        assert not (await r.tool("bench_safe")).structured_content["all_off"]


async def an_ordinary_call_checks_for_a_takeover_before_taking_remote(r):
    a = r.adapter
    # Not held: Beamfind had handed the panel back, so there is nothing to check.
    r.mark()
    await r.reserve()
    await r.write()
    assert r.sent == [a.remote, a.input, a.setting_wire]
    assert r.state.remote == "held"

    # Held: only the read of the input, and remote isn't taken again.
    r.mark()
    await r.write()
    assert r.sent == [a.input, a.setting_wire]
    r.mark()
    assert await r.read() == []
    assert r.sent == [a.input]
    r.mark()
    direct = await r.tool("command_query", instrument="load", command=a.query)
    assert not direct.is_error, text(direct)
    assert r.sent == [a.input, a.query]

    # A direct query never takes remote, even where nothing was held.
    r.mark()
    released = await r.tool("bench_release", instruments=["load"])
    assert not released.is_error, text(released)
    assert r.sent == [a.input, a.local] and not a.is_remote(r.sim)
    r.mark()
    await r.tool("command_query", instrument="load", command=a.query)
    assert r.sent == [a.query]


async def a_takeover_ends_the_lease_and_nothing_takes_remote_back(r):
    a = r.adapter
    for ordinary in ("write", "read", "query"):
        await r.hold()
        a.take_panel(r.sim)
        r.mark()
        if ordinary == "write":
            with pytest.raises(ToolError, match=TAKEN_BACK):
                await r.write()
        elif ordinary == "read":
            assert await r.read() == ["INPUT reads unknown (not read off)"]
        else:
            query = await r.tool("command_query", instrument="load", command=a.query)
            assert query.is_error and TAKEN_BACK in text(query)
        assert r.sent == [a.input]
        status = (await r.tool("bench_status")).structured_content
        assert status["leases"] == [] and r.live == "unknown"
        [notice] = [n for n in r.state.notices if n.startswith(TAKEN_BACK)]
        assert "found in local: it was power-cycled, or its panel was taken" in notice
        assert f"{r.driver.local_key} key" not in notice

        # Nothing takes remote until the user approves bench_reclaim.
        r.mark()
        with pytest.raises(ToolError, match="bench_reclaim"):
            await r.write()
        assert await r.read() == ["INPUT reads unknown (not read off)"]
        await r.tool("command_query", instrument="load", command=a.query)
        assert a.remote not in r.sent and not a.is_remote(r.sim)

        reclaimed = await r.tool("bench_reclaim", instruments=["load"])
        assert not reclaimed.is_error, text(reclaimed)
        assert not any(n.startswith(TAKEN_BACK) for n in r.state.notices)
        await r.write()
        assert a.is_remote(r.sim)


async def a_write_while_the_input_is_on_or_unknown_is_refused_naming_the_way(r):
    a = r.adapter
    a.on_off(r.sim)
    r.mark()
    with pytest.raises(ToolError, match="INPUT is on(.|\n)*load_input_off"):
        await r.write()
    assert a.setting_wire not in r.sent and r.live == "on"

    for reply in a.not_off:
        r.tap.answers[a.input] = [reply]
        with pytest.raises(ToolError, match="load_status"):
            await r.write()
        assert r.live == "unknown"
    assert a.setting_wire not in r.sent and r.sim.input_on
    r.tap.answers.clear()

    # The same while Beamfind holds the load in remote.
    assert not (await r.tool("load_input_off")).is_error
    await r.hold()
    r.mark()
    r.tap.answers[a.input] = [a.on_reply]
    with pytest.raises(ToolError, match="INPUT is on(.|\n)*load_input_off"):
        await r.write()
    assert r.sent == [a.input]


async def input_off_takes_remote_sends_off_then_verifies(r):
    a = r.adapter
    a.on_off(r.sim)
    r.mark()
    result = await r.tool("load_input_off")
    assert not result.is_error, text(result)
    report = result.structured_content
    assert report["outputs"] == {"INPUT": "off"}
    assert "0 A and 0 W" in report["details"]["INPUT"]
    assert r.sent == [a.remote, a.off, a.input, a.measure, a.local]
    assert not r.sim.input_on and r.live == "off"
    assert r.state.remote == "local"

    # A stop doesn't check first, even while Beamfind holds the load in remote.
    await r.hold()
    r.mark()
    assert not (await r.tool("load_input_off")).is_error
    assert r.sent[:3] == [a.remote, a.off, a.input]


async def off_is_only_a_read_of_off(r):
    a = r.adapter

    async def stop():
        result = await r.tool("load_input_off")
        assert not result.is_error, text(result)
        live = result.structured_content["outputs"]["INPUT"]
        assert live == r.live and r.state.off_verified == (live == "off")
        safe = await r.tool("bench_safe")
        assert safe.structured_content["all_off"] == (live == "off")
        assert safe.structured_content["units"]["load"]["outputs"] == {"INPUT": live}
        if live != "off":
            assert r.driver.panel_stop() in text(result)
            assert r.driver.panel_stop() in text(safe)
        return live

    assert await stop() == "off"
    # The input is off throughout. Only the reply differs.
    for reply in (a.local_reply, *a.not_off, a.spoiled):
        r.tap.answers[a.input] = [reply]
        assert await stop() == "unknown", reply
    r.tap.answers[a.input] = [a.on_reply]
    assert await stop() == "on"

    # A reply that a fault message ran into is asked for again, once.
    r.tap.answers[a.input] = [a.spoiled, a.off_reply]
    r.mark()
    result = await r.tool("load_input_off")
    assert result.structured_content["outputs"] == {"INPUT": "off"}
    assert r.sent.count(a.input) == 2 and r.sent.count(a.off) == 1

    # A link that fails clears the reading.
    r.tap.answers.clear()
    assert await stop() == "off"
    await r.quarantine()
    assert r.live == "unknown" and not r.state.off_verified


async def input_off_works_while_the_owner_has_the_panel_and_hands_it_back(r):
    a = r.adapter
    await r.hold()
    # Beamfind hasn't noticed yet that the panel was taken.
    a.take_panel(r.sim)
    a.on_off(r.sim)
    result = await r.tool("load_input_off")
    assert result.structured_content["outputs"] == {"INPUT": "off"}
    assert not r.sim.input_on and not a.is_remote(r.sim)

    # It has noticed.
    await r.write()
    a.take_panel(r.sim)
    a.on_off(r.sim)
    with pytest.raises(ToolError, match=TAKEN_BACK):
        await r.write()
    r.mark()
    for stop in ("load_input_off", "bench_safe"):
        assert r.sim.input_on
        assert not (await r.tool(stop)).is_error
        assert r.live == "off" and not r.sim.input_on
        assert r.sent[-1] == a.local and not a.is_remote(r.sim)
        a.on_off(r.sim)
    # The stop didn't take the panel from the user for good.
    with pytest.raises(ToolError, match="bench_reclaim"):
        await r.write()


async def bench_safe_turns_off_past_leases_and_quarantine(r):
    a = r.adapter
    a.on_off(r.sim)
    await r.reserve(r.other)
    refused = await r.tool("load_input_off")
    assert refused.is_error and "bench_safe" in text(refused)
    assert r.sim.input_on
    r.mark()
    safe = await r.tool("bench_safe")
    assert safe.structured_content["all_off"] and not r.sim.input_on
    assert r.sent == [a.remote, a.off, a.input, a.measure, a.local]

    a.on_off(r.sim)
    await r.quarantine()
    r.mark()
    refused = await r.tool("load_input_off", r.other)
    assert refused.is_error and "bench_safe" in text(refused)
    assert r.sent == [] and r.sim.input_on
    safe = await r.tool("bench_safe")
    assert safe.structured_content["all_off"] and not r.sim.input_on
    assert r.sent == [a.identify, a.remote, a.off, a.input, a.measure, a.local]
    assert r.state.health is Health.OK


async def a_stop_that_cannot_be_confirmed_reads_unknown_with_the_panel_way(r):
    a = r.adapter
    a.on_off(r.sim)
    # The stop reaches the load, but no reply comes back.
    r.tap.answers[a.input] = [b""]
    r.mark()
    result = await r.tool("load_input_off")
    assert result.is_error and a.off in r.sent
    assert "bench_safe" in text(result) and r.driver.panel_stop() in text(result)
    assert r.live == "unknown" and not r.state.off_verified
    assert any(r.driver.panel_stop() in n for n in r.state.notices)
    safe = (await r.tool("bench_safe")).structured_content
    assert not safe["all_off"]
    assert safe["units"]["load"]["outputs"] == {"INPUT": "unknown"}
    assert any(r.driver.panel_stop() in n for n in safe["units"]["load"]["notes"])

    # Once a stop is confirmed, the standing notice goes.
    r.tap.answers.clear()
    assert (await r.tool("bench_safe")).structured_content["all_off"]
    assert not any(r.driver.panel_stop() in n for n in r.state.notices)

    # Another model of the family may have another panel. None of its reads is
    # verified, but a stop still goes out.
    compact = r.driver.panel_stop()
    r.sim.gone = True
    with pytest.raises(TransportError):
        await r.read()
    r.sim.gone = False
    a.other_model(r.sim)
    r.mark()
    result = await r.tool("load_input_off")
    assert result.structured_content["outputs"] == {"INPUT": "unknown"}
    assert r.sent == [a.identify, a.remote, a.off, a.local]
    assert a.other_stop in text(result) and compact not in text(result)


async def busy_reasons_and_outputs_not_off_name_on_and_unknown_inputs(r):
    a = r.adapter
    assert await r.read() == []
    assert r.driver.busy_reasons(r.state) == []

    a.on_off(r.sim)
    assert await r.read() == ["INPUT reads on"]
    [reason] = r.driver.busy_reasons(r.state)
    assert "last read on" in reason and "load_input_off" in reason

    r.tap.answers[a.input] = [a.not_off[0]]
    assert await r.read() == ["INPUT reads unknown (not read off)"]
    [reason] = r.driver.busy_reasons(r.state)
    assert "last read unknown" in reason and "load_status" in reason


async def a_restart_is_a_reconnect_and_a_stop_still_finishes(r):
    a = r.adapter
    await r.hold()
    # Between calls. The next call meets the startup lines, takes a new connection
    # and goes on. The load was found in local for a known reason: no takeover.
    generation = r.state.generation
    a.restart(r.sim)
    began = r.clock.monotonic()
    r.mark()
    await r.write()
    assert r.sent == [a.identify, a.remote, a.input, a.setting_wire]
    assert r.tap.times[0] - began > 1.5
    assert r.state.generation > generation and r.state.health is Health.OK
    assert not any(n.startswith(TAKEN_BACK) for n in r.state.notices)

    # In the middle of a stop, after any of its commands, on either route.
    for route in ("load_input_off", "bench_safe"):
        for command in (a.remote, a.off, a.input, a.measure):
            generation = r.state.generation
            r.tap.after[command] = a.restart
            r.mark()
            result = await r.tool(route)
            assert not result.is_error, (command, text(result))
            assert r.live == "off" and not a.is_remote(r.sim)
            again = r.sent.index(a.identify)
            assert r.sent[again:] == [
                a.identify,
                a.remote,
                a.off,
                a.input,
                a.measure,
                a.local,
            ]
            quiet = r.tap.times[again] - r.tap.times[again - 1]
            assert quiet > 1.5 and r.state.generation > generation

    # While the load is set aside, and still sending its startup lines.
    await r.quarantine()
    a.restart(r.sim)
    r.mark()
    safe = await r.tool("bench_safe")
    assert safe.structured_content["all_off"] and r.state.health is Health.OK
    assert r.sent == [a.identify, a.remote, a.off, a.input, a.measure, a.local]

    # A read the restart cuts short gives no reading, though the input is off.
    r.tap.after[a.input] = a.restart
    with pytest.raises(DeviceGone):
        await r.read()
    assert r.live == "unknown" and not r.sim.input_on


CHECKS = {
    check.__name__: check
    for check in (
        connect_identifies_before_any_write,
        a_model_or_serial_mismatch_writes_nothing,
        an_ordinary_call_checks_for_a_takeover_before_taking_remote,
        a_takeover_ends_the_lease_and_nothing_takes_remote_back,
        a_write_while_the_input_is_on_or_unknown_is_refused_naming_the_way,
        input_off_takes_remote_sends_off_then_verifies,
        off_is_only_a_read_of_off,
        input_off_works_while_the_owner_has_the_panel_and_hands_it_back,
        bench_safe_turns_off_past_leases_and_quarantine,
        a_stop_that_cannot_be_confirmed_reads_unknown_with_the_panel_way,
        busy_reasons_and_outputs_not_off_name_on_and_unknown_inputs,
        a_restart_is_a_reconnect_and_a_stop_still_finishes,
    )
}


async def run_conformance(adapter, *, tmp_path, only):
    async with load_rig(adapter, tmp_path) as rig:
        await CHECKS[only](rig)
