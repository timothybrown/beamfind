"""Run a load family's contract through the service: its tools, a real worker and the
family's transport over a simulated serial port.

The adapter supplies the simulator, what goes over the wire, panel operations and a
few faults. The load starts in local with its input off, and the bench file limits it
to 30 V and 2 A with "none" for watts.
"""

import json
import os
import sys
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from load_check import LoadLog, assert_load_safe

from beamfind.benchfile import BenchFileChanged
from beamfind.config import ChannelLimit, load_bench
from beamfind.daemon import build_app
from beamfind.instruments.base import ToolError
from beamfind.load.driver import LoadDriver
from beamfind.transports.base import DeviceGone, TransportError
from beamfind.workers import (
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    Authority,
    Health,
    Refused,
)
from tests.conftest import FakeClock
from tests.load import turn_on_checks
from tests.restart_rule import waits_only_for_beamfinds_own
from tests.test_benchfile import write_bench
from tests.test_server import connected, new_session, running, settle, text

FOUND_LOCAL = "found in local: it was power-cycled, or its panel was taken back"
# What a call says of one that fell silent with nothing known to be on.
SWITCHED_OFF = "It's switched off or unplugged, which is normal if the user isn't using"
NOT_ANSWERING = (
    "the load isn't answering; if it's switched off, switch it on and try again"
)

# The load check (``load_check``) judges every test that uses these rigs, but for the
# ones that take steps the service never would.
BY_HAND = {
    "test_levels_and_setpoints_go_out_as_plain_decimals": (
        "it calls the family's own hooks, not the class that puts them in order"
    ),
    "test_an_overdue_timer_fires_at_the_first_connection_after_a_restart": (
        "it journals a turn-on by hand, as if a crashed service had made it"
    ),
    "test_a_pending_timer_carries_on_after_a_restart_without_its_cover": (
        "it journals a turn-on by hand, as if a crashed service had made it"
    ),
    "test_a_clean_stop_catches_an_input_on_that_was_in_flight": (
        "it sends a turn-on of its own, which nobody asked for"
    ),
    "test_only_a_read_of_off_after_a_turn_off_ends_the_timer[timer]": (
        "it keeps the load from reading off for minutes after the deadline"
    ),
}


def _in_ascii(data: bytes) -> str:
    return data.decode("ascii").strip()


@dataclass(frozen=True)
class Numbers:
    """What differs from one make to the next in the simulated model's own numbers. Its
    step for amps has to be 0.001, and its volts and amps above the bench file's
    limits."""

    watts: int  # its rating
    volts_step: float
    ohms: tuple[float, float]
    ohms_step: str
    past_ohms: tuple[float, float]  # one just under them, and one just over
    off_an_ohms_step: str
    # A resistance that draws 1 to 3 mA from 5 V, that current and one step more, in amps.
    few_amps: tuple[float, float, float]
    # Its shutoff settings and its setpoints as it's switched on, in cc.
    levels: dict[str, float]
    setpoints: dict[str, float]
    watts_step: float = 0.001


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
    mode: str
    setpoints: dict[str, str]
    levels: dict[str, str]
    sense: str
    short: str
    program: str
    select: dict[str, str]
    set_value: dict[str, str]  # the setting command for each test value below
    refused: bytes
    switch_short: Callable
    trip_reply: bytes
    trips_reply: bytes  # the same, with the voltage and the power flags set
    clear_reply: bytes
    unread_flag: bytes  # the same, with one trip flag that is neither on nor off
    zero_level: bytes
    low_level: bytes
    on_reply: bytes
    off_reply: bytes
    local_reply: bytes  # the reply about the input while the panel has control
    not_off: tuple[bytes, ...]  # other replies that are neither on nor off
    spoiled: bytes | None  # an off reply with a fault message in front, if it sends any
    never_replies: tuple[bytes, ...]  # what can follow a reply and isn't one
    setting: tuple[str, dict]  # a harmless write, as the catalog names it
    setting_wire: str
    query: str  # a direct query that isn't about the input
    on_off: Callable  # the panel's own keys
    take_panel: Callable
    restart: Callable
    switch_off: Callable  # at the mains switch, with the cable still in
    switch_on: Callable
    lose_reply: Callable
    is_remote: Callable
    panel_stop: str  # what people are told to do at the panel, in full
    other_model: Callable  # makes the simulator a model with another panel stop
    other_stop: str
    clear: str  # how the audit log names a clear of the link
    on: str
    set_number: dict[str, str]  # each setpoint's and level's command, by mode or unit
    set_source: Callable  # the source's volts, and the most amps it gives
    other_mode: bytes  # a mode other than cc
    program_reply: bytes  # a test program selected
    numbers: Numbers
    # What was sent, as the texts above have it.
    words: Callable[[bytes], str] = _in_ascii
    # What trip_reply and trips_reply report, and what the load says of unread_flag.
    trip: tuple[str, str] = ("ocp", "high current")
    trips: str = "high voltage and high power"
    unread: str = (
        "Beamfind couldn't read whether the load had shut itself off. Try again."
    )
    flags: tuple[str, ...] = ("ovp", "ocp", "opp")
    error: str = "ERR"  # how a setting that the load refused is told
    ignored: bytes = b""  # the answer to a setting that it doesn't take, with no sign
    odd: tuple[bytes, ...] = (
        b"ERR\n",
        b"\n",
    )  # an identity's, from a load that is there
    wrong_model: str = "WRONG1"
    other_reads: bool = False  # whether the other model's input can be read
    # Whether each answer is checked as a whole, so that one with another behind it is lost.
    framed: bool = False
    # Whether it says nothing as it starts, so that nothing explains finding it in local.
    starts_unseen: bool = False
    # Whether in local it answers all but the input as in remote.
    reads_in_local: bool = False
    # What a turn-on sets behind the shutoff settings, and asks behind their questions.
    more_sets: tuple[str, ...] = ()
    more_asked: tuple[str, ...] = ()
    # Whether its answer about the input has its warnings too. A load that shut itself off
    # then gets no setting.
    warns_beside: bool = False
    short_keeps_mode: bool = True  # whether SHORT holds back a change of the mode
    at_once_s: float = 0.1  # how long a stop's own first question takes
    # How long a live change's reads take, and those after its readings.
    reads_s: tuple[float, float] = (0.5, 0.045)

    @property
    def asks_levels(self) -> tuple[str, ...]:
        return (*self.levels.values(), *self.more_asked)

    @property
    def spoils(self) -> tuple[bytes, ...]:
        return () if self.spoiled is None else (self.spoiled,)


class Tap:
    """The simulated load, with every command recorded, chosen replies in place of
    its own, and something to do right after a command arrives."""

    def __init__(self, sim, words=_in_ascii):
        self.sim, self.words = sim, words
        self.received: list[str] = []
        self.times: list[float] = []
        self.answers: dict[str, list[bytes | None]] = {}
        self.after: dict[str, Callable] = {}
        self._sent: list[tuple[float, bytes]] = []

    @property
    def gone(self):
        return self.sim.gone

    def line_settings_match(self, settings):
        return self.sim.line_settings_match(settings)

    def port_opened(self, now):
        self._sent.clear()  # what came while no port was open is lost
        self.sim.port_opened(now)

    def receive_bytes(self, data, now):
        command = self.words(data)
        self.received.append(command)
        self.times.append(now)
        # The last answer stays, so a repeated query gets it again. None is the load's
        # own reply.
        answers = self.answers.get(command, [None])
        reply = answers.pop(0) if len(answers) > 1 else answers[0]
        if reply is None:
            self.sim.receive_bytes(data, now)
        else:
            self._sent.append((now + 0.010, reply))
        if after := self.after.pop(command, None):
            after(self.sim)

    def say(self, data, at=0.0):
        """Send something unasked."""
        self._sent.append((at, data))

    def output(self, now, settings):
        due = [data for at, data in self._sent if at <= now]
        self._sent = [(at, data) for at, data in self._sent if at > now]
        return self.sim.output(now, settings) + b"".join(due)


class Rig:
    def __init__(self, adapter, tmp_path):
        self.adapter = adapter
        self.clock = clock = FakeClock()
        self.sim = adapter.make_sim(clock=clock.monotonic, serial="1234567")
        self.tap = Tap(self.sim, adapter.words)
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
        self.observe()

    def observe(self):
        """Keep the load check's log, which lasts as long as the simulated load. It
        knows only the OWON OEL's commands."""
        self.log = getattr(self.sim, "observed", None)
        if self.log is None:
            wall = self.clock.wall
            self.log = LoadLog(self.sim, "load", serial="1234567", wall=wall)
            self.sim.observed = self.log
        attach = self.app._attach_drivers

        def attached():
            attach()
            self.log.watch(self.app)

        self.app._attach_drivers = attached

    def judge(self):
        """Hold what this test did to the load's safety rules, once the service has
        stopped. A test that failed has said what is wrong already."""
        test = os.environ["PYTEST_CURRENT_TEST"].split("::")[-1].split(" (")[0]
        skipped = test in BY_HAND or test.split("[")[0] in BY_HAND
        if not skipped and getattr(sys, "last_exc", None) is None:
            assert_load_safe(self.log)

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
        info = info or self.session
        self.log.asked(info.token, name, arguments)
        async with connected(self.app, "legacy", info) as client:
            try:
                result = await client.call_tool(name, arguments)
            finally:
                await settle(self.app)  # a hand-back can follow a call
        if not result.is_error:
            self.log.answered(info.token, name, result.structured_content)
        self.log.note("tick")
        return result

    async def status(self):
        """What bench_status says about the load."""
        report = (await self.tool("bench_status")).structured_content
        [load] = report["units"]
        return load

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

    def toggle(self):
        """Press On/Off at the panel, and leave the panel as it was."""
        locked = self.adapter.is_remote(self.sim)
        if locked:
            self.adapter.take_panel(self.sim)
        self.adapter.on_off(self.sim)
        if locked:
            self.adapter.take_panel(self.sim)
        assert self.adapter.is_remote(self.sim) == locked

    def turn_on(self):
        """Turn the input on at the panel, and leave the panel as it was."""
        self.toggle()
        assert self.sim.input_on

    async def arm(self, volts=10.0, amps=1.0, minutes=10.0):
        grant = ChannelLimit(volts=volts, amps=amps)
        armed = await self.tool(
            "bench_arm",
            envelope={"load": {"INPUT": grant.model_dump()}},
            minutes=minutes,
            label="test",
            notes=self.driver.grant_notes({"INPUT": grant}),
        )
        assert not armed.is_error, text(armed)
        assert self.app.arming.active(self.session.token) is not None

    async def preview(self, **arguments):
        result = await self.tool("load_preview_input_on", **arguments)
        assert not result.is_error, text(result)
        return result.structured_content

    async def arguments(self, **asked):
        """A turn-on as the preview gives it, with each limit and a timer asked for: 0.1 A in
        cc, up to a step under its 0.11 A, unless asked otherwise."""
        asked = {
            "mode": "cc",
            "setpoint": 0.1,
            "max_volts": 5.5,
            "timer_s": 600,
        } | asked
        asked = {"max_amps": 0.11} | asked
        if asked["mode"] == "cc" and "change_to" not in asked:
            asked["change_to"] = round(asked["max_amps"] - 0.001, 3)
        watts = Decimal(str(asked["max_volts"])) * Decimal(str(asked["max_amps"]))
        step = Decimal(str(self.adapter.numbers.watts_step))
        asked = {"max_watts": float(watts // step * step)} | asked
        preview = await self.preview(**asked)
        assert preview["blocked"] == [], preview["blocked"]
        return preview["arguments"]

    async def input_on(self, **asked):
        """Turn the input on through the prompt's route."""
        result = await self.tool("load_input_on", **await self.arguments(**asked))
        assert not result.is_error, text(result)
        assert self.sim.input_on and self.live == "on"
        return result.structured_content

    async def direct(self, command):
        return await self.tool("command_query", instrument="load", command=command)

    async def raise_amps(self, amps):
        return await self.raise_limits(amps=amps)

    async def raise_limits(self, **limits):
        return await self.tool("load_limits_raise", **await _raise_args(self, **limits))

    async def found_taken_back(self, result, takeovers):
        """What every stop that found the panel taken back must leave: the input read
        off, the panel handed back, and one takeover with its usual consequences."""
        assert not result.is_error, text(result)
        report = result.structured_content
        report = report["units"]["load"] if "units" in report else report
        assert report["outputs"] == {"INPUT": "off"}
        assert self.live == "off" and not self.sim.input_on
        assert self.state.remote == "local" and not self.adapter.is_remote(self.sim)
        assert FOUND_LOCAL in text(result) and TAKEN_BACK not in text(result)
        assert self.worker.takeovers() == takeovers + 1
        assert (await self.tool("bench_status")).structured_content["leases"] == []
        assert self.app.arming.active(self.session.token) is None
        self.mark()
        with pytest.raises(ToolError, match="bench_reclaim"):
            await self.write()
        assert self.sent == []
        reclaimed = await self.tool("bench_reclaim", instruments=["load"])
        assert not reclaimed.is_error, text(reclaimed)

    async def is_absent(self):
        """The load doesn't answer, and nothing says that its input is off."""
        status = await self.status()
        assert status["health"] == "absent" and NOT_ANSWERING in status["health_reason"]
        assert status["outputs"] == {"INPUT": "unknown"}
        assert not self.state.off_verified

    async def bench_safe_fails(self):
        """bench_safe on a load that doesn't answer: unknown, with the panel's way."""
        result = await self.tool("bench_safe")
        assert NOT_ANSWERING in text(result)
        safe = result.structured_content
        assert not safe["all_off"]
        load = safe["units"]["load"]
        assert (
            load["outputs"] == {"INPUT": "unknown"} == (await self.status())["outputs"]
        )
        assert any(self.adapter.panel_stop in note for note in load["notes"])

    async def unplug(self):
        """Pull the cable, let a call notice, and plug it back in."""
        self.sim.gone = True
        with pytest.raises(TransportError):
            await self.read()
        self.sim.gone = False

    async def quarantine(self):
        self.adapter.lose_reply(self.sim)
        with pytest.raises(TransportError):
            await self.read()
        assert self.state.health is Health.QUARANTINED


@asynccontextmanager
async def load_rig(adapter, tmp_path, *, switched_off=False):
    rig = Rig(adapter, tmp_path)
    if switched_off:
        adapter.switch_off(rig.sim)
    async with running(rig.app, rig.session, rig.other):
        await settle(rig.app)
        yield rig
    rig.judge()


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
    for wrong in ({"serial": "7654321"}, {"model": a.wrong_model}):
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

    # Asking again after a fault message ran into the reply changes none of that, and
    # a second spoiled reply is no identity at all.
    for replies in ([a.spoiled, None], [a.spoiled]) if a.spoiled else ():
        r.tap.answers[a.identify] = replies
        r.mark()
        assert not (await r.tool("bench_safe")).structured_content["all_off"]
        assert r.sent == [a.identify] * 2 and r.state.identity is None


async def an_ordinary_call_checks_for_a_takeover_before_taking_remote(r):
    a = r.adapter
    # Not held: Beamfind had handed the panel back, so there is nothing to check.
    r.mark()
    await r.reserve()
    await r.write()
    assert r.sent == [a.remote, a.input, a.setting_wire]
    assert r.state.remote == "held"
    # The reading that this write depended on still stands after it.
    status = await r.status()
    assert status["remote"] == "held" and status["outputs"] == {"INPUT": "off"}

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
    # So on a new connection, the input is still unknown after one.
    await r.unplug()
    assert not (await r.direct(a.identify)).is_error
    assert (await r.status())["outputs"] == {"INPUT": "unknown"}


async def a_takeover_ends_the_lease_and_nothing_takes_remote_back(r):
    a = r.adapter
    for ordinary in ("write", "read", "query"):
        await r.hold()
        a.take_panel(r.sim)
        r.mark()
        if ordinary == "write":
            with pytest.raises(ToolError, match=TREATED_AS_TAKEN_BACK) as refused:
                await r.write()
            why = str(refused.value)
            assert FOUND_LOCAL in why and TAKEN_BACK not in why
        elif ordinary == "read":
            assert await r.read() == ["INPUT reads unknown (not read off)"]
        else:
            query = await r.tool("command_query", instrument="load", command=a.query)
            assert query.is_error and FOUND_LOCAL in text(query)
        assert r.sent == [a.input]
        status = (await r.tool("bench_status")).structured_content
        assert status["leases"] == [] and r.live == "unknown"
        # An empty line doesn't show who did it, or that anyone did.
        [notice] = [n for n in r.state.notices if n.startswith(TREATED_AS_TAKEN_BACK)]
        assert FOUND_LOCAL in notice and "bench_reclaim" in notice
        assert "test's lease" in notice
        assert TAKEN_BACK not in notice and f"{r.driver.local_key} key" not in notice
        assert not any(n.startswith(TAKEN_BACK) for n in r.state.notices)

        # Nothing takes remote until the user approves bench_reclaim.
        r.mark()
        with pytest.raises(ToolError, match="bench_reclaim"):
            await r.write()
        assert await r.read() == ["INPUT reads unknown (not read off)"]
        await r.tool("command_query", instrument="load", command=a.query)
        assert a.remote not in r.sent and not a.is_remote(r.sim)

        reclaimed = await r.tool("bench_reclaim", instruments=["load"])
        assert not reclaimed.is_error, text(reclaimed)
        taken = TAKEN_BACK, TREATED_AS_TAKEN_BACK
        assert not any(n.startswith(taken) for n in r.state.notices)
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

    # A load that Beamfind left in remote is asked first. One still there gets no
    # request for remote, and stays there while its session holds it. The first
    # reading is never the stop's own, whatever it says.
    await r.hold()
    for stop in ("load_input_off", "bench_safe"):
        for on in (False, True):
            if on:
                r.turn_on()
            r.mark()
            assert not (await r.tool(stop)).is_error
            assert r.sent == [a.input, a.off, a.input, a.measure]
            assert r.live == "off" and not r.sim.input_on
            assert r.state.remote == "held" and a.is_remote(r.sim)

    # Nothing that first question meets holds the stop up: a lost reply, or one that
    # says neither on nor off.
    for stop in ("load_input_off", "bench_safe"):
        for reply in (None, *a.not_off, *a.spoils):
            r.turn_on()
            looks = [a.input]
            if reply is None:
                a.lose_reply(r.sim)
                looks.append(a.identify)
            elif reply == a.spoiled:
                looks.append(a.input)
                r.tap.answers[a.input] = [reply, reply, None]
            else:
                r.tap.answers[a.input] = [reply, None]
            r.mark()
            result = await r.tool(stop)
            assert not result.is_error, (reply, text(result))
            assert r.sent == [*looks, a.remote, a.off, a.input, a.measure], reply
            assert r.live == "off" and not r.sim.input_on
            assert r.state.health is Health.OK
            assert r.state.remote == "held" and a.is_remote(r.sim)

    # None of that was a takeover. Once nobody holds the load, the panel is free.
    assert r.worker.takeovers() == 0
    assert not (await r.tool("bench_release", instruments=["load"])).is_error
    assert r.state.remote == "local" and not a.is_remote(r.sim)


async def _stop(r):
    """What the input reads after load_input_off, once bench_safe and everything the
    service shows agree with it."""
    result = await r.tool("load_input_off")
    assert not result.is_error, text(result)
    live = result.structured_content["outputs"]["INPUT"]
    assert live == r.live and r.state.off_verified == (live == "off")
    safe = await r.tool("bench_safe")
    assert safe.structured_content["all_off"] == (live == "off")
    assert safe.structured_content["units"]["load"]["outputs"] == {"INPUT": live}
    way = r.adapter.panel_stop
    standing = any(way in notice for notice in r.state.notices)
    assert standing == (way in text(result)) == (way in text(safe)) == (live != "off")
    return live


async def off_is_only_a_read_of_off(r):
    a = r.adapter
    assert await _stop(r) == "off"
    # The input is off throughout. Only the reply differs.
    for reply in (*a.not_off, *a.spoils):
        r.tap.answers[a.input] = [reply]
        assert await _stop(r) == "unknown", reply
    r.tap.answers[a.input] = [a.on_reply]
    assert await _stop(r) == "on"

    # A reply that a fault message ran into is asked for again, once.
    if a.spoiled:
        r.tap.answers[a.input] = [a.spoiled, a.off_reply]
        r.mark()
        result = await r.tool("load_input_off")
        assert result.structured_content["outputs"] == {"INPUT": "off"}
        assert r.sent.count(a.input) == 2 and r.sent.count(a.off) == 1

    # A load that is in local again after a second turn-off hasn't read off either.
    r.tap.answers[a.input] = [a.local_reply]
    r.mark()
    assert await _stop(r) == "unknown"
    once = [a.remote, a.off, a.input, a.remote, a.off, a.input, a.measure, a.local]
    assert r.sent == once * 2
    assert r.worker.takeovers() == 2  # one for each of the two stops


async def a_reading_that_another_reply_follows_is_unknown(r):
    a = r.adapter
    late = a.off_reply + a.on_reply
    if a.framed:  # both are lost then, and the stop says what's left to do
        for query in (a.input, a.measure):
            for reply in (late, a.off_reply * 2, a.on_reply + a.off_reply):
                r.tap.answers = {query: [reply]}
                for stop in ("load_input_off", "bench_safe"):
                    result = await r.tool(stop)
                    assert a.panel_stop in text(result), (query, reply)
                    assert r.live == "unknown" and not r.state.off_verified
                    safe = result.structured_content or {"all_off": False}
                    assert not safe["all_off"]
        r.tap.answers.clear()
        r.tap.say(a.on_reply)
        assert await _stop(r) == "off"
        return
    for query, reply, live in (
        (a.input, late, "unknown"),
        (a.input, a.off_reply * 2, "unknown"),
        (a.input, a.on_reply + a.off_reply, "unknown"),
        (a.measure, late, "unknown"),  # however late in the stop
        # A message that can't be a reply casts no doubt on one.
        *((a.input, a.off_reply + message, "off") for message in a.never_replies),
    ):
        r.tap.answers = {query: [reply]}
        assert await _stop(r) == live, (query, reply)
    # Nor does anything that came before the turn-off.
    r.tap.answers.clear()
    r.tap.say(a.on_reply)
    assert await _stop(r) == "off"
    await r.hold()
    r.tap.answers[a.input] = [late, None]
    result = await r.tool("load_input_off")
    assert result.structured_content["outputs"] == {"INPUT": "off"}
    # A stop that stays in remote sends nothing after its last query, so nothing
    # else would show what came with that query's reply.
    r.tap.answers = {a.measure: [late]}
    assert await _stop(r) == "unknown" and a.is_remote(r.sim)


async def input_off_works_while_the_user_has_the_panel_and_hands_it_back(r):
    a = r.adapter
    await r.hold()
    a.take_panel(r.sim)
    a.on_off(r.sim)
    with pytest.raises(ToolError, match=TREATED_AS_TAKEN_BACK):
        await r.write()
    r.mark()
    for stop in ("load_input_off", "bench_safe"):
        assert r.sim.input_on
        assert not (await r.tool(stop)).is_error
        assert r.live == "off" and not r.sim.input_on
        assert r.sent[-1] == a.local and not a.is_remote(r.sim)
        a.on_off(r.sim)
    # The stop didn't take the panel from the user for good, and found nothing new.
    assert r.worker.takeovers() == 1
    with pytest.raises(ToolError, match="bench_reclaim"):
        await r.write()


async def a_stop_that_finds_a_takeover_reports_it_and_still_turns_off(r):
    a = r.adapter
    for stop in ("load_input_off", "bench_safe"):
        await r.hold()
        await r.arm()
        a.take_panel(r.sim)
        a.on_off(r.sim)
        takeovers = r.worker.takeovers()
        r.mark()
        result = await r.tool(stop)
        assert r.sent == [a.input, a.remote, a.off, a.input, a.measure, a.local]
        await r.found_taken_back(result, takeovers)

    # Reporting it saves the leases and writes the journal, which can wait on the
    # disk. By then the input has been turned off and read.
    await r.hold()
    a.take_panel(r.sim)
    a.on_off(r.sim)
    saved = []
    take_back, event = r.app.leases.take_back, r.app.journal.event

    def slow_save(*args):
        saved.append(("leases", list(r.sent), r.sim.input_on))
        return take_back(*args)

    def slow_event(kind, *args, **kwargs):
        if kind == "taken_back":
            saved.append(("journal", list(r.sent), r.sim.input_on))
        return event(kind, *args, **kwargs)

    r.mark()
    with (
        patch.object(r.app.leases, "take_back", slow_save),
        patch.object(r.app.journal, "event", slow_event),
    ):
        assert not (await r.tool("load_input_off")).is_error
    turned_off = [a.input, a.remote, a.off, a.input, a.measure, a.local]
    assert saved == [("leases", turned_off, False), ("journal", turned_off, False)]

    # A stop that fails partway still reports it.
    assert not (await r.tool("bench_reclaim", instruments=["load"])).is_error
    for fails_after, failure in (
        (a.remote, lambda sim: setattr(sim, "gone", True)),
        (a.off, a.lose_reply),
    ):
        await r.hold()
        a.take_panel(r.sim)
        takeovers = r.worker.takeovers()
        r.tap.after[fails_after] = failure
        result = await r.tool("load_input_off")
        assert result.is_error == r.sim.gone, text(result)
        assert r.live == ("unknown" if r.sim.gone else "off")
        assert not r.sim.gone or "bench_safe" in text(result)
        assert r.worker.takeovers() == takeovers + 1
        r.sim.gone = False
        assert (await r.tool("bench_safe")).structured_content["all_off"]
        assert not (await r.tool("bench_reclaim", instruments=["load"])).is_error


async def a_takeover_during_a_stop_is_reported_and_the_input_is_turned_off_again(r):
    a = r.adapter

    def take(sim):
        a.take_panel(sim)
        a.on_off(sim)

    again = [a.off, a.input, a.remote, a.off, a.input, a.measure, a.local]
    for stop in ("load_input_off", "bench_safe"):
        # Right after the first question about a load in remote, and right after
        # remote was taken of one that wasn't.
        for held, first in ((True, a.input), (False, a.remote)):
            if held:
                await r.hold()
            else:
                await r.reserve()
            await r.arm()
            assert r.state.remote == ("held" if held else "local")
            takeovers = r.worker.takeovers()
            r.tap.after[first] = take
            r.mark()
            result = await r.tool(stop)
            assert r.sent == [first, *again]
            await r.found_taken_back(result, takeovers)


async def every_stop_goes_past_leases_and_quarantine(r):
    a = r.adapter
    await r.reserve(r.other)
    for stop in ("load_input_off", "bench_safe"):
        a.on_off(r.sim)
        r.mark()
        result = await r.tool(stop)
        assert not result.is_error and not r.sim.input_on, text(result)
        assert r.live == "off"
        assert r.sent == [a.remote, a.off, a.input, a.measure, a.local]

        a.on_off(r.sim)
        await r.quarantine()
        r.mark()
        result = await r.tool(stop, r.other)
        assert not result.is_error and not r.sim.input_on, text(result)
        assert r.sent == [a.identify, a.remote, a.off, a.input, a.measure, a.local]
        assert r.live == "off" and r.state.health is Health.OK
        # The clear before them sends nothing, so only the audit log shows it.
        records = r.app.journal.recent_audit(50)
        audited = [record["command"] for record in records if "command" in record]
        assert audited[-1 - len(r.sent) :] == [a.clear, *r.sent]

    # A fault message in front of the identity's reply doesn't hold the stop up.
    if a.spoiled:
        a.on_off(r.sim)
        await r.quarantine()
        r.tap.answers[a.identify] = [a.spoiled, None]
        r.mark()
        safe = await r.tool("bench_safe")
        assert safe.structured_content["all_off"] and not r.sim.input_on
        twice = [a.identify, a.identify]
        assert r.sent == [*twice, a.remote, a.off, a.input, a.measure, a.local]

    # One set aside while its session held it in remote is asked first here too. It
    # goes back to its panel, since nothing vouches for the hold any more.
    assert not (await r.tool("bench_release", r.other, instruments=["load"])).is_error
    await r.hold()
    await r.quarantine()
    r.mark()
    safe = await r.tool("bench_safe")
    assert safe.structured_content["all_off"] and r.state.health is Health.OK
    first = [a.identify, a.input]
    assert r.sent == [*first, a.off, a.input, a.measure, a.local]
    assert r.worker.takeovers() == 0


async def a_stop_that_cannot_be_confirmed_reads_unknown_with_the_panel_way(r):
    a = r.adapter
    a.on_off(r.sim)
    # The stop reaches the load, but no reply comes back.
    r.tap.answers[a.input] = [b""]
    r.mark()
    result = await r.tool("load_input_off")
    assert result.is_error and a.off in r.sent
    assert "bench_safe" in text(result) and a.panel_stop in text(result)
    assert r.live == "unknown" and not r.state.off_verified
    assert any(a.panel_stop in n for n in r.state.notices)
    safe = (await r.tool("bench_safe")).structured_content
    assert not safe["all_off"]
    assert safe["units"]["load"]["outputs"] == {"INPUT": "unknown"}
    assert any(a.panel_stop in n for n in safe["units"]["load"]["notes"])

    # Once a stop is confirmed, the standing notice goes.
    r.tap.answers.clear()
    assert (await r.tool("bench_safe")).structured_content["all_off"]
    assert not any(a.panel_stop in n for n in r.state.notices)

    # Another model of the family may have another panel. None of its reads is
    # verified, but a stop still goes out.
    r.sim.gone = True
    with pytest.raises(TransportError):
        await r.read()
    r.sim.gone = False
    a.other_model(r.sim)
    r.mark()
    result = await r.tool("load_input_off")
    if a.other_reads:
        assert result.structured_content["outputs"] == {"INPUT": "off"}
        assert r.sent == [a.identify, a.remote, a.off, a.input, a.measure, a.local]
        return
    assert result.structured_content["outputs"] == {"INPUT": "unknown"}
    assert r.sent == [a.identify, a.remote, a.off, a.local]
    assert a.other_stop in text(result) and a.panel_stop not in text(result)


async def outputs_not_off_names_on_and_unknown_inputs(r):
    a = r.adapter
    assert await r.read() == []
    a.on_off(r.sim)
    assert await r.read() == ["INPUT reads on"]
    r.tap.answers[a.input] = [a.not_off[0]]
    assert await r.read() == ["INPUT reads unknown (not read off)"]


async def a_restart_waits_only_for_beamfinds_own_input(r):
    """A load has no live change of an input that the user turned on."""

    async def press():
        r.turn_on()

    async def stop():
        assert not (await r.tool("load_input_off")).is_error
        assert not (await r.tool("bench_release", instruments=["load"])).is_error

    r.adapter.set_source(r.sim, 5, 0.2)
    await waits_only_for_beamfinds_own(
        r.app, "INPUT", press=press, turn_on=r.input_on, stop=stop
    )


async def a_restart_is_a_reconnect_and_explains_one_find_in_local(r):
    a = r.adapter
    await r.hold()
    # Between calls. The next call meets the startup lines, takes a new connection
    # and goes on. The load was found in local for a known reason: no takeover.
    generation = r.state.generation
    a.restart(r.sim)
    if a.starts_unseen:  # so it's the user's, until they say otherwise
        r.mark()
        with pytest.raises(ToolError, match="bench_reclaim"):
            await r.write()
        assert r.sent == [a.input] and r.worker.takeovers() == 1
        assert not (await r.tool("bench_reclaim", instruments=["load"])).is_error
        await r.write()
        r.tap.after[a.input] = a.switch_off
        with pytest.raises(TransportError):
            await r.read()
        assert r.live == "unknown" and not r.sim.input_on
        return
    began = r.clock.monotonic()
    r.mark()
    await r.write()
    assert r.sent == [a.identify, a.remote, a.input, a.setting_wire]
    assert r.tap.times[0] - began > 1.5
    assert r.state.generation > generation and r.state.health is Health.OK
    assert r.worker.takeovers() == 0

    # A read the restart cuts short gives no reading, though the input is off.
    r.tap.after[a.input] = a.restart
    with pytest.raises(DeviceGone):
        await r.read()
    assert r.live == "unknown" and not r.sim.input_on

    # Seen before the first write on a new connection, and dealt with, a restart
    # doesn't explain the next find in local, on a later cable.
    await r.unplug()
    a.restart(r.sim)
    await r.hold()
    assert r.worker.takeovers() == 0
    a.take_panel(r.sim)
    await r.unplug()
    with pytest.raises(ToolError, match="bench_reclaim"):
        await r.write()
    assert r.worker.takeovers() == 1 and not a.is_remote(r.sim)


async def a_stop_finishes_over_a_restart(r):
    a = r.adapter
    finish = [a.identify, a.remote, a.off, a.input, a.measure, a.local]
    # After any of its commands, on either route, whether or not the load was held in
    # remote.
    held = [("held", command) for command in (a.input, a.off, a.measure)]
    local = [("local", command) for command in (a.remote, a.off, a.input, a.measure)]
    for route in ("load_input_off", "bench_safe"):
        for remote, command in (*held, *local):
            case = route, remote, command
            if remote == "held":
                await r.hold()
            elif a.starts_unseen and r.state.remote == "held":
                await r.tool("bench_release", instruments=["load"])
            assert r.state.remote == remote, case
            generation = r.state.generation
            r.tap.after[command] = a.restart
            r.mark()
            result = await r.tool(route)
            assert not result.is_error, (case, text(result))
            again = r.sent.index(a.identify)
            if a.starts_unseen:  # a lost answer to the stop, which goes on the same
                assert r.live == "off" and not r.sim.input_on, case
                after = [c for c in r.sent[again + 1 :] if c != a.local]
                assert after[-4:] == finish[1:5], case
                await r.tool("bench_reclaim", instruments=["load"])
                continue
            assert r.live == "off" and not a.is_remote(r.sim), case
            assert r.sent[again:] == finish, case
            quiet = r.tap.times[again] - r.tap.times[again - 1]
            assert quiet > 1.5 and r.state.generation > generation, case


async def bench_safe_meets_a_restart_on_a_set_aside_load(r):
    a = r.adapter
    finish = [a.identify, a.remote, a.off, a.input, a.measure, a.local]
    # Before it, with the load still sending its startup lines.
    await r.quarantine()
    a.restart(r.sim)
    r.mark()
    safe = await r.tool("bench_safe")
    assert safe.structured_content["all_off"] and r.state.health is Health.OK
    assert r.sent == finish

    # In the middle of it, on a connection it opened itself, which it can't replace.
    # It says so, with the panel's way, and the next stop finishes.
    await r.quarantine()
    r.tap.after[a.off] = a.restart
    r.mark()
    safe = (await r.tool("bench_safe")).structured_content
    assert r.sent[:3] == finish[:3]
    assert set(r.sent[3:]) <= ({a.identify} if a.starts_unseen else set())
    assert not safe["all_off"] and r.live == "unknown"
    report = safe["units"]["load"]
    assert report["outputs"] == {"INPUT": "unknown"}
    assert any(a.panel_stop in note for note in report["notes"])
    assert (await r.tool("bench_safe")).structured_content["all_off"]


async def status_of_a_load_handed_back_enters_remote_and_hands_back(r):
    a = r.adapter
    r.mark()
    result = await r.tool("load_status")
    assert not result.is_error, text(result)
    data = result.structured_content
    assert data["model"] == data["row"]["idn_model"] == r.sim.model
    assert data["serial"] == "1234567" and data["firmware"] == r.sim.firmware
    assert data["input"] == r.live == "off" and data["input_reason"] is None
    assert data["mode"] == "cc" and data["test_program"] == "normal"
    assert data["setpoints"] == r.adapter.numbers.setpoints
    assert data["readings"] == {"volts": 0, "amps": 0, "watts": 0}
    assert data["trip_flags"] == dict.fromkeys(a.flags, False)
    assert data["short"] == data["remote_sense"] == "off"
    assert data["levels"] == r.adapter.numbers.levels
    assert data["limits"] == r.driver.limit_lines()[0]
    assert any(
        f"last read {r.adapter.numbers.levels['amps']} A, above the 2 A bench limit. The next load_input_on sets it."
        " INPUT has to be off for this. If it isn't yours, ask the user first." in n
        for n in data["notices"]
    )
    queries = [
        a.mode,
        *a.setpoints.values(),
        *a.asks_levels,
        a.measure,
        a.short,
        a.sense,
        a.program,
    ]
    assert r.sent[:2] == [a.remote, a.input] and r.sent[-1] == a.local
    assert sorted(r.sent[2:-1]) == sorted(queries)
    assert not a.is_remote(r.sim)
    # A queued stop needn't wait for the rest of the readings.
    r.mark()
    with patch.object(r.worker, "_turn_off_waiting", lambda: a.input in r.sent):
        interrupted = await r.tool("load_status")
    assert interrupted.is_error and "turn-off" in text(interrupted)
    assert "try again" in text(interrupted)
    assert r.sent == [a.remote, a.input, a.local] and not a.is_remote(r.sim)
    # Under a hold the takeover check itself reads the input.
    await r.hold()
    r.mark()
    assert not (await r.tool("load_status")).is_error
    assert r.sent[0] == a.input and sorted(r.sent[1:]) == sorted(queries)
    assert a.is_remote(r.sim)


async def status_while_the_user_has_the_panel_reads_unknown_without_taking_remote(
    r, tool="load_status"
):
    a = r.adapter
    await r.hold()
    a.take_panel(r.sim)
    for sent in ([a.input], [], [a.identify]):
        if sent == [a.identify]:
            r.sim.gone = True
            with pytest.raises(TransportError):
                await r.submit(r.driver.read_identity, writes=False)
            r.sim.gone = False
        r.mark()
        result = await r.tool(tool)
        assert not result.is_error, text(result)
        data = result.structured_content
        assert r.live == "unknown"
        if tool == "load_status":
            assert data["input"] == "unknown" and data["mode"] is None
            assert all(x is None for x in data["setpoints"].values())
            assert all(x is None for x in data["levels"].values())
            assert all(x is None for x in data["trip_flags"].values())
            assert data["short"] == data["remote_sense"] == "unknown"
            why = data["input_reason"]
        else:
            assert data["arguments"] is None
            [why] = data["blocked"]
        assert all(word in why for word in ("panel", "bench_reclaim", "bench_safe"))
        assert r.sent == sent and not a.is_remote(r.sim)


async def status_reports_unknown_for_what_it_could_not_read(r):
    a = r.adapter
    assert not (await r.tool("load_status")).is_error
    r.tap.answers.update(
        {
            a.input: [a.not_off[0]],
            a.mode: [a.local_reply],
            a.setpoints["cv"]: [a.spoiled or a.refused],
            a.levels["amps"]: [a.not_off[-2]],
            a.sense: [a.local_reply],
            a.short: [a.not_off[0]],
            a.program: [a.local_reply],
            a.measure: [a.local_reply],
        }
    )
    r.mark()
    result = await r.tool("load_status")
    assert not result.is_error, text(result)
    data = result.structured_content
    assert data["input"] == r.live == "unknown" and data["input_reason"]
    assert data["mode"] is data["test_program"] is None
    assert data["setpoints"] == r.adapter.numbers.setpoints | {"cv": None}
    assert r.sent.count(a.setpoints["cv"]) == (2 if a.spoiled else 1)
    assert data["short"] == data["remote_sense"] == "unknown"
    assert data["levels"] == r.adapter.numbers.levels | {"amps": None}
    assert all(value is None for value in data["readings"].values())
    assert all(value is None for value in data["trip_flags"].values())
    r.tap.answers.clear()
    # The input read off just before the user unlocked the panel.
    r.tap.after[a.input] = a.take_panel
    r.mark()
    data = (await r.tool("load_status")).structured_content
    snapshot = (await r.status())["snapshot"]["channels"]["INPUT"]
    assert data["input"] == snapshot["live"] == "unknown"
    assert data["input_reason"] == snapshot["input_reason"]
    assert "panel" in data["input_reason"] and r.worker.takeovers() == 0
    assert r.sent.count(a.input) == r.sent.count(a.mode) == 1
    if not a.framed:
        r.tap.answers[a.input] = [a.off_reply + a.on_reply]
        status = (await r.tool("load_status")).structured_content
        assert status["input"] == r.live == "unknown"
    r.tap.answers.clear()
    a.lose_reply(r.sim)
    assert (await r.tool("load_status")).is_error and r.live == "unknown"


async def an_input_found_on_is_reported_as_not_beamfinds(r):
    a = r.adapter
    r.turn_on()
    result = await r.tool("load_status")
    assert not result.is_error, text(result)
    assert result.structured_content["input"] == "on"
    assert any(
        "Beamfind didn't turn it on" in n for n in result.structured_content["notices"]
    )
    assert any("Beamfind didn't turn it on" in n for n in r.state.notices)
    a.on_off(r.sim)
    r.tap.answers[a.measure] = [a.trip_reply]
    r.tap.answers[a.levels["amps"]] = [a.zero_level]
    status = (await r.tool("load_status")).structured_content
    assert status["levels"]["amps"] == 0
    flag, high = a.trip
    assert status["trip_flags"] == dict.fromkeys(a.flags, False) | {flag: True}
    assert status["readings"] == {"volts": 5, "amps": 0.1, "watts": 0.5}
    assert not any("Beamfind didn't turn it on" in n for n in status["notices"])
    for notices in (status["notices"], r.state.notices):
        assert any(f"last reported {high} ({flag.upper()})" in n for n in notices)
        assert any(
            "load's current shutoff last read 0 A. Protection may be disabled." in n
            for n in notices
        )
    r.tap.answers[a.measure] = [a.clear_reply]
    r.tap.answers[a.levels["amps"]] = [a.low_level]
    assert not (await r.tool("load_input_off")).is_error
    assert not any(flag.upper() in n for n in r.state.notices)
    status = (await r.tool("load_status")).structured_content
    assert not any("may be disabled" in n for n in status["notices"])


async def configure_off_writes_the_mode_before_the_setpoint_and_reads_both_back(r):
    a = r.adapter
    await r.reserve()
    (least, most), watts = a.numbers.ohms, a.numbers.watts
    for mode, value in (("cv", 30), ("cr", least), ("cp", watts), ("cc", 2)):
        first = [] if a.is_remote(r.sim) else [a.remote]
        r.mark()
        result = await r.tool("load_configure", mode=mode, setpoint=value)
        assert not result.is_error, text(result)
        # Where its shutoff settings cap the others, they're read before those.
        caps = [*a.asks_levels] if r.driver.limits_first and mode != "cr" else []
        changes = [a.select[mode], a.mode, a.set_value[mode], a.setpoints[mode]]
        assert r.sent == [*first, a.input, *caps, *changes]
        assert result.structured_content["mode"] == mode
        assert result.structured_content["setpoint"] == value
        assert not r.sim.input_on and r.live == "off"

    r.mark()
    assert not (await r.tool("load_configure", mode="cr")).is_error
    assert r.sent == [a.input, a.select["cr"], a.mode]
    r.mark()
    result = await r.tool("load_configure", setpoint=str(least))
    assert not result.is_error, text(result)
    assert r.sent == [a.input, a.mode, a.set_value["cr"], a.setpoints["cr"]]

    # A different read-back is never success, even if the load stayed silent.
    advice = (
        "The change was not applied. SHORT is on. Have the session that holds the load"
        " release it with bench_release, then turn SHORT off at the panel."
    )
    r.tap.answers[a.set_value["cr"]] = [a.ignored]
    r.tap.answers[a.short] = [a.on_reply]
    assert not (await r.tool("load_configure", setpoint=most)).is_error
    refused = await r.tool("load_configure", setpoint=least)
    assert refused.is_error
    assert str(most) in text(refused) and str(least) in text(refused)
    assert advice in text(refused)
    r.tap.answers.clear()

    assert not (await r.tool("load_configure", mode="cv")).is_error
    assert not (await r.tool("bench_release", instruments=["load"])).is_error
    if not a.short_keeps_mode:
        return
    a.switch_short(r.sim)
    r.mark()
    refused = await r.tool("load_configure", mode="cc", setpoint=2)
    assert refused.is_error
    assert f"The load's mode now reads cv. {advice}" in text(refused)
    assert r.sent[:5] == [a.remote, a.input, a.select["cc"], a.mode, a.short]
    assert a.set_value["cc"] not in r.sent


async def configure_refuses_a_setpoint_past_the_bench_limits(r):
    a, its = r.adapter, r.adapter.numbers
    for mode, value, allowed in (
        ("cc", 2.001, "2 A"),
        ("cv", 30.001, "30 V"),
        ("cp", its.watts + 0.001, f"{its.watts} W"),
        ("cr", its.past_ohms[0], str(its.ohms[0])),
        ("cr", its.past_ohms[1], str(its.ohms[1])),
        ("cc", "0.0001", "0.001"),
        ("cr", its.off_an_ohms_step, its.ohms_step),
        ("cc", "1e-1", "decimal"),
        ("cc", "1 A", "decimal"),
        ("cc", "0.1000000000000000001", "0.001"),
    ):
        r.mark()
        refused = await r.tool("load_configure", mode=mode, setpoint=value)
        assert (
            refused.is_error
            and str(value) in text(refused)
            and allowed in text(refused)
        ), text(refused)
        assert set(r.sent) <= {a.remote, a.local, a.input}
    for args in ({}, {"mode": "dyn"}, {"setpoint": True}, {"amps": 1, "mode": "cv"}):
        r.mark()
        assert (await r.tool("load_configure", **args)).is_error
        assert r.sent == []
    await r.reserve()  # No hand-back read after a refusal.
    r.tap.answers[a.mode] = [a.local_reply]
    caps = [*a.asks_levels] if r.driver.limits_first else []
    for args, expected in (
        ({"setpoint": 1}, [a.remote, a.input, a.mode]),
        ({"mode": "cv", "setpoint": 1}, [a.input, *caps, a.select["cv"], a.mode]),
    ):
        r.mark()
        refused = await r.tool("load_configure", **args)
        assert refused.is_error and r.sent == expected
        assert "mode" in text(refused) and "load_status" in text(refused)
        if "mode" not in args:
            assert "give mode as well" in text(refused)
        if a.reads_in_local:
            continue  # an unread mode says nothing of the input
        assert r.live == "unknown" and r.worker.takeovers() == 0
        reason = r.state.snapshot["channels"]["INPUT"]["input_reason"]
        assert "panel" in reason and reason in text(refused)
    for reply, way in ((a.on_reply, "load_input_off"), (a.not_off[0], "load_status")):
        r.tap.answers[a.input] = [reply]
        r.mark()
        refused = await r.tool("load_configure", mode="cc", setpoint=2)
        assert refused.is_error and way in text(refused)
        assert a.input in r.sent and set(r.sent) <= {a.remote, a.input, a.local}


async def an_err_after_a_set_is_reported_and_nothing_is_assumed(r):
    a = r.adapter
    await r.reserve()
    # Even an unchanged setting that already reads as requested is a refusal.
    for command, readback, setting in (
        (a.select["cc"], a.mode, "mode"),
        (a.set_value["cc"], a.setpoints["cc"], "setting"),
    ):
        assert not (await r.tool("load_configure", mode="cc", setpoint=2)).is_error
        r.tap.answers[command] = [a.refused]
        r.mark()
        refused = await r.tool("load_configure", mode="cc", setpoint=2)
        assert (
            refused.is_error
            and f"{a.error} after the {setting}" in text(refused)
            and "load_status" in text(refused)
        )
        assert r.sent[0] == a.input and r.sent[-2:] == [command, readback]
        assert r.sent.count(command) == 1 and not r.sim.input_on
        r.tap.answers.clear()
    # An extra line after the input check could be the real input reply.
    mode_sent = [a.input, a.select["cc"], a.mode]
    for command, reply, value, sent, reason in (
        (a.select["cc"], a.on_reply, 2, mode_sent, "load_status"),
        (a.input, a.off_reply + a.on_reply, 2.001, [a.input], "2 A"),
        (a.input, a.off_reply + a.on_reply, 2, [a.input], "An unexpected reply"),
    ):
        if a.framed:  # it's lost, as below
            break
        r.mark()
        r.tap.answers[command] = [reply]
        uncertain = await r.tool("load_configure", mode="cc", setpoint=value)
        assert uncertain.is_error and reason in text(uncertain)
        assert r.sent == sent and r.live == "unknown"
        r.tap.answers.clear()
    r.mark()
    r.tap.after[a.set_value["cc"]] = a.lose_reply
    failed = await r.tool("load_configure", setpoint=2)
    assert failed.is_error and r.sent.count(a.set_value["cc"]) == 1
    assert r.live == "unknown"


async def a_first_write_to_a_switched_off_load_leaves_no_hold(r):
    a = r.adapter
    await r.reserve()
    assert r.state.identity is not None and r.state.remote == "local"
    a.switch_off(r.sim)
    failed = await r.tool("load_configure", mode="cv")
    assert failed.is_error and SWITCHED_OFF in text(failed)
    assert r.state.remote == "unknown"
    a.switch_on(r.sim)
    r.clock.sleep(5)
    retried = await r.tool("load_configure", mode="cv")
    assert not retried.is_error, text(retried)
    assert retried.structured_content["mode"] == "cv" and r.worker.takeovers() == 0


async def status_of_a_switched_off_load_says_it_isnt_answering(r):
    a = r.adapter
    assert r.state.identity is not None and r.live == "off"
    a.switch_off(r.sim)
    failed = await r.tool("load_status")
    assert failed.is_error and SWITCHED_OFF in text(failed)
    assert r.live == "unknown"
    await r.is_absent()
    a.switch_on(r.sim)
    r.clock.sleep(5)
    retried = await r.tool("load_status")
    assert not retried.is_error, text(retried)
    assert retried.structured_content["input"] == r.live == "off"


async def a_load_that_is_switched_off_reads_absent_and_works_once_it_is_on(r):
    # Its USB port runs on the computer's power, so it opens and nothing answers.
    a = r.adapter
    assert r.sent == [a.identify]
    await r.is_absent()

    # Each call tries again, and nothing is written.
    r.mark()
    with pytest.raises(TransportError):
        await r.write()
    result = await r.tool("load_input_off")
    assert result.is_error and NOT_ANSWERING in text(result)
    assert "bench_safe" in text(result) and a.panel_stop in text(result)
    assert set(r.sent) == {a.identify}
    await r.is_absent()

    # Once it is on, a turn-off and a write just work, even while it is starting.
    for seconds in (0, 5):
        a.switch_on(r.sim)
        r.clock.sleep(seconds)
        if seconds:
            r.turn_on()
        r.mark()
        assert not (await r.tool("load_input_off")).is_error
        assert r.sent == [a.identify, a.remote, a.off, a.input, a.measure, a.local]
        assert r.live == "off" and not r.sim.input_on
        await r.write()
        assert not (await r.tool("bench_release", instruments=["load"])).is_error
        a.switch_off(r.sim)
        with pytest.raises(TransportError):
            await r.read()
        await r.is_absent()

    # bench_safe can't reach it either, and says so. Once it is on, the next call works,
    # with no second bench_safe.
    r.mark()
    await r.bench_safe_fails()
    assert set(r.sent) == {a.identify}
    await r.is_absent()
    a.switch_on(r.sim)
    r.clock.sleep(5)
    r.turn_on()
    status = await r.tool("load_status")
    assert not status.is_error, text(status)
    assert status.structured_content["input"] == "on"
    assert (await r.tool("bench_safe")).structured_content["all_off"]
    assert not r.sim.input_on
    await r.write()


async def a_held_load_switched_off_is_absent_until_it_answers(r):
    a = r.adapter
    # The next call finds it silent, asks who it is once, and writes nothing.
    for lose in (r.read, r.write):
        await r.hold()
        await r.arm()
        generation = r.state.generation
        a.switch_off(r.sim)
        r.mark()
        with pytest.raises(TransportError) as lost:
            await lose()
        assert SWITCHED_OFF in str(lost.value)
        assert r.sent == [a.input, a.identify]
        await r.is_absent()
        result = await r.tool("load_input_off")
        assert result.is_error and NOT_ANSWERING in text(result)

        # Back on, it is in local. Beamfind can't tell that from a takeover.
        a.switch_on(r.sim)
        r.clock.sleep(5)
        assert await r.read() == ["INPUT reads unknown (not read off)"]
        assert r.state.generation > generation and r.state.health is Health.OK
        assert r.app.arming.active(r.session.token) is None
        assert not (await r.tool("bench_reclaim", instruments=["load"])).is_error


async def a_silent_load_still_drawing_can_be_turned_off_once_it_answers(r):
    a = r.adapter
    query = {"instrument": "load", "command": a.query}
    for tool, arguments, asked, says in (
        ("load_status", {}, [a.input], SWITCHED_OFF),
        ("command_query", query, [a.input, a.query], NOT_ANSWERING),  # it read on
    ):
        await r.hold()
        await r.arm()
        r.turn_on()
        r.tap.answers = {asked[-1]: [b"", None], a.identify: [b"", None]}
        r.mark()
        failed = await r.tool(tool, **arguments)
        assert failed.is_error and says in text(failed), tool
        assert r.sent == [*asked, a.identify] and r.sim.input_on, tool
        await r.is_absent()
        # It answers again, and an ordinary turn-off is enough.
        assert not (await r.tool("load_input_off")).is_error
        assert r.live == "off" and not r.sim.input_on
        assert r.state.health is Health.OK
        assert r.app.arming.active(r.session.token) is None


async def a_stop_reaches_a_load_that_stopped_answering(r):
    a = r.adapter
    # Silent for two queries: it goes on to its emergency route by itself.
    for stop in ("load_input_off", "bench_safe"):
        await r.hold()
        r.turn_on()
        r.tap.answers = {a.input: [b"", None], a.identify: [b"", None]}
        assert not (await r.tool(stop)).is_error
        assert r.live == "off" and not r.sim.input_on
    assert not r.sim.input_on
    # Switched off: it says what it couldn't do, and works once the load answers.
    await r.hold()
    a.switch_off(r.sim)
    await r.bench_safe_fails()
    a.switch_on(r.sim)
    r.clock.sleep(5)
    assert (await r.tool("bench_safe")).structured_content["all_off"]


async def a_load_that_loses_a_reply_but_says_who_it_is_is_set_aside(r):
    a = r.adapter

    # So is one that won't go quiet, which is asked nothing.
    def chatter(sim):
        now = r.clock.monotonic()
        for step in range(1, 120):
            r.tap.say(b".", now + step * 0.030)

    for answer in (*a.spoils, None, *a.odd, "chatter"):
        if answer == "chatter":
            r.tap.after[a.query] = chatter
        else:
            r.tap.answers = {a.identify: [answer]}
        a.lose_reply(r.sim)
        r.mark()
        # Even a question about something else leaves the input unknown.
        assert (await r.direct(a.query)).is_error
        asked = [a.query] if answer == "chatter" else [a.query, a.identify]
        assert r.sent == asked and r.state.health is Health.QUARANTINED, answer
        assert r.live == "unknown" and not r.state.off_verified, answer
        r.tap.answers.clear()
        stop = "bench_safe" if answer == "chatter" else "load_input_off"
        assert not (await r.tool(stop)).is_error
        assert r.live == "off" and r.state.health is Health.OK, answer


async def a_waiting_stop_isnt_kept_waiting_for_the_identity(r):
    a = r.adapter
    await r.hold()
    r.turn_on()
    a.lose_reply(r.sim)
    r.mark()
    waiting = patch.object(r.worker, "_turn_off_waiting", lambda: a.input in r.sent)
    with waiting, pytest.raises(TransportError):
        await r.read()
    assert r.sent == [a.input]
    assert (await r.tool("bench_safe")).structured_content["all_off"]
    stop = [a.identify, a.input, a.off, a.input, a.measure, a.local]
    assert r.sent[1:] == stop and not r.sim.input_on


async def a_load_that_restarts_when_asked_who_it_is_is_no_takeover(r):
    a = r.adapter
    await r.hold()
    a.lose_reply(r.sim)
    r.tap.after[a.identify] = a.restart
    with pytest.raises(TransportError):
        await r.read()
    assert r.state.health is Health.ABSENT
    if a.starts_unseen:
        with pytest.raises(ToolError, match="bench_reclaim"):
            await r.write()
        return
    await r.write()
    assert r.worker.takeovers() == 0 and a.is_remote(r.sim)


async def limits_lower_while_the_user_has_the_panel_names_bench_reclaim(
    r, *, recorded=False, raise_limits=False
):
    tool = "load_limits_raise" if raise_limits else "load_limits_lower"
    args = (
        await _raise_args(r, amps=3)
        if raise_limits
        else {"limits": {"INPUT": {"amps": 1}}}
    )
    await r.hold()
    r.adapter.take_panel(r.sim)
    r.turn_on()
    if recorded:
        assert (await r.tool("load_status")).structured_content["input"] == "unknown"
    r.mark()
    with patch.object(
        r.app.bench_file, "prepare", wraps=r.app.bench_file.prepare
    ) as prepare:
        result = await r.tool(tool, **args)
    assert result.is_error and "bench_reclaim" in text(result), text(result)
    assert "load_input_off" not in text(result)
    assert r.sent == ([] if recorded else [r.adapter.input])
    assert r.sim.input_on and not r.adapter.is_remote(r.sim)
    prepare.assert_not_called()
    assert not r.app.journal.operations()


async def nothing_goes_on_with_a_limit_above_its_rating(r):
    """The refusal has the call that puts it right. Whatever else there is still works."""
    asked = {"mode": "cc", "setpoint": 0.1}
    call = asked | {"max_volts": 5.5, "max_amps": 0.11, "timer_s": 60, "notes": ["-"]}
    refused = text(await r.tool("load_input_on", **call))
    [blocked] = (await r.preview(**asked))["blocked"]
    assert (
        "limit of 5000 A is above" in refused and "limit of 5000 A is above" in blocked
    )
    assert not r.sim.input_on
    for tool, given in (("load_configure", asked), ("load_input_off", {})):
        assert not (await r.tool(tool, **given)).is_error
    way = blocked.partition("load_limits_lower with ")[2]
    lower, _ = json.JSONDecoder().raw_decode(way)
    assert not (await r.tool("load_limits_lower", **lower)).is_error
    await r.input_on()


async def limits_lower_tightens_publishes_and_ends_the_loads_grants(r):
    a = r.adapter
    path = r.app.bench_file.path
    original = path.read_bytes()
    before = r.driver.unit.limits
    await r.arm()  # Even this grant, inside the new limits, must end.
    r.mark()
    for fields, reason in (
        ({"volts": 31}, "load_limits_raise"),
        ({"amps": "none"}, "load_limits_raise"),
        ({"watts": 30, "amps": 3}, "split"),
        ({"watts": 30, "volts": 30}, "unchanged"),
        ({"amps": 2}, "unchanged"),
        ({}, "unchanged"),
        ({"watts": 0}, "above 0"),
        ({"volts": -1}, "above 0"),
        ({"watts": r.driver.row.watts + 1}, "rating"),
        ({"ohms": 1}, "unknown"),
    ):
        refused = await r.tool("load_limits_lower", limits={"INPUT": fields})
        assert refused.is_error and reason in text(refused), text(refused)
    assert not r.sent and not r.app.journal.operations()
    assert path.read_bytes() == original and r.app.arming.active(r.session.token)

    changes = {"watts": 30}
    after = {"INPUT": before["INPUT"] | changes}
    store = r.app.arming
    with patch.object(store, "revoke_unit", wraps=store.revoke_unit) as revoke:
        result = await r.tool("load_limits_lower", limits={"INPUT": changes})
    assert not result.is_error, text(result)
    # Then the load's own shutoff follows.
    assert r.sent[:3] == [a.remote, a.input, a.local] and not r.sim.input_on
    revoke.assert_called_once_with("load", reason="limits lowered")
    assert store.active(r.session.token) is None
    assert path.read_bytes() == original.replace(b'watts = "none"', b"watts = 30.0")
    assert (
        load_bench(path).units["load"].limits
        == r.app.config.units["load"].limits
        == after
    )
    assert r.driver.policy("INPUT") == after["INPUT"]
    assert r.app.limits_revision["load"] == 1
    data = result.structured_content
    assert data["before"] == before and data["after"] == after
    assert data["change"] == (
        f"load INPUT up to 30 V, 2 A and {r.adapter.numbers.watts} W"
        f" (the {r.driver.row.idn_model}'s rating)"
        " → up to 30 V, 2 A and 30 W"
    )
    [op] = r.app.journal.operations()
    assert (op["effect"], op["route"], op["status"]) == ("CONFIGURE", "none", "done")
    assert op["op_id"] == data["op_id"] and op["outcome_detail"]["file"] == "written"
    assert op["detail"]["sha256_before"] == sha256(original).hexdigest()
    assert op["detail"]["sha256_after"] == sha256(path.read_bytes()).hexdigest()

    # A failure after publication still leaves the new limits in force.
    await r.arm()
    with patch.object(r.app, "_write_limits_record", side_effect=OSError("disk full")):
        failed = await r.tool("load_limits_lower", limits={"INPUT": {"amps": 1.5}})
    assert failed.is_error and "disk full" in text(failed)
    assert "INPUT up to 30 V, 1.5 A and 30 W" in text(failed)
    assert r.driver.policy("INPUT")["amps"] == 1.5
    assert store.active(r.session.token) is None
    op = r.app.journal.operations()[-1]
    assert op["status"] == "unknown" and op["outcome_detail"]["file"] == "renamed"


async def limits_lower_refuses_while_on_with_a_level_above_the_new_limits(r):
    a = r.adapter
    path = r.app.bench_file.path
    original = path.read_bytes()
    await r.arm()
    assert r.live == "off"
    r.turn_on()
    # Each level with a limit that has a number matters, the one that the call leaves alone
    # too.
    safe = {query: [a.low_level] for query in a.levels.values()}
    limits = {"INPUT": {"amps": 1}}
    for quantity, query in [*a.levels.items()][:2]:
        highest = r.driver.policy("INPUT")[quantity]
        for answer, why in (
            *([(None, "above")] if a.numbers.levels[quantity] > highest else []),
            (a.refused, "unknown"),
            (a.zero_level, "may be disabled"),
        ):
            r.tap.answers = safe | {query: [answer]}
            r.mark()
            result = await r.tool("load_limits_lower", limits=limits)
            assert result.is_error and why in text(result), text(result)
            assert "load_input_off" in text(result)
            assert r.sent[0:2] == [a.remote, a.input] and r.sent[-1] == a.local
            assert set(r.sent[2:-1]) == set(a.asks_levels) and r.sim.input_on
    # A family returning a non-finite reading hasn't established protection.
    levels = {"volts": 1, "amps": float("nan"), "watts": 1}
    with patch.object(r.driver, "read_levels", return_value=levels):
        unknown = await r.tool("load_limits_lower", limits=limits)
    assert (
        unknown.is_error
        and "unknown" in text(unknown)
        and "load_input_off" in text(unknown)
    )
    # The level fits the old limit. A fraction below it is already too low.
    r.tap.answers = safe
    below = await r.tool("load_limits_lower", limits={"INPUT": {"amps": 0.9999999}})
    assert below.is_error and "above" in text(below) and "load_input_off" in text(below)
    # Even if every level fits, no reply of uncertain origin establishes off.
    for reply in (a.not_off[0], *([] if a.framed else [a.off_reply + a.on_reply])):
        r.tap.answers = safe | {a.input: [reply]}
        result = await r.tool("load_limits_lower", limits=limits)
        assert (
            result.is_error
            and "unknown" in text(result)
            and "load_input_off" in text(result)
        )
        assert r.live == "unknown"
    assert path.read_bytes() == original and not r.app.journal.operations()
    assert r.app.arming.active(r.session.token)

    # Equality counts, and a good live reading doesn't require a turn-off.
    r.tap.answers = safe
    good = await r.tool("load_limits_lower", limits=limits)
    assert not good.is_error and r.sim.input_on, text(good)
    assert r.driver.policy("INPUT")["amps"] == 1
    # Off, even factory levels above the new limits don't stand in the way.
    r.tap.answers.clear()
    a.on_off(r.sim)
    off = await r.tool("load_limits_lower", limits={"INPUT": {"volts": 5}})
    assert not off.is_error and not r.sim.input_on, text(off)
    assert r.driver.policy("INPUT")["volts"] == 5


async def protection_notices_follow_the_limits_in_force(r):
    a = r.adapter
    r.turn_on()
    r.tap.answers = {a.levels["volts"]: [a.low_level], a.levels["amps"]: [a.zero_level]}
    limits = {"INPUT": {"volts": 0.5}}
    refused = await r.tool("load_limits_lower", limits=limits)
    assert refused.is_error and "load_input_off" in text(refused)
    notices = (await r.status())["notices"]
    assert any("current shutoff" in n and "may be disabled" in n for n in notices)
    # One without a limit is the load's own, also above the model's rating.
    assert not any("power shutoff" in n or "voltage shutoff" in n for n in notices)
    for part in ("1 V", "0.5 V", "0 A", "may be disabled"):
        assert part in text(refused), text(refused)

    # Once off, the same lower changes what the last 1 V reading means.
    a.on_off(r.sim)
    r.mark()
    lowered = await r.tool("load_limits_lower", limits=limits)
    assert not lowered.is_error, text(lowered)
    notices = (await r.status())["notices"]
    assert r.sent[:3] == [a.remote, a.input, a.local]
    assert any("1 V" in n and "above the 0.5 V bench limit" in n for n in notices)

    args = await _raise_args(r, volts=1)
    r.mark()
    raised = await r.tool("load_limits_raise", **args)
    assert not raised.is_error, text(raised)
    notices = (await r.status())["notices"]
    assert r.sent[0] == a.identify
    assert not any("voltage shutoff" in n for n in notices)
    assert any("may be disabled" in n for n in notices)

    # A new connection to the same model has no readings of its own yet.
    await r.unplug()
    assert await r.read() == []
    assert not any("shutoff" in n for n in (await r.status())["notices"])


async def _waiting_turn_off(r, name, **arguments):
    file = r.app.bench_file
    original = file.path.read_bytes()
    steps = [
        (file, "unchanged"),
        (file, "prepare"),
        (r.app.journal, "intent"),
        (file, "commit"),
    ]
    calls = []

    def track(obj, method):
        original_method = getattr(obj, method)

        def record(*args, **kwargs):
            calls.append(method)
            return original_method(*args, **kwargs)

        return record

    with pytest.MonkeyPatch.context() as patcher:
        for obj, method in steps:
            patcher.setattr(obj, method, track(obj, method))
        for index, (_, method) in enumerate(steps):
            calls.clear()
            r.mark()

            def waiting(index=index):
                # For a lower, queue the second stop just after the input read
                # and hand-back, so a yield during the read can't hide a missing one.
                if (
                    name == "load_limits_lower"
                    and index == 1
                    and r.adapter.local not in r.sent
                ):
                    return False
                return len(calls) >= index

            patcher.setattr(r.worker, "_turn_off_waiting", waiting)
            result = await r.tool(name, **arguments)
            assert calls == [step for _, step in steps[:index]], method
            assert result.is_error and "a turn-off was waiting" in text(result), text(
                result
            )
            assert (
                file.path.read_bytes() == original and not r.app.limits_revision["load"]
            )
    [op] = r.app.journal.operations()
    assert op["status"] == "failed" and op["outcome_detail"]["file"] == "unchanged"


async def a_lower_yields_to_a_waiting_turn_off_before_disk_work(r):
    await _waiting_turn_off(r, "load_limits_lower", limits={"INPUT": {"amps": 1}})


async def _raise_args(r, **changes):
    before = r.driver.unit.limits
    after = {"INPUT": before["INPUT"] | changes}
    preview = await r.tool("load_status", after=after)
    assert not preview.is_error, text(preview)
    return {
        "before": before,
        "after": after,
        "change": preview.structured_content["change"],
    }


async def limits_raise_needs_the_prompt_and_its_change_line(r):
    path = r.app.bench_file.path
    original = path.read_bytes()
    args = await _raise_args(r, amps=2.000001)
    change = args["change"]
    rating = f"{r.adapter.numbers.watts} W (the {r.driver.row.idn_model}'s rating)"
    assert change == (
        f"load INPUT up to 30 V, 2 A and {rating} → up to 30 V, 2.000001 A and {rating}"
    )
    spec = r.app.registry.get("load_limits_raise")
    for route in ("none", "arming"):
        call = SimpleNamespace(
            app=r.app, authority=Authority(r.session.token, r.session.label, route)
        )
        with pytest.raises((ToolError, Refused), match="prompt"):
            await spec.handler(call, spec.input_model(**args))
    before, after = args["before"], args["after"]
    too_high = r.driver.row.volts + 1
    for wrong, why in (
        ({"change": change + " "}, change),
        ({"change": change.replace("2.000001", "2")}, change),
        ({"change": change.replace("2", "２")}, change),
        ({"before": after}, "in force"),
        ({"before": {"INPUT": {"amps": 2}}}, "required"),
        ({"after": {"INPUT": {"amps": 3}}}, "required"),
        ({"after": {"INPUT": after["INPUT"] | {"volts": 20}}}, "split"),
        ({"after": {"INPUT": after["INPUT"] | {"volts": too_high}}}, "rating"),
        ({"after": {"INPUT": after["INPUT"] | {"amps": 0}}}, "above 0"),
        ({"after": before}, "nothing to raise"),
    ):
        refused = await r.tool("load_limits_raise", **(args | wrong))
        assert refused.is_error and why in text(refused), text(refused)
        if "after" in wrong:
            bad = await r.tool("load_status", **wrong)
            assert bad.is_error and why in text(bad), text(bad)
    assert not r.app.journal.operations() and path.read_bytes() == original


async def limits_raise_checks_the_limits_and_the_model_after_its_intent(r):
    path = r.app.bench_file.path
    original = path.read_bytes()
    args = await _raise_args(r, amps=3)
    intent = r.app.journal.intent
    # A change during the intent sync must be caught by the recheck itself.
    with pytest.MonkeyPatch.context() as patcher:

        def stale(*a, **kw):
            intent(*a, **kw)
            patcher.setattr(r.driver, "policy", lambda ch: args["after"][ch])

        patcher.setattr(r.app.journal, "intent", stale)
        refused = await r.tool("load_limits_raise", **args)
    assert refused.is_error and "limits changed while" in text(refused), text(refused)
    assert "load_status" in text(refused)

    # Even another listed model with the same serial can have a different rating.
    r.adapter.other_model(r.sim)
    refused = await r.tool("load_limits_raise", **args)
    assert refused.is_error and "identity" in text(refused), text(refused)
    assert r.live == "unknown"
    assert [op["status"] for op in r.app.journal.operations()] == ["failed"] * 2
    assert path.read_bytes() == original


async def only_a_committed_raise_changes_the_file_and_clears_the_notice(r):
    path = r.app.bench_file.path
    original = path.read_bytes()
    args = await _raise_args(r, amps=2.000001)
    notice = "INPUT amps raised by hand from 1 to 2"
    r.app.hand_raised["load"] = [notice]
    r.worker._edit_notices(lambda standing: [*standing, notice])
    failure = BenchFileChanged("file changed")
    with patch.object(r.app.bench_file, "commit", side_effect=failure):
        refused = await r.tool("load_limits_raise", **args)
    assert refused.is_error and "file changed" in text(refused)
    assert f"INPUT up to 30 V, 2 A and {r.adapter.numbers.watts} W" in text(refused)
    assert notice in r.app.hand_raised["load"] and "cleared" not in text(refused)
    [op] = r.app.journal.operations()
    assert op["status"] == "failed" and op["outcome_detail"]["file"] == "unchanged"
    assert not r.app.limits_revision["load"] and path.read_bytes() == original

    # The identity is asked once the intent is on disk.
    journal = r.app.journal
    with patch.object(journal, "intent", wraps=journal.intent) as synced:
        r.tap.after[r.adapter.identify] = lambda sim: synced.assert_called_once()
        result = await r.tool("load_limits_raise", **args)
    assert not result.is_error, text(result)
    assert notice not in r.state.notices and "load" not in r.app.hand_raised
    data = result.structured_content
    assert any(notice in note and "cleared" in note for note in data["notes"])
    assert {key: data[key] for key in args} == args
    assert load_bench(path).units["load"].limits == args["after"]
    op = journal.operations()[-1]
    assert (op["effect"], op["route"], op["status"]) == ("ENERGIZE", "prompt", "done")
    assert op["op_id"] == data["op_id"] and op["outcome_detail"]["file"] == "written"
    assert {key: op["detail"][key] for key in args} == args


async def a_raise_writes_nothing_to_the_load_and_ends_no_grant(r, *, held=False):
    lowered = await r.tool("load_limits_lower", limits={"INPUT": {"watts": 30}})
    assert not lowered.is_error, text(lowered)
    await r.arm()
    grant = r.app.arming.active(r.session.token)
    if held:
        await r.hold()
    else:
        r.turn_on()
    args = await _raise_args(r, amps=5, watts="none")
    assert args["change"] == (
        "load INPUT up to 30 V, 2 A and 30 W → up to 30 V, 5 A and"
        f" {r.adapter.numbers.watts} W (the {r.driver.row.idn_model}'s rating)"
    )
    observed = r.state.snapshot_at
    if held:
        # The takeover check sees the input change since the preview.
        assert r.live == "off"
        r.turn_on()
    # A turn-off that wasn't confirmed, on a model with another panel stop.
    unconfirmed = "Beamfind can't confirm that load INPUT is off after a turn-off. "
    other = unconfirmed + r.adapter.other_stop
    r.worker._edit_notices(lambda standing: [*standing, other])
    r.mark()
    result = await r.tool("load_limits_raise", **args)
    assert not result.is_error, text(result)
    expected = [r.adapter.input, r.adapter.identify] if held else [r.adapter.identify]
    assert r.sent == expected and r.sim.input_on
    status = await r.status()
    assert status["outputs"] == {"INPUT": "on" if held else "last_read_on"}
    assert status["found_on"] == ["INPUT"]
    assert any(
        "INPUT is on, and Beamfind didn't turn it on." in note
        for note in status["notices"]
    )
    said = [note for note in status["notices"] if note.startswith(unconfirmed)]
    assert said == [unconfirmed + r.adapter.panel_stop]
    assert status["observed_at"] == r.state.snapshot_at
    if not held:
        assert status["observed_at"] == observed
    assert r.app.arming.active(r.session.token).id == grant.id
    assert r.driver.policy("INPUT") == args["after"]["INPUT"]
    assert load_bench(r.app.bench_file.path).units["load"].limits == args["after"]


async def a_raise_yields_to_a_waiting_turn_off_before_disk_work(r):
    await _waiting_turn_off(r, "load_limits_raise", **await _raise_args(r, amps=3))


CHECKS = {
    check.__name__: check
    for check in (
        limits_lower_while_the_user_has_the_panel_names_bench_reclaim,
        nothing_goes_on_with_a_limit_above_its_rating,
        limits_lower_tightens_publishes_and_ends_the_loads_grants,
        limits_lower_refuses_while_on_with_a_level_above_the_new_limits,
        protection_notices_follow_the_limits_in_force,
        a_lower_yields_to_a_waiting_turn_off_before_disk_work,
        limits_raise_needs_the_prompt_and_its_change_line,
        limits_raise_checks_the_limits_and_the_model_after_its_intent,
        only_a_committed_raise_changes_the_file_and_clears_the_notice,
        a_raise_writes_nothing_to_the_load_and_ends_no_grant,
        a_raise_yields_to_a_waiting_turn_off_before_disk_work,
        a_first_write_to_a_switched_off_load_leaves_no_hold,
        status_of_a_switched_off_load_says_it_isnt_answering,
        configure_off_writes_the_mode_before_the_setpoint_and_reads_both_back,
        configure_refuses_a_setpoint_past_the_bench_limits,
        an_err_after_a_set_is_reported_and_nothing_is_assumed,
        status_of_a_load_handed_back_enters_remote_and_hands_back,
        status_while_the_user_has_the_panel_reads_unknown_without_taking_remote,
        status_reports_unknown_for_what_it_could_not_read,
        an_input_found_on_is_reported_as_not_beamfinds,
        connect_identifies_before_any_write,
        a_model_or_serial_mismatch_writes_nothing,
        an_ordinary_call_checks_for_a_takeover_before_taking_remote,
        a_takeover_ends_the_lease_and_nothing_takes_remote_back,
        a_write_while_the_input_is_on_or_unknown_is_refused_naming_the_way,
        input_off_takes_remote_sends_off_then_verifies,
        off_is_only_a_read_of_off,
        a_reading_that_another_reply_follows_is_unknown,
        input_off_works_while_the_user_has_the_panel_and_hands_it_back,
        every_stop_goes_past_leases_and_quarantine,
        a_stop_that_finds_a_takeover_reports_it_and_still_turns_off,
        a_takeover_during_a_stop_is_reported_and_the_input_is_turned_off_again,
        a_stop_that_cannot_be_confirmed_reads_unknown_with_the_panel_way,
        outputs_not_off_names_on_and_unknown_inputs,
        a_restart_waits_only_for_beamfinds_own_input,
        a_restart_is_a_reconnect_and_explains_one_find_in_local,
        a_stop_finishes_over_a_restart,
        bench_safe_meets_a_restart_on_a_set_aside_load,
        a_load_that_is_switched_off_reads_absent_and_works_once_it_is_on,
        a_held_load_switched_off_is_absent_until_it_answers,
        a_silent_load_still_drawing_can_be_turned_off_once_it_answers,
        a_stop_reaches_a_load_that_stopped_answering,
        a_load_that_loses_a_reply_but_says_who_it_is_is_set_aside,
        a_waiting_stop_isnt_kept_waiting_for_the_identity,
        a_load_that_restarts_when_asked_who_it_is_is_no_takeover,
    )
} | turn_on_checks.CHECKS
CHECKS["preview_while_the_user_has_the_panel"] = partial(
    status_while_the_user_has_the_panel_reads_unknown_without_taking_remote,
    tool="load_preview_input_on",
)
CHECKS["limits_lower_after_a_recorded_takeover"] = partial(
    limits_lower_while_the_user_has_the_panel_names_bench_reclaim, recorded=True
)
CHECKS["limits_raise_after_a_recorded_takeover"] = partial(
    limits_lower_while_the_user_has_the_panel_names_bench_reclaim,
    recorded=True,
    raise_limits=True,
)
CHECKS["a_raise_on_a_held_load"] = partial(
    a_raise_writes_nothing_to_the_load_and_ends_no_grant, held=True
)
SWITCHED_OFF_AT_START = {
    a_load_that_is_switched_off_reads_absent_and_works_once_it_is_on
}


async def run_conformance(adapter, *, tmp_path, only):
    check = CHECKS[only]
    above = adapter.bench.replace("amps = 2\n", "amps = 5000\n")
    if check is nothing_goes_on_with_a_limit_above_its_rating:
        adapter = replace(adapter, bench=above)
    async with load_rig(
        adapter, tmp_path, switched_off=check in SWITCHED_OFF_AT_START
    ) as rig:
        if only in turn_on_checks.CHECKS or adapter.bench == above:
            adapter.set_source(rig.sim, 5, 0.2)
        await check(rig)
