"""When each session's call to a unit sent its stimulus (Task 5).

The scope's arm watch compares when the scope triggered with when the same
session's last call to another unit sent its stimulus: the moment just before that
call's last counted write, for every call (ruled at the task's review: the
energizing write is always a counted write, so the stamp is never earlier than the
real stimulus, and a later one only adds refusals). The worker dates it on
``App.wall`` and hands it to ``App.finished`` with the item's own label;
``App.stimulus_snapshot`` looks it up. Until the call ends its stamp isn't there,
so it also names the session's calls still running.

Each test runs a started App (the example bench, simulated, on one fake clock whose
wall time is the App's ``wall``) and, beside its supply, a worker for a unit
``psu`` wired to the App's own ``admit``, ``finished`` and ``wall``. That worker
drives a FakeTransport whose every send takes a second of the fake clock, the
command reaching the device half-way through, so each stamp can be placed against
the sends around it. One test drives the App's own supply, through the server.
"""

import asyncio
import threading
from collections.abc import Callable

import pytest
import test_server as srv
from conftest import FakeClock, FakeDriver, FakeTransport
from test_workers import (
    ANSWER_ENTRIES,
    DEFAULT_REPLIES,
    answer_catalog,
    wait_for,
    wait_until,
)

from beamfind.app import App
from beamfind.config import ChannelLimit, UnitConfig
from beamfind.effects import Effect
from beamfind.leases import LeaseHeld
from beamfind.sim.keithley2230 import Sim2230
from beamfind.transports.base import AmbiguousIO, DeadlineExceeded
from beamfind.workers import Authority, Cancelled, InstrumentWorker, Priority

pytestmark = pytest.mark.anyio

CH1 = {"CH1": ChannelLimit(volts=5.0, amps=0.2)}
# Beside test_workers' answer catalog: a destructive form, as the supply's *SAV.
SAVE_ENTRY = {
    "id": "setup.save",
    "header": "*SAV",
    "page": "test",
    "group": "Save and Recall",
    "description": "A test form: saves the settings over a stored setup.",
    "pattern": "*SAV",
    "set": {"wire": "*SAV", "effect": "DESTRUCTIVE"},
}
WAIT_S = 10.0
SINCE_EVER = 0.0


class StampedTransport(FakeTransport):
    """A FakeTransport on ``clock`` whose every send takes a second of it, the
    command reaching the device half-way through. ``reached`` maps each command
    sent to the wall time it reached the device (the last time, if sent twice)."""

    def __init__(self, clock: FakeClock, replies: dict[str, str]) -> None:
        super().__init__(replies, clock=clock.monotonic)
        self.fake = clock
        self.reached: dict[str, float] = {}

    def send(self, command: str, deadline: float) -> None:
        self.fake.now += 0.5
        sent = len(self.sent)
        try:
            super().send(command, deadline)
        finally:
            if len(self.sent) > sent:  # it reached the device, even if it then failed
                self.reached[command] = self.fake.wall()
            self.fake.now += 0.5


class Rig:
    """A started App on ``clock`` with ``session``'s connection open, and the
    workers ``worker`` builds beside it."""

    def __init__(
        self,
        app: App,
        clock: FakeClock,
        sim: Sim2230,
        session: srv.SessionInfo,
        unit_config: Callable[..., UnitConfig],
    ) -> None:
        self.app = app
        self.clock = clock
        self.sim = sim  # the App's own supply
        self.session = session
        self.unit_config = unit_config
        self.prompt = Authority(session.token, session.label, "prompt")
        self.workers: list[InstrumentWorker] = []

    def worker(self, name: str = "psu") -> tuple[InstrumentWorker, StampedTransport]:
        """A started worker for unit ``name`` on a StampedTransport, wired to the
        App's ``admit``, ``finished`` and ``wall``. Its commits are authorized, each
        check taking a second of the fake clock."""
        transport = StampedTransport(
            self.clock, DEFAULT_REPLIES | {"HARDCOPY START": "PNG"}
        )
        worker = InstrumentWorker(
            self.unit_config(name=name),
            FakeDriver(),
            lambda: transport,
            answer_catalog(
                [*ANSWER_ENTRIES, SAVE_ENTRY], queries_require_verification=False
            ),
            self.app.journal,
            admit=self.app.admit,
            authorize=self._authorize,
            finished=self.app.finished,
            on_generation=lambda unit, generation: None,
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
            wall=self.app.wall,
            kernel_log=lambda usb_path, since: [],
        )
        self.workers.append(worker)
        worker.start()
        return worker, transport

    def _authorize(self, *args, **kwargs) -> None:
        self.clock.now += 1.0

    async def run(
        self,
        worker: InstrumentWorker,
        fn,
        *,
        label: str,
        authority: Authority | None = None,
        **options,
    ):
        return await worker.submit(
            fn,
            label=label,
            authority=authority or self.prompt,
            writes=True,
            deadline_s=30.0,
            **options,
        )

    def elsewhere(self, unit: str = "scope", since_wall: float = SINCE_EVER):
        """The newest stamp; with no arm pending, the only one the App answers."""
        sent = self.app.stimulus_snapshot(self.session.token, unit, since_wall)[1]
        assert len(sent) <= 1
        return sent[0] if sent else None

    def running(self, unit: str = "scope") -> list[tuple[str, str]]:
        return self.app.stimulus_snapshot(self.session.token, unit, SINCE_EVER)[0]

    async def close(self) -> None:
        for worker in self.workers:
            await worker.stop(drain_s=WAIT_S)
            thread = worker._thread
            if thread is not None:
                await asyncio.to_thread(thread.join, WAIT_S)
                assert not thread.is_alive()


@pytest.fixture
async def rig(tmp_path, unit_config):
    clock = FakeClock()
    sim = srv.sim_on(clock)
    app = App(
        srv.example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        boot=clock.monotonic,
        sleep=clock.sleep,
        wall=clock.wall,
        hand_back_poll_s=None,  # nothing else moves the clock while a test runs
    )
    session = srv.new_session()
    async with srv.running(app, session):
        await srv.settle(app)
        built = Rig(app, clock, sim, session, unit_config)
        try:
            yield built
        finally:
            await built.close()


def finish(app: App, token: str, unit: str, at: float | None, label: str) -> None:
    """What the worker calls as an admitted item of ``token``'s session ends."""
    authority = Authority(token, "session A", "prompt")
    app.finished(authority, unit, at is not None, label=label, stimulus_wall=at)


async def test_stimulus_is_the_energizing_send_not_the_commit(rig):
    """As the supply's output_on does, the item prepares (two CONFIGURE writes),
    commits, and only later sends its energizing write, its last. The stimulus is the
    moment just before that write's send began, not the commit's, which came
    earlier."""
    psu, transport = rig.worker()
    committed: list[float] = []

    def output_on(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        ctx.send("display.text", {"text": "on"})
        ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        committed.append(rig.clock.wall())
        rig.clock.now += 2.0  # it reads everything again before the master write
        ctx.send("output.state", {"state": True})

    await rig.run(psu, output_on, label="psu_output_on")
    [commit] = committed
    on = transport.reached["OUTPUT ON"] - 0.5  # as its send began
    assert rig.elsewhere() == ("psu", on, "psu_output_on")
    assert transport.reached['DISPLAY:TEXT "on"'] < commit < on


async def test_a_write_after_the_energizing_write_dates_it_later(rig):
    """A write after the energizing write is the call's last, so it dates the
    stimulus: later than the real one, which can only add refusals, never
    earlier."""
    psu, transport = rig.worker()

    def output_on(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        ctx.send("output.state", {"state": True})
        ctx.send("source.voltage", {"volts": 2})

    await rig.run(psu, output_on, label="psu_output_on")
    last = transport.reached["VOLTAGE 2"] - 0.5
    assert rig.elsewhere() == ("psu", last, "psu_output_on")
    assert transport.reached["OUTPUT ON"] < last


async def test_a_deadline_between_the_commit_and_its_send(rig):
    """The deadline passes between the commit and the energizing write, which is
    never sent: the stimulus is the last preparation write actually sent, never the
    commit."""
    psu, transport = rig.worker()

    def output_on(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        # The send begins inside the deadline, which passes before the command
        # reaches the device.
        rig.clock.now = ctx.deadline - 0.25
        ctx.send("output.state", {"state": True})

    with pytest.raises(DeadlineExceeded):
        await rig.run(psu, output_on, label="psu_output_on")
    assert "OUTPUT ON" not in transport.sent
    prepared = transport.reached["VOLTAGE 1"] - 0.5
    assert rig.elsewhere() == ("psu", prepared, "psu_output_on")


async def test_a_destructive_call_is_dated_by_its_send(rig):
    """A destructive call (the supply's setup_save commits before ``*SAV``) is dated
    as any other: by its last write's send, here two seconds after its commit."""
    psu, transport = rig.worker()
    committed: list[float] = []

    def setup_save(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        ctx.commit(Effect.DESTRUCTIVE, {"slot": 1}, {})
        committed.append(rig.clock.wall())
        rig.clock.now += 2.0
        ctx.send("setup.save")

    await rig.run(psu, setup_save, label="psu_setup_save")
    [commit] = committed
    saved = transport.reached["*SAV"] - 0.5
    assert rig.elsewhere() == ("psu", saved, "psu_setup_save")
    assert saved == commit + 2.0


@pytest.mark.parametrize("timer", ["planned", "none"])
async def test_the_supplys_output_on_is_dated_on_the_apps_wall(rig, timer):
    """End to end on the simulated 2230: the App dates its own workers' calls on its
    wall clock, and supply_output_on's stimulus is the moment its master-output
    write was sent, after every write before it. With timer_s "none" the call turns
    each timer off between its commit and that write. Each message takes 10 ms of
    the fake clock here, as on a bus."""
    reached: list[tuple[bytes, float]] = []
    handle = rig.sim.handle

    def recording(message: bytes) -> None:
        reached.append((message, rig.clock.wall()))
        handle(message)
        rig.clock.now += 0.01

    rig.sim.handle = recording
    async with srv.connected(rig.app, "legacy", rig.session) as client:
        configured = await client.call_tool(
            "supply_configure", {"channels": {"CH1": {"volts": 2.0, "amps": 0.05}}}
        )
        assert not configured.is_error, srv.text(configured)
        preview = await client.call_tool(
            "supply_preview_output_on", {"channels": ["CH1"]}
        )
        plan = preview.structured_content
        on = await client.call_tool(
            "supply_output_on",
            {
                "channels": plan["will_go_live"],
                "expect": plan["expect"],
                "timer_s": plan["timer_s"] if timer == "planned" else "none",
            },
        )
    assert not on.is_error, srv.text(on)
    unit, at, label = rig.elsewhere()
    assert (unit, label) == ("supply", "supply_output_on")
    [master] = [wall for message, wall in reached if message == b"OUTPUT ON\n"]
    writes = [
        wall
        for message, wall in reached
        if wall < master and b"?" not in message.split(b" ")[0]
    ]
    assert max(writes) < at == master
    if timer == "none":
        assert b"OUTPUT:TIMER OFF\n" in [message for message, _ in reached]


async def test_stimulus_is_the_last_write_otherwise(rig):
    """With no commit, the stimulus is the moment just before the item's last
    counted write began to be sent: neither its first write nor the reads after the
    last one move it."""
    psu, transport = rig.worker()

    def configure(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        ctx.query("source.voltage")
        ctx.send("source.voltage", {"volts": 2})
        ctx.query("instrument.combine")

    await rig.run(psu, configure, label="psu_configure")
    reached = transport.reached
    last = reached["VOLTAGE 2"] - 0.5  # as its send began
    assert rig.elsewhere() == ("psu", last, "psu_configure")
    assert reached["VOLTAGE 1"] < reached["VOLTAGE?"] < last
    assert last < reached["VOLTAGE 2"] < reached["INSTRUMENT:COMBINE?"]


async def test_stimulus_of_a_write_whose_send_failed(rig):
    """A write whose send failed may still have reached the instrument, so it
    counts, and dates the stimulus, as one that went through does."""
    psu, transport = rig.worker()
    transport.fail_next("VOLTAGE 2", AmbiguousIO("write", "VOLTAGE 2", "timed out"))

    def configure(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        ctx.send("source.voltage", {"volts": 2})

    with pytest.raises(AmbiguousIO, match="timed out"):
        await rig.run(psu, configure, label="psu_configure")
    last = transport.reached["VOLTAGE 2"] - 0.5
    assert rig.elsewhere() == ("psu", last, "psu_configure")


async def test_the_newest_stamp_skips_the_named_unit_and_older_items(rig):
    """The newest stamp of the session's items on any unit but the one named, at or
    after ``since_wall``; another session's items never count."""
    app, token = rig.app, rig.session.token
    other = srv.new_session("session B").token
    finish(app, token, "supply", 100.0, "supply_configure")
    finish(app, token, "meter", 200.0, "meter_configure")
    finish(app, token, "scope", 300.0, "scope_configure")
    finish(app, other, "supply", 400.0, "supply_output_on")
    finish(app, token, "supply", None, "supply_status")  # it wrote nothing

    assert rig.elsewhere("scope") == ("meter", 200.0, "meter_configure")
    assert rig.elsewhere("meter") == ("scope", 300.0, "scope_configure")
    assert rig.elsewhere("scope", since_wall=200.0) == (
        "meter",
        200.0,
        "meter_configure",
    )
    assert rig.elsewhere("scope", since_wall=200.5) is None
    assert app.stimulus_snapshot(other, "scope", SINCE_EVER)[1] == [
        ("supply", 400.0, "supply_output_on")
    ]
    assert app.stimulus_snapshot(other, "supply", SINCE_EVER)[1] == []
    never = srv.new_session("session C").token
    assert app.stimulus_snapshot(never, "scope", SINCE_EVER)[1] == []


async def test_newest_is_by_stimulus_not_by_when_the_item_ended(rig):
    """A long item can end after a short one that wrote later: the newest is the
    later stimulus, whichever item ended last, on two units or on one."""
    app, token = rig.app, rig.session.token
    finish(app, token, "meter", 250.0, "meter_configure")
    finish(app, token, "supply", 200.0, "supply_output_on")
    assert rig.elsewhere("scope") == ("meter", 250.0, "meter_configure")
    finish(app, token, "meter", 240.0, "meter_output_on")  # ended later, wrote earlier
    assert rig.elsewhere("scope") == ("meter", 250.0, "meter_configure")
    assert rig.elsewhere("meter") == ("supply", 200.0, "supply_output_on")


async def test_item_label_not_session_label(rig):
    """The stamp carries the item's own label, as the arm watch names the call that
    sent the stimulus, never the session's label."""
    psu, _ = rig.worker()
    await rig.run(
        psu,
        lambda ctx: ctx.send("source.voltage", {"volts": 1}),
        label="psu_configure",
    )
    unit, _, label = rig.elsewhere()
    assert (unit, label) == ("psu", "psu_configure")
    assert rig.session.label != label


async def test_reads_and_requests_are_not_writes(rig):
    """An item that only reads and sends a request (a set form that answers, such as
    the scope's HARDCopy START) leaves no stamp, and doesn't hide the session's last
    write either."""
    psu, transport = rig.worker()
    await rig.run(
        psu,
        lambda ctx: ctx.send("source.voltage", {"volts": 1}),
        label="psu_configure",
    )
    configured = transport.reached["VOLTAGE 1"] - 0.5

    def reads(ctx) -> None:
        ctx.query("source.voltage")
        ctx.request("image.capture", {"value": "START"})
        ctx.query("instrument.combine")

    await rig.run(psu, reads, label="psu_status")
    assert "HARDCOPY START" in transport.reached
    assert rig.elsewhere() == ("psu", configured, "psu_configure")


async def test_reads_and_requests_alone_leave_nothing(rig):
    psu, _ = rig.worker()

    def reads(ctx) -> None:
        ctx.query("source.voltage")
        ctx.request("image.capture", {"value": "START"})

    await rig.run(psu, reads, label="psu_status")
    assert rig.elsewhere() is None


async def test_framing_writes_do_not_count(rig):
    """The set forms that only frame a call (begin_write and end_write, a channel
    selection the framing undoes) and the worker's own set-up on a new connection
    (on_connect) are no stimulus: an item with only those leaves no stamp, and one
    whose framing writes after its real write is dated by the real write."""
    psu, transport = rig.worker()
    psu._driver.hooks["on_connect"] = lambda ctx: ctx.send(
        "display.text", {"text": "set up"}
    )

    def framed_only(ctx) -> None:
        with ctx.framing():
            ctx.send("display.text", {"text": "begin"})
        ctx.query("source.voltage")
        with ctx.framing():
            ctx.send("system.local")

    await rig.run(psu, framed_only, label="psu_status")
    assert 'DISPLAY:TEXT "set up"' in transport.reached  # on_connect wrote
    assert rig.elsewhere() is None

    def configure(ctx) -> None:
        with ctx.framing():
            ctx.send("display.text", {"text": "begin"})
        ctx.send("source.voltage", {"volts": 1})
        with ctx.framing():
            ctx.send("system.local")

    await rig.run(psu, configure, label="psu_configure")
    configured = transport.reached["VOLTAGE 1"] - 0.5
    assert transport.reached["SYSTEM:LOCAL"] > configured
    assert rig.elsewhere() == ("psu", configured, "psu_configure")


async def test_a_turn_off_is_remembered(rig):
    """bench_safe's turn-off writes to the unit too, and a trigger it causes is one
    Beamfind caused: its last write dates it, as any call's does, though it claims
    no lease."""
    psu, transport = rig.worker()
    await rig.run(
        psu,
        lambda ctx: ctx.send("output.state", {"state": False}),
        label="bench_safe",
        authority=Authority(rig.session.token, rig.session.label, "safe"),
        priority=Priority.SAFE,
        allow_unhealthy=True,
    )
    off = transport.reached["OUTPUT OFF"] - 0.5
    assert rig.elsewhere() == ("psu", off, "bench_safe")
    assert rig.app.leases.snapshot() == []


class EndsAfterFirstLookup:
    """Stands in for the App's lock: the first time a lookup releases it, ``end``
    runs (the call ending, as another thread could at that moment), before any
    further lookup takes it."""

    def __init__(self, lock, end) -> None:
        self.lock = lock
        self.end = end
        self.armed = True

    def __enter__(self) -> None:
        self.lock.acquire()

    def __exit__(self, *exc) -> None:
        self.lock.release()
        if self.armed:
            self.armed = False
            self.end()


async def test_one_snapshot_never_misses_a_call_ending_between_lookups(rig):
    """The running calls and the newest stamp come from one look under one lock: a
    call that ends just after it is seen running, with no stamp, and the next look
    sees it stamped. Two looks under the lock apart could see it as neither (stamp
    first) or as both (running first)."""
    app, token = rig.app, rig.session.token
    authority = Authority(token, rig.session.label, "prompt")
    app.admit(authority, "meter", label="meter_configure")

    def end() -> None:
        app.finished(
            authority, "meter", True, label="meter_configure", stimulus_wall=100.0
        )

    app._writes_lock = EndsAfterFirstLookup(app._writes_lock, end)
    assert app.stimulus_snapshot(token, "scope", SINCE_EVER) == (
        [("meter", "meter_configure")],
        [],
    )
    assert app.stimulus_snapshot(token, "scope", SINCE_EVER) == (
        [],
        [("meter", 100.0, "meter_configure")],
    )
    assert app.stimulus_snapshot(token, "scope", 100.5) == ([], [])
    assert app.stimulus_snapshot(token, "meter", SINCE_EVER) == ([], [])


async def test_a_call_still_running_is_named_until_its_stamp_is_there(rig):
    """From its admission until it ends, the call is named as running on its unit,
    to its own session asking about another unit: here held just after its commit,
    its preparation write sent, with no stamp yet. Once it ends, the stamp is there
    and it is no longer running, both changed together."""
    psu, transport = rig.worker()
    committed, release = threading.Event(), threading.Event()

    def output_on(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        committed.set()
        assert release.wait(WAIT_S)
        ctx.send("output.state", {"state": True})

    other = srv.new_session("session B").token
    call = asyncio.create_task(rig.run(psu, output_on, label="psu_output_on"))
    try:
        assert await asyncio.to_thread(committed.wait, WAIT_S)
        assert rig.running() == [("psu", "psu_output_on")]
        assert rig.running("psu") == []  # the unit asking is left out
        assert rig.app.stimulus_snapshot(other, "scope", SINCE_EVER) == ([], [])
        assert rig.elsewhere() is None
    finally:
        release.set()
    await call
    assert rig.running() == []
    on = transport.reached["OUTPUT ON"] - 0.5
    assert rig.elsewhere() == ("psu", on, "psu_output_on")


async def test_a_turn_off_still_running_is_named(rig):
    """bench_safe's item claims no lease, but it is named as running all the same."""
    psu, _ = rig.worker()
    sent, release = threading.Event(), threading.Event()

    def turn_off(ctx) -> None:
        ctx.send("output.state", {"state": False})
        sent.set()
        assert release.wait(WAIT_S)

    call = asyncio.create_task(
        rig.run(
            psu,
            turn_off,
            label="bench_safe",
            authority=Authority(rig.session.token, rig.session.label, "safe"),
            priority=Priority.SAFE,
            allow_unhealthy=True,
        )
    )
    try:
        assert await asyncio.to_thread(sent.wait, WAIT_S)
        assert rig.running() == [("psu", "bench_safe")]
    finally:
        release.set()
    await call
    assert rig.running() == []
    assert rig.elsewhere()[2] == "bench_safe"


async def test_a_call_refused_admission_is_never_running(rig):
    """A call whose claim another session's holds is refused as it leaves the
    queue: it never ran, so it is never named."""
    psu, transport = rig.worker()
    other = srv.new_session("session B").token
    rig.app.leases.claim("psu", other, "session B")
    with pytest.raises(LeaseHeld):
        await rig.run(
            psu,
            lambda ctx: ctx.send("source.voltage", {"volts": 1}),
            label="psu_configure",
        )
    assert transport.sent == []
    assert rig.running() == []
    assert rig.elsewhere() is None


async def test_a_call_that_raises_is_no_longer_running(rig):
    """A call whose sequence raises after a write still ends: it stops running, and
    its write's stamp is kept."""
    psu, transport = rig.worker()

    def fails(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        raise RuntimeError("the driver failed")

    with pytest.raises(RuntimeError, match="the driver failed"):
        await rig.run(psu, fails, label="psu_configure")
    assert rig.running() == []
    volts = transport.reached["VOLTAGE 1"] - 0.5
    assert rig.elsewhere() == ("psu", volts, "psu_configure")


async def test_a_cancelled_call_is_running_until_its_sequence_ends(rig):
    """A call whose caller leaves after its first write goes on running (its
    sequence goes on, and is refused at the commit), so it stays named until it
    ends; then it stops running, and that write's stamp is kept."""
    psu, transport = rig.worker()
    sent, release = threading.Event(), threading.Event()
    stopped: list[str] = []

    def output_on(ctx) -> None:
        ctx.send("source.voltage", {"volts": 1})
        sent.set()
        assert release.wait(WAIT_S)
        try:
            ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        except Cancelled:
            stopped.append("cancelled")
            raise
        ctx.send("output.state", {"state": True})

    call = asyncio.create_task(rig.run(psu, output_on, label="psu_output_on"))
    try:
        await wait_for(sent)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert rig.running() == [("psu", "psu_output_on")]
        assert rig.elsewhere() is None
    finally:
        release.set()
    await wait_until(lambda: rig.running() == [])
    assert stopped == ["cancelled"]
    assert "OUTPUT ON" not in transport.sent
    volts = transport.reached["VOLTAGE 1"] - 0.5
    assert rig.elsewhere() == ("psu", volts, "psu_output_on")


async def test_on_a_tie_the_stamp_recorded_last_wins(rig):
    """Two stamps on other units at one time: the one recorded last is the newest,
    whichever unit was written first."""
    app, token = rig.app, rig.session.token
    finish(app, token, "meter", 100.0, "meter_configure")
    finish(app, token, "supply", 100.0, "supply_configure")
    assert rig.elsewhere("scope") == ("supply", 100.0, "supply_configure")
    finish(app, token, "meter", 100.0, "meter_output_on")
    assert rig.elsewhere("scope") == ("meter", 100.0, "meter_output_on")


async def test_many_writes_to_the_asking_unit_hide_nothing(rig):
    """However many calls the session makes to the scope itself, its older stamp on
    another unit is still found."""
    app, token = rig.app, rig.session.token
    finish(app, token, "meter", 1.0, "meter_configure")
    for n in range(200):
        finish(app, token, "scope", 2.0 + n, "scope_configure")
    assert rig.elsewhere("scope") == ("meter", 1.0, "meter_configure")


async def test_an_old_stimulus_ending_late_hides_nothing(rig):
    """Many calls that sent their stimulus later end first; then an old one ends.
    The newest on another unit is still found."""
    app, token = rig.app, rig.session.token
    finish(app, token, "meter", 500.0, "meter_configure")
    for n in range(200):
        finish(app, token, "scope", 600.0 + n, "scope_configure")
    finish(app, token, "supply", 100.0, "supply_output_on")
    assert rig.elsewhere("scope") == ("meter", 500.0, "meter_configure")


async def test_other_sessions_never_erase_this_sessions_stamps(rig):
    """Each session's stamps are its own: however many other sessions write (each
    Claude Code session and CLI call brings a new token), this one's are kept."""
    app, token = rig.app, rig.session.token
    finish(app, token, "meter", 1.0, "meter_configure")
    for n in range(200):
        other = srv.new_session(f"session {n}").token
        finish(app, other, "meter", 2.0 + n, "meter_configure")
    assert rig.elsewhere("scope") == ("meter", 1.0, "meter_configure")
