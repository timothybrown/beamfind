"""Instrument workers: opening, identity, generations, health and recovery (Design
5.2, 13), and the kernel log lines that come with a USB fault.

The worker here drives a real UsbtmcTransport over a SimKernelPort around a
ScriptedDevice, so unplugging (``device.gone``), replugging and a wedged read behave as
the kernel's do. Every wait is on an event or a condition the test controls, never on
a sleep that hopes the worker got there first.
"""

import asyncio
import contextlib
import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import test_server as srv
from conftest import FakeClock, FakeDriver, ScriptedDevice

from beamfind import bench_tools, server, workers
from beamfind.app import App
from beamfind.catalog.model import Catalog
from beamfind.catalog.scpi import parse
from beamfind.config import ChannelLimit, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import Identity, ToolError
from beamfind.journal import Journal, JournalError, public_id
from beamfind.kernlog import MAX_LINES, kernel_lines
from beamfind.sim.kernel import SimKernelPort
from beamfind.transports.base import (
    AmbiguousIO,
    ContractViolation,
    DeadlineExceeded,
    DeviceGone,
    TransportError,
)
from beamfind.transports.discovery import DiscoveryError
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from beamfind.workers import (
    BUSY_WAIT_MAX_S,
    Authority,
    Health,
    InstrumentWorker,
    Priority,
    Refused,
    TransportFault,
    UnitUnavailable,
)

pytestmark = pytest.mark.anyio

MINI = Path(__file__).parent / "catalog" / "mini.json"

# mini.json's entries plus what a driver's identity check and error collection read,
# and the clean-up step a sequence sends.
EXTRA_ENTRIES = [
    {
        "id": "common.idn",
        "header": "*IDN?",
        "page": "2-17",
        "group": "Status",
        "description": "Reads the identification.",
        "pattern": "*IDN",
        "query": {
            "wire": "*IDN?",
            "effect": "PASSIVE",
            "reply": "line",
            "max_bytes": 256,  # as the 2230's catalog has it
            "verified_on_bench": "test",
        },
    },
    {
        "id": "system.error",
        "header": "SYSTem:ERRor[:NEXT]",
        "page": "2-45",
        "group": "System",
        "description": "Reads the oldest error in the queue.",
        "pattern": "SYSTem:ERRor[:NEXT]",
        "query": {
            "wire": "SYSTEM:ERROR?",
            "effect": "PASSIVE",
            "reply": "line",
            "internal": "read by the worker",
            "verified_on_bench": "test",
        },
    },
    {
        "id": "system.local",
        "header": "SYSTem:LOCal",
        "page": "test",
        "group": "System",
        "description": "Returns the instrument to local control: a clean-up step.",
        "pattern": "SYSTem:LOCal",
        "set": {
            "wire": "SYSTEM:LOCAL",
            "effect": "CONFIGURE",
            "internal": "sent by the driver's write framing",
        },
    },
]

IDN = b"KEITHLEY INSTRUMENTS,2230-30-1,1234567,1.15-1.03\n"
# What the scripted 2230 answers. INSTRUMENT:COMBINE? isn't here: reading it wedges
# the device (no reply; the read stalls it), which is how these tests get ambiguous I/O.
SCRIPT = {
    b"*IDN?\n": [(IDN, True)],
    b"SYSTEM:ERROR?\n": [(b'0, "No error"\n', True)],
    b"VOLTAGE?\n": [(b"5\n", True)],
}

READER = Authority("token-a", "session A", "none")
PROMPT = Authority("token-a", "session A", "prompt")
SAFE = Authority("token-a", "session A", "safe")
CH1 = {"CH1": ChannelLimit(volts=5.0, amps=0.2)}
WAIT_S = 5.0  # how long a test waits for something the worker must do
NODE = "/dev/usbtmc1"
USB_PATH = "1-8.4"


def health_catalog() -> Catalog:
    data = json.loads(MINI.read_text())
    data["entries"] += EXTRA_ENTRIES
    return Catalog.model_validate(data)


class Rig:
    """A started worker on a simulated 2230 port, with a FakeDriver that identifies
    with ``*IDN?``.

    Every open builds a new UsbtmcTransport (kept in ``transports``) around a new
    SimKernelPort (kept in ``ports``), as ``open_usbtmc`` finds the device afresh. The
    callbacks record each call in ``calls``, in order.
    """

    def __init__(
        self,
        journal_dir: Path,
        unit: UnitConfig,
        *,
        driver: FakeDriver | None = None,
        clock: FakeClock | None = None,
        sleep=None,
        kernel_log=None,
        open_transport=None,
        admit=None,
        on_generation=None,
    ) -> None:
        self.clock = clock or FakeClock()
        self.device = ScriptedDevice(SCRIPT, clock=self.clock.monotonic)
        self.driver = driver or FakeDriver(idn_query="common.idn")
        self.journal = Journal(journal_dir)
        self.calls: list[tuple] = []
        self.ports: list[SimKernelPort] = []
        self.transports: list[UsbtmcTransport] = []
        self._admit_hook = admit
        self._on_generation_hook = on_generation
        self.worker = InstrumentWorker(
            unit,
            self.driver,
            open_transport or self.open_transport,
            health_catalog(),
            self.journal,
            admit=self._admit,
            authorize=lambda *args, **kwargs: self.calls.append(
                ("authorize", *args[1:4])
            ),
            finished=lambda authority, unit, wrote, *, label, stimulus_wall: (
                self.calls.append(("finished", authority.session, unit, wrote))
            ),
            on_generation=self._on_generation,
            clock=self.clock.monotonic,
            sleep=sleep or self.clock.sleep,
            kernel_log=kernel_log or (lambda usb_path, since: []),
            wall=self.clock.wall,
        )

    def open_transport(self) -> UsbtmcTransport:
        def open_port() -> SimKernelPort:
            port = SimKernelPort(
                self.device, clock=self.clock.monotonic, sleep=self.clock.sleep
            )
            self.ports.append(port)
            return port

        transport = UsbtmcTransport(
            open_port,
            StbMode.NONE,
            usb_path=USB_PATH,
            node=NODE,
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
        )
        self.transports.append(transport)
        return transport

    def _admit(self, authority: Authority, unit: str, *, label: str) -> None:
        self.calls.append(("admit", authority.session, unit))
        if self._admit_hook is not None:
            self._admit_hook(authority, unit)

    def _on_generation(self, unit: str, generation: int) -> None:
        self.calls.append(("on_generation", unit, generation))
        if self._on_generation_hook is not None:
            self._on_generation_hook(unit, generation)

    def calls_to(self, name: str) -> list[tuple]:
        return [call for call in self.calls if call[0] == name]

    async def run(
        self,
        fn,
        *,
        authority: Authority = READER,
        writes: bool = False,
        priority: Priority = Priority.NORMAL,
        allow_unhealthy: bool = False,
        label: str = "test call",
    ):
        return await self.worker.submit(
            fn,
            label=label,
            authority=authority,
            writes=writes,
            deadline_s=30.0,
            priority=priority,
            allow_unhealthy=allow_unhealthy,
        )

    async def safe(self, fn=None):
        """A bench_safe item: route "safe", SAFE priority, past an unhealthy unit."""
        return await self.run(
            fn or self.driver.emergency_off,
            authority=SAFE,
            writes=True,
            priority=Priority.SAFE,
            allow_unhealthy=True,
            label="bench_safe",
        )

    async def settle(self) -> None:
        """Return once every item queued before now has finished (a JOB item runs after
        them all). It opens the unit if it isn't open."""
        await self.run(lambda ctx: None, priority=Priority.JOB)

    async def idle(self) -> None:
        """Wait until nothing is queued or running, without queueing anything."""
        state = self.worker.state
        await wait_until(lambda: state.queued == 0 and state.busy is None)

    async def initialize(self) -> None:
        self.worker.initialize()
        await self.idle()

    async def quarantine(self) -> None:
        """Wedge the device with a query it never answers; recover quarantines it."""
        self.driver.hooks["recover"] = lambda ctx, error: Health.QUARANTINED
        with pytest.raises(AmbiguousIO):
            await self.run(query("instrument.combine"))
        assert self.worker.state.health is Health.QUARANTINED
        del self.driver.hooks["recover"]


async def wait_for(event: threading.Event) -> None:
    assert await asyncio.to_thread(event.wait, WAIT_S), "timed out"


async def wait_until(condition) -> None:
    end = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.001)


def query(entry_id: str):
    return lambda ctx: ctx.query(entry_id)


def mark(driver: FakeDriver, text: str):
    """A sequence that records itself in the driver's call list, to show the order."""
    return lambda ctx: driver.calls.append(text)


@dataclass
class Noted:
    """A sequence's result that carries notes, as a ToolResult does (Task 13)."""

    value: object = None
    notes: list[str] = field(default_factory=list)


def writing_emergency_off(*, verified: bool):
    """An emergency_off shaped like the 2230's (Task 15): clear, its own identity
    check, then a write. With ``verified`` False it can't confirm the outputs off."""

    def emergency_off(ctx):
        ctx.transport.clear(ctx.deadline)
        ctx.query("common.idn")
        ctx.send("output.state", {"state": False})
        if not verified:
            return "unknown"
        ctx.unit.off_verified = True
        return "off"

    return emergency_off


@pytest.fixture
async def make_rig(tmp_path, unit_config):
    rigs: list[Rig] = []

    def make(**options) -> Rig:
        journal_dir = tmp_path / f"rig{len(rigs)}"
        journal_dir.mkdir()
        rig = Rig(journal_dir, unit_config(), **options)
        rigs.append(rig)
        rig.worker.start()
        return rig

    yield make
    for rig in rigs:
        await rig.worker.stop(drain_s=WAIT_S)
        thread = rig.worker._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, WAIT_S)
            assert not thread.is_alive()


# Start-up initialization


async def test_initialize_runs_in_the_background(make_rig):
    rig = make_rig()
    reached, release = threading.Event(), threading.Event()

    def held_identify(ctx):
        reached.set()
        assert release.wait(WAIT_S)

    rig.driver.hooks["identify"] = held_identify
    assert rig.worker.initialize() is None  # it returns while identify is held
    assert rig.worker.state.health is Health.INITIALIZING
    await wait_for(reached)
    assert rig.worker.state.health is Health.INITIALIZING
    release.set()
    await rig.idle()
    state = rig.worker.state
    assert state.health is Health.OK
    assert state.generation == 1 and state.connected
    assert rig.calls_to("on_generation") == [("on_generation", "supply", 1)]
    assert rig.driver.calls == ["identify", "on_connect", "snapshot", "collect_errors"]
    assert state.snapshot == {"source": "fake"} and state.snapshot_at is not None
    assert rig.device.received == [b"*IDN?\n"]


async def test_initialize_claims_no_lease(make_rig):
    def lease_held(authority, unit):
        raise PermissionError("supply is reserved by session B")

    rig = make_rig(admit=lease_held)
    await rig.initialize()
    assert rig.worker.state.health is Health.OK
    assert rig.calls_to("admit") == [] and rig.calls_to("finished") == []
    assert "on_connect" in rig.driver.calls
    # Its commands are the worker's own: no session.
    assert {r["session_id"] for r in rig.journal.recent_audit(100)} == {None}


async def test_initialize_queues_ahead_of_everything_else(make_rig):
    rig = make_rig()
    reached, release = threading.Event(), threading.Event()

    def blocker(ctx):
        reached.set()
        assert release.wait(WAIT_S)

    order = []
    first = asyncio.create_task(rig.run(blocker))
    await wait_for(reached)
    normal = asyncio.create_task(rig.run(lambda ctx: order.append("normal")))
    await wait_until(lambda: rig.worker.state.queued == 1)
    safe = asyncio.create_task(rig.safe(lambda ctx: order.append("safe")))
    await wait_until(lambda: rig.worker.state.queued == 2)
    rig.driver.hooks["snapshot"] = lambda ctx: order.append("start-up") or {}
    rig.worker.initialize()
    release.set()
    await asyncio.gather(first, normal, safe)
    assert order == ["start-up", "safe", "normal"]


async def test_initialize_twice_is_an_error(make_rig):
    rig = make_rig()
    await rig.initialize()
    with pytest.raises(RuntimeError, match="already"):
        rig.worker.initialize()


async def test_a_failed_start_up_leaves_the_unit_absent(make_rig):
    rig = make_rig()
    rig.device.gone = True
    await rig.initialize()
    state = rig.worker.state
    assert state.health is Health.ABSENT
    assert "DeviceGone" in state.health_reason
    assert state.generation == 0 and not state.connected
    assert rig.driver.calls == []


async def test_a_start_up_that_fails_after_identity_leaves_the_unit_ok(make_rig):
    rig = make_rig()

    def snapshot_fails(ctx):
        raise ValueError("unparseable reading")

    rig.driver.hooks["snapshot"] = snapshot_fails
    await rig.initialize()
    state = rig.worker.state
    assert state.health is Health.OK and state.connected
    assert any("unparseable reading" in notice for notice in state.notices)


# Identity before any write


async def test_no_write_before_identify(make_rig):
    rig = make_rig()

    class Mismatch(Exception):
        pass

    def wrong_serial(ctx):
        raise Mismatch("expected serial 1234567, found 7654321")

    rig.driver.hooks["identify"] = wrong_serial
    with pytest.raises(Mismatch):
        await rig.run(lambda ctx: ctx.send("source.voltage", {"volts": 1}))
    assert rig.device.received == [b"*IDN?\n"]
    assert rig.ports[-1]._closed  # the transport was closed
    state = rig.worker.state
    assert not state.connected and state.health is Health.ABSENT
    assert "expected serial 1234567" in state.health_reason
    assert "on_connect" not in rig.driver.calls
    # The next call opens afresh, and identifies again.
    del rig.driver.hooks["identify"]
    await rig.run(lambda ctx: ctx.send("source.voltage", {"volts": 1}))
    assert len(rig.transports) == 2
    assert rig.device.received == [b"*IDN?\n", b"*IDN?\n", b"VOLTAGE 1\n"]
    assert rig.worker.state.health is Health.OK


async def test_a_write_before_identity_is_refused(make_rig):
    rig = make_rig(driver=FakeDriver())  # it reads no *IDN? before its hook

    def identify_writes(ctx):
        ctx.send("system.local")

    rig.driver.hooks["identify"] = identify_writes
    with pytest.raises(Refused, match="identity"):
        await rig.run(lambda ctx: None)
    assert rig.device.received == []


async def test_identity_is_kept_for_its_connection(make_rig):
    seen = []  # the identity record as each new connection opens

    def opened(unit, generation):
        seen.append(rig.worker.state.identity)

    rig = make_rig(on_generation=opened)
    state = rig.worker.state
    assert state.identity is None
    await rig.run(lambda ctx: None)
    assert state.identity.row is rig.driver.models[0]
    assert state.identity.serial == "1234567"
    rig.device.gone = True  # keep the call from identifying on a new connection
    with pytest.raises(DeviceGone):
        await rig.run(query("source.voltage"))
    assert state.identity is None and not state.connected
    rig.device.gone = False
    await rig.run(lambda ctx: None)
    assert state.generation == 2
    assert state.identity.row is rig.driver.models[0]
    assert seen == [None, None]  # each before its connection's identify


async def test_a_refused_identity_recheck_unidentifies_the_connection(make_rig):
    rig = make_rig()
    await rig.initialize()
    state = rig.worker.state
    assert state.identity is not None
    idn = parse(rig.worker._catalog, "*IDN?")
    other = IDN.replace(b"1234567", b"7654321")
    rig.device.script[b"*IDN?\n"] = [(other, True)]
    refused = []

    def recheck_then_write(ctx):
        with pytest.raises(ToolError, match="7654321") as caught:
            ctx.direct(idn)  # the refusal is the query's error
        refused.append(caught.value)
        ctx.send("source.voltage", {"volts": 1})

    received = len(rig.device.received)
    with pytest.raises(Refused, match="identity"):
        await rig.run(recheck_then_write)
    assert len(refused) == 1 and refused[0].command == "*IDN?"
    assert state.identity is None
    assert rig.device.received[received:] == [b"*IDN?\n"]
    # The next write identifies again before sending anything.
    with pytest.raises(ToolError, match="7654321"):
        await rig.run(lambda ctx: ctx.send("source.voltage", {"volts": 1}))
    assert rig.device.received[received:] == [b"*IDN?\n", b"*IDN?\n"]
    assert state.identity is None
    rig.device.script[b"*IDN?\n"] = [(IDN, True)]
    await rig.run(lambda ctx: ctx.send("source.voltage", {"volts": 1}))
    assert rig.device.received[-2:] == [b"*IDN?\n", b"VOLTAGE 1\n"]
    assert state.identity.serial == "1234567"


async def test_an_identity_query_with_no_reply_drops_the_record(make_rig):
    rig = make_rig()
    await rig.initialize()
    state = rig.worker.state
    assert state.identity is not None
    rig.device.script[b"*IDN?\n"] = []  # no reply: the read stalls the device
    rig.driver.hooks["recover"] = lambda ctx, error: (
        seen.append(ctx.unit.identity) or Health.QUARANTINED
    )
    seen = []
    with pytest.raises(AmbiguousIO):
        await rig.run(query("common.idn"))
    assert seen == [None]  # recovery found no identity to rely on
    assert state.identity is None


async def test_an_oversized_identity_reply_unidentifies_the_connection(make_rig):
    # A whole *IDN? reply over its cap: the descriptor stays usable, but nothing more
    # is written on the connection until a fresh reply is accepted.
    rig = make_rig()
    await rig.initialize()
    state = rig.worker.state
    rig.device.script[b"*IDN?\n"] = [(b"X" * 256 + b"\n", True)]  # 257 bytes

    def oversized_then_write(ctx):
        with pytest.raises(ContractViolation):
            ctx.query("common.idn")
        ctx.send("source.voltage", {"volts": 1})

    mark = len(rig.device.received)
    with pytest.raises(Refused, match="identity"):
        await rig.run(oversized_then_write)
    assert not rig.transports[-1].poisoned
    assert rig.device.received[mark:] == [b"*IDN?\n"]
    assert state.identity is None
    # The next item identifies before writing, on the same connection.
    rig.device.script[b"*IDN?\n"] = [(IDN, True)]
    await rig.run(lambda ctx: ctx.send("source.voltage", {"volts": 1}))
    assert len(rig.transports) == 1
    assert rig.device.received[mark:] == [b"*IDN?\n", b"*IDN?\n", b"VOLTAGE 1\n"]
    assert state.identity.serial == "1234567"


async def test_an_identity_query_past_its_deadline_keeps_the_identity(make_rig):
    # The deadline passed before the *IDN? was sent: nothing went out, so the
    # identity stands, and the call's clean-up still returns the unit to local.
    rig = make_rig()
    await rig.initialize()
    identity = rig.worker.state.identity

    def late(ctx):
        rig.clock.now = ctx.deadline
        try:
            ctx.query("common.idn")
        finally:
            with ctx.cleanup():
                ctx.send("system.local")

    mark = len(rig.device.received)
    with pytest.raises(DeadlineExceeded):
        await rig.run(late)
    assert rig.device.received[mark:] == [b"SYSTEM:LOCAL\n"]
    assert rig.worker.state.identity is identity
    await rig.run(lambda ctx: ctx.send("source.voltage", {"volts": 1}))
    assert rig.device.received[mark:] == [b"SYSTEM:LOCAL\n", b"VOLTAGE 1\n"]


async def test_an_identity_reply_past_the_deadline_unidentifies_the_connection(
    make_rig,
):
    # Sent in time, but its reply comes after the deadline: a failure after the
    # send, so the connection is unidentified.
    rig = make_rig()
    await rig.initialize()
    rig.device.script[b"*IDN?\n"] = [(IDN, True, 5.0)]  # ready 5 s after it's asked

    def late_reply(ctx):
        rig.clock.now = ctx.deadline - 1.0
        ctx.query("common.idn")

    mark = len(rig.device.received)
    with pytest.raises(AmbiguousIO):
        await rig.run(late_reply)
    assert rig.device.received[mark:] == [b"*IDN?\n"]
    assert rig.worker.state.identity is None
    # Recovered (the fake's recover clears it), the next item identifies first.
    rig.device.script[b"*IDN?\n"] = [(IDN, True)]
    await rig.run(lambda ctx: ctx.send("source.voltage", {"volts": 1}))
    assert rig.device.received[mark:] == [b"*IDN?\n", b"*IDN?\n", b"VOLTAGE 1\n"]


class HandsBackTheFirst(FakeDriver):
    """An identify that reads an accepted *IDN?, then one naming another serial,
    which the worker refuses, and hands back the first identity anyway."""

    device: ScriptedDevice

    def identify(self, ctx):
        self.calls.append("identify")
        first = self.check_identity(ctx.query("common.idn"))
        self.device.script[b"*IDN?\n"] = [(IDN.replace(b"1234567", b"7654321"), True)]
        with contextlib.suppress(ToolError):
            ctx.query("common.idn")
        return first


async def test_identify_cannot_hand_back_an_identity_the_worker_refused(make_rig):
    driver = HandsBackTheFirst(idn_query="common.idn")
    rig = make_rig(driver=driver)
    driver.device = rig.device
    with pytest.raises(Refused, match="identity"):
        await rig.run(lambda ctx: ctx.send("source.voltage", {"volts": 1}))
    assert rig.device.received == [b"*IDN?\n", b"*IDN?\n"]  # nothing written
    state = rig.worker.state
    assert state.identity is None
    assert "on_connect" not in driver.calls
    assert not state.connected and state.health is Health.ABSENT


async def test_open_from_a_later_submit_runs_on_connect(make_rig):
    rig = make_rig()
    rig.device.gone = True
    await rig.initialize()
    assert rig.worker.state.health is Health.ABSENT
    rig.device.gone = False
    await rig.run(mark(rig.driver, "sequence"))
    assert rig.driver.calls == ["identify", "on_connect", "sequence", "collect_errors"]
    state = rig.worker.state
    assert state.health is Health.OK and state.generation == 1


async def test_on_connect_once_per_generation(make_rig):
    rig = make_rig()
    await rig.run(mark(rig.driver, "first"))
    await rig.run(mark(rig.driver, "second"))
    assert rig.driver.calls.count("on_connect") == 1
    rig.device.gone = True  # a replug: the old descriptor stays dead
    rig.device.gone = False
    assert await rig.run(query("source.voltage")) == "5"
    assert rig.worker.state.generation == 2
    await rig.run(mark(rig.driver, "third"))
    calls = [c for c in rig.driver.calls if c != "collect_errors"]
    assert calls == [
        "identify",
        "on_connect",
        "first",
        "second",
        "identify",
        "on_connect",
        "third",
    ]
    assert rig.worker.state.generation == 2


async def test_after_a_failed_on_connect_reads_run_and_writes_are_refused(make_rig):
    rig = make_rig()
    failures = [ValueError("the cap didn't read back")] * 4

    def flaky_on_connect(ctx):
        if failures:
            raise failures.pop()

    def standing() -> list[str]:
        return [n for n in rig.worker.state.notices if "on_connect hasn't" in n]

    rig.driver.hooks["on_connect"] = flaky_on_connect
    # Read-only calls run, with a note that the set-up didn't complete.
    for _ in range(2):
        result = await rig.run(lambda ctx: Noted("read"))
        assert result.value == "read"
        assert any("on_connect" in n and "read back" in n for n in result.notes)
    assert len(standing()) == 1  # one standing notice, journaled once
    journaled = [
        r
        for r in rig.journal.recent_audit(100)
        if r["type"] == "notice" and "on_connect" in r["detail"].get("notice", "")
    ]
    assert len(journaled) == 1
    # A writing call retries on_connect first, and is refused when it fails again,
    # naming what still turns the outputs off (ledger L310).
    for _ in range(2):
        with pytest.raises(Refused, match="read back") as refused:
            await rig.run(mark(rig.driver, "write"), authority=PROMPT, writes=True)
        assert (
            "Try bench_safe to stop all switchable outputs. Check that they read off"
            in refused.value.reason
        )
    # Once it succeeds, writing calls run, it isn't run again, and the notice goes.
    await rig.run(mark(rig.driver, "write"), authority=PROMPT, writes=True)
    await rig.run(mark(rig.driver, "again"), authority=PROMPT, writes=True)
    calls = [c for c in rig.driver.calls if c != "collect_errors"]
    assert calls == ["identify"] + ["on_connect"] * 5 + ["write", "again"]
    assert standing() == []
    assert rig.worker.state.generation == 1


async def test_a_failed_on_connect_notice_goes_with_its_connection(make_rig):
    rig = make_rig()

    def on_connect_fails(ctx):
        raise ValueError("the cap didn't read back")

    rig.driver.hooks["on_connect"] = on_connect_fails
    await rig.run(lambda ctx: None)
    assert any("on_connect hasn't" in n for n in rig.worker.state.notices)
    rig.device.gone = True
    with pytest.raises(DeviceGone):
        await rig.run(query("source.voltage"))
    assert not any("on_connect hasn't" in n for n in rig.worker.state.notices)


async def test_on_connect_writes_are_the_workers_own(make_rig):
    rig = make_rig()

    def install_a_cap(ctx):
        ctx.send("system.local")  # stands in for the 2230's cap writes

    rig.driver.hooks["on_connect"] = install_a_cap
    await rig.run(query("source.voltage"), authority=PROMPT, writes=True)
    # The caller wrote nothing: its lease isn't extended for the worker's writes.
    assert rig.calls_to("finished") == [("finished", "token-a", "supply", False)]
    sessions = {
        r["command"]: r["session_id"]
        for r in rig.journal.recent_audit(100)
        if r["type"] == "command"
    }
    assert sessions == {
        "*IDN?": None,
        "SYSTEM:LOCAL": None,
        "VOLTAGE?": public_id("token-a"),
    }


async def test_ensure_identified_returns_the_generation(make_rig):
    rig = make_rig()
    assert await rig.worker.ensure_identified() == 1
    assert rig.driver.calls[:2] == ["identify", "on_connect"]
    assert await rig.worker.ensure_identified() == 1
    assert rig.driver.calls.count("identify") == 1
    assert rig.calls_to("admit") == []
    rig.device.gone = True
    rig.device.gone = False
    assert await rig.run(query("source.voltage")) == "5"
    assert await rig.worker.ensure_identified() == 2


# Unplugged or power-cycled (Review Focus 2)


async def test_device_gone_after_commit(make_rig):
    rig = make_rig()
    await rig.initialize()
    assert rig.worker.state.snapshot is not None

    def fn(ctx):
        op_id = ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        ctx.unit.turned_on_by = {"CH1": op_id}
        rig.device.gone = True  # unplugged at the point of no return
        ctx.send("output.state", {"state": True})

    with pytest.raises(DeviceGone) as raised:
        await rig.run(fn, authority=PROMPT, writes=True)
    [op] = rig.journal.operations()
    assert op["status"] == "unknown"
    assert op["generation"] == 1
    state = rig.worker.state
    assert state.health is Health.ABSENT and not state.connected
    assert state.snapshot is None and state.snapshot_at is None
    assert state.turned_on_by == {} and state.off_verified is False
    assert raised.value.fault.usb_path == USB_PATH
    sent_before = list(rig.device.received)

    rig.device.gone = False
    await rig.run(lambda ctx: None)
    assert state.generation == 2
    assert rig.calls_to("on_generation")[-1] == ("on_generation", "supply", 2)
    assert state.snapshot is None
    assert rig.device.received[len(sent_before) :] == [b"*IDN?\n"]
    assert b"OUTPUT ON\n" not in rig.device.received  # never sent, never replayed
    assert state.health is Health.OK


async def test_device_gone_during_a_sequence_is_reported(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.device.gone = True
    with pytest.raises(DeviceGone) as raised:
        await rig.run(query("source.voltage"))
    fault = raised.value.fault
    assert isinstance(fault, TransportFault)
    assert (fault.unit, fault.node, fault.usb_path) == ("supply", NODE, USB_PATH)
    assert fault.command == "VOLTAGE?"
    assert "next call opens it again" in fault.tried
    assert "USB cable" in fault.next_step
    notes = "\n".join(raised.value.__notes__)
    for part in ("supply", NODE, USB_PATH, "VOLTAGE?", fault.next_step):
        assert part in notes
    assert rig.worker.state.health is Health.ABSENT


async def test_an_absent_device_is_reported_at_open(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.device.gone = True
    with pytest.raises(DeviceGone):
        await rig.run(query("source.voltage"))
    with pytest.raises(DeviceGone) as raised:  # still unplugged: the open fails
        await rig.run(query("source.voltage"))
    fault = raised.value.fault
    assert fault.command is None and fault.usb_path == USB_PATH  # the last known path
    assert rig.worker.state.health is Health.ABSENT
    assert rig.worker.state.generation == 1


async def test_a_discovery_error_at_open_is_caught(make_rig):
    def two_matches():
        raise DiscoveryError("2 USBTMC devices match 05e6:2230 serial '1234567'")

    rig = make_rig(open_transport=two_matches)
    with pytest.raises(DiscoveryError) as raised:
        await rig.run(lambda ctx: None)
    assert isinstance(raised.value.fault, TransportFault)
    state = rig.worker.state
    assert state.health is Health.ABSENT and "2 USBTMC devices" in state.health_reason
    with pytest.raises(DiscoveryError):  # the worker still serves
        await rig.run(lambda ctx: None)


# Ambiguous I/O and recovery


async def test_no_io_after_ambiguity_but_recover(make_rig):
    driver = FakeDriver(idn_query="common.idn", error_query="system.error")

    def recover(ctx, error):
        ctx.transport.clear(ctx.deadline)
        ctx.query("common.idn")
        return Health.OK

    driver.hooks["recover"] = recover
    rig = make_rig(driver=driver)
    await rig.initialize()
    port = rig.ports[-1]
    writes_before = len(port.writes)

    def fn(ctx):
        try:
            ctx.query("instrument.combine")  # never answered: the device wedges
        finally:
            with ctx.cleanup():
                ctx.send("system.local")

    with pytest.raises(AmbiguousIO) as raised:
        await rig.run(fn)
    assert port.writes[writes_before:] == [b"INSTRUMENT:COMBINE?\n", b"*IDN?\n"]
    assert port.clear_calls == 1 and port.stb_calls == 0
    assert driver.recovered == [raised.value]
    assert driver.calls[-2:] == ["collect_errors", "recover"]  # no collection after it
    assert rig.worker.state.health is Health.OK
    assert any("clean-up skipped" in note for note in raised.value.__notes__)
    # Recovered, the unit serves the next call on the same connection.
    assert await rig.run(query("source.voltage")) == "5"
    assert rig.worker.state.generation == 1


@pytest.mark.parametrize("safe_waiting", [False, True])
async def test_a_queued_turn_off_skips_the_kernel_log(make_rig, safe_waiting):
    """Final review F27 (ledger L238): the kernel-log read for a fault's report runs
    journalctl on the worker's thread, for up to JOURNALCTL_TIMEOUT_S. With a
    turn-off (a SAFE item, such as bench_safe) queued behind the faulting call, it is
    skipped, so the turn-off isn't kept waiting; the report says why."""
    seen = []
    rig = make_rig(
        kernel_log=lambda usb_path, since: seen.append(usb_path) or ["usb 1-8.4: reset"]
    )
    rig.driver.hooks["recover"] = lambda ctx, error: Health.QUARANTINED
    await rig.initialize()
    reached, release = threading.Event(), threading.Event()

    def held_then_lost(ctx):
        reached.set()
        assert release.wait(WAIT_S)
        return ctx.query("instrument.combine")  # never answered

    call = asyncio.create_task(rig.run(held_then_lost))
    await wait_for(reached)
    if safe_waiting:
        safe = asyncio.create_task(rig.safe(writing_emergency_off(verified=True)))
        await wait_until(lambda: rig.worker.state.queued == 1)
    release.set()
    with pytest.raises(AmbiguousIO) as raised:
        await call
    lines = raised.value.fault.kernel_lines
    if safe_waiting:
        assert seen == []
        [line] = lines
        assert "a turn-off is waiting" in line
        assert await safe == "off"
    else:
        assert seen == [USB_PATH]
        assert lines == ("usb 1-8.4: reset",)


async def test_ambiguous_io_carries_kernel_lines(make_rig):
    lines = [
        "2026-12-10T09:00:00+0000 labhost kernel: usb 1-8.4: reset high-speed USB device number 7 using xhci_hcd",
        "2026-12-10T09:00:00+0000 labhost kernel: hub 1-8:1.0: port 4 disabled by hub (EMI?), re-enabling...",
        "2026-12-10T09:00:01+0000 labhost kernel: usb 1-8.40: new full-speed USB device number 9 using xhci_hcd",
        "2026-12-10T09:00:01+0000 labhost kernel: usb 1-8.6: reset high-speed USB device number 3 using xhci_hcd",
        "2026-12-10T09:00:02+0000 labhost kernel: usbtmc 1-8.4:1.0: usbtmc_read: unable to read data, error -110",
    ]
    journal = "\n".join(lines)
    argvs, seen = [], []

    def kernel_log(usb_path, since):
        seen.append((usb_path, since))
        return kernel_lines(
            usb_path, since, run=lambda argv: argvs.append(argv) or journal
        )

    rig = make_rig(kernel_log=kernel_log)
    rig.driver.hooks["recover"] = lambda ctx, error: Health.QUARANTINED
    await rig.initialize()
    with pytest.raises(AmbiguousIO) as raised:
        await rig.run(query("instrument.combine"))
    fault = raised.value.fault
    assert fault.kernel_lines == (lines[0], lines[1], lines[4])
    notes = raised.value.__notes__
    assert all(any(line in note for note in notes) for line in fault.kernel_lines)
    assert not any("1-8.40" in note or "1-8.6" in note for note in notes)
    [(usb_path, since)] = seen
    assert usb_path == USB_PATH
    assert abs(since - time.time()) < 5  # a wall-clock time, not the fake monotonic
    [argv] = argvs
    assert argv[argv.index("--since") + 1] == f"@{math.floor(since)}"
    assert fault.command == "INSTRUMENT:COMBINE?"
    assert "quarantined" in fault.tried
    assert "bench_safe" in fault.next_step
    assert (fault.node, fault.hub) == (NODE, "1-8")


async def test_ambiguity_in_error_collection_recovers_and_keeps_the_result(make_rig):
    driver = FakeDriver(idn_query="common.idn", error_query="instrument.combine")
    rig = make_rig(driver=driver)
    result = await rig.run(query("source.voltage"))
    assert result == "5"  # a plain string can't carry notes, so they're logged
    assert driver.calls[-2:] == ["collect_errors", "recover"]
    assert rig.ports[-1].clear_calls == 1
    assert rig.worker.state.health is Health.OK


async def test_after_a_commit_an_ambiguity_makes_the_outcome_unknown(make_rig):
    rig = make_rig()

    def fn(ctx):
        ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)
        try:
            ctx.query("instrument.combine")
        except AmbiguousIO:
            pass  # a sequence that swallows it still can't claim "done"
        ctx.set_outcome("done")

    await rig.run(fn, authority=PROMPT, writes=True)
    [op] = rig.journal.operations()
    assert op["status"] == "unknown"
    assert "AmbiguousIO" in op["outcome_detail"]["error"]


async def test_commit_refuses_on_a_poisoned_transport(make_rig):
    rig = make_rig()
    rig.driver.hooks["recover"] = lambda ctx, error: Health.QUARANTINED

    def fn(ctx):
        try:
            ctx.query("instrument.combine")
        except AmbiguousIO:
            ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)

    with pytest.raises(Refused, match="recovery"):
        await rig.run(fn, authority=PROMPT, writes=True)
    assert rig.journal.operations() == []


async def test_a_failing_recover_quarantines(make_rig):
    rig = make_rig()

    def recover_breaks(ctx, error):
        raise RuntimeError("bug in recover")

    rig.driver.hooks["recover"] = recover_breaks
    with pytest.raises(AmbiguousIO):
        await rig.run(query("instrument.combine"))
    state = rig.worker.state
    assert state.health is Health.QUARANTINED and not state.connected


async def test_quarantined_unit_refuses_but_safe_passes(make_rig):
    rig = make_rig()
    await rig.initialize()
    await rig.quarantine()
    state = rig.worker.state
    assert not state.connected  # closed: a bench_safe item reopens it afresh
    with pytest.raises(UnitUnavailable) as raised:
        await rig.run(lambda ctx: None)
    assert raised.value.state is state
    assert re.fullmatch(
        r"supply is quarantined since \d\d:\d\d:\d\d: .*INSTRUMENT:COMBINE\?.*;"
        r" call bench_safe.*",
        str(raised.value),
    ), str(raised.value)
    assert state.health_since is not None and "test call" in state.health_reason
    with pytest.raises(ValueError, match="allow_unhealthy"):
        await rig.run(lambda ctx: None, allow_unhealthy=True)
    assert await rig.safe() == "off"
    assert state.health is Health.OK  # it verified every output off


async def test_a_quarantined_unit_refuses_at_submit_while_the_worker_is_busy(
    make_rig,
):
    rig = make_rig()
    await rig.initialize()
    await rig.quarantine()
    reached, release = threading.Event(), threading.Event()

    def held_safe(ctx):
        reached.set()
        assert release.wait(WAIT_S)
        return rig.driver.emergency_off(ctx)

    safe = asyncio.create_task(rig.safe(held_safe))
    await wait_for(reached)
    with pytest.raises(UnitUnavailable, match="quarantined"):  # at once, not queued
        await rig.run(lambda ctx: None)
    assert rig.worker.state.queued == 0
    release.set()
    assert await safe == "off"
    assert [r for r in rig.journal.recent_audit(100) if r["type"] == "refused"] == []


async def test_an_item_queued_before_the_quarantine_is_refused_at_dequeue(make_rig):
    rig = make_rig()
    rig.driver.hooks["recover"] = lambda ctx, error: Health.QUARANTINED
    await rig.initialize()
    reached, release = threading.Event(), threading.Event()

    def wedge(ctx):
        reached.set()
        assert release.wait(WAIT_S)
        ctx.query("instrument.combine")

    ran = []
    first = asyncio.create_task(rig.run(wedge))
    await wait_for(reached)
    queued = asyncio.create_task(rig.run(lambda ctx: ran.append("ran")))
    await wait_until(lambda: rig.worker.state.queued == 1)
    release.set()
    with pytest.raises(AmbiguousIO):
        await first
    with pytest.raises(UnitUnavailable, match="quarantined"):
        await queued
    assert ran == []
    [refusal] = [r for r in rig.journal.recent_audit(100) if r["type"] == "refused"]
    assert refusal["detail"]["stage"] == "health"


async def test_quarantine_survives_reopen(make_rig):
    rig = make_rig()
    await rig.initialize()
    await rig.quarantine()
    state = rig.worker.state
    rig.device.gone = True
    with pytest.raises(DeviceGone):  # bench_safe finds it unplugged
        await rig.safe()
    assert state.health is Health.QUARANTINED
    assert any("stays quarantined" in notice for notice in state.notices)
    rig.device.gone = False
    with pytest.raises(UnitUnavailable, match="quarantined"):
        await rig.run(lambda ctx: None)
    # A bench_safe that reopens it but can't verify the outputs off doesn't end it.
    rig.driver.hooks["emergency_off"] = lambda ctx: "unknown"
    assert await rig.safe() == "unknown"
    assert state.generation == 2 and state.health is Health.QUARANTINED
    with pytest.raises(UnitUnavailable, match="quarantined"):
        await rig.run(lambda ctx: None)


@pytest.mark.parametrize(
    ("set_aside", "lost"),
    [(False, "silent"), (False, "unplugged"), (True, "silent")],
    ids=["silent", "unplugged", "silent, set aside before"],
)
async def test_only_a_quarantine_from_before_bench_safe_outlasts_a_loss_in_it(
    make_rig, set_aside, lost
):
    """bench_safe's second attempt finds the unit gone. It is absent, like any other
    lost unit, unless it was set aside before this bench_safe began."""
    rig = make_rig()
    await rig.initialize()
    if set_aside:
        await rig.quarantine()

    def nothing_answers(ctx, error):  # what a driver's recover can find
        raise DeviceGone("nothing answers")

    def turning_off(ctx):
        if ctx.identity_delegated:
            rig.device.gone = lost == "unplugged"
            ctx.transport.clear(ctx.deadline)
        ctx.query("instrument.combine")  # never answered

    rig.driver.hooks["recover"] = nothing_answers
    with pytest.raises(TransportError):
        await rig.safe(turning_off)
    state = rig.worker.state
    assert state.snapshot is None and not state.off_verified
    rig.device.gone = rig.device.stalled = False
    before = len(rig.driver.calls)
    if set_aside:
        assert state.health is Health.QUARANTINED
        with pytest.raises(UnitUnavailable, match="quarantined"):
            await rig.run(lambda ctx: None)
        return
    assert state.health is Health.ABSENT
    await rig.run(mark(rig.driver, "next call"))
    assert rig.driver.calls[before:][:3] == ["identify", "on_connect", "next call"]


async def test_safe_item_on_a_quarantined_unit_skips_identify_and_on_connect(
    make_rig,
):
    rig = make_rig()
    await rig.initialize()
    await rig.quarantine()
    # The quarantine closed the descriptor, so the replug isn't noticed by the
    # worker: what it shows is that bench_safe works on the re-enumerated device,
    # through a port opened on its new USB connection.
    connection = rig.device.connection
    rig.device.gone = True  # unplugged and plugged back in
    rig.device.gone = False
    assert rig.device.connection == connection + 1
    ports_before = len(rig.ports)
    mark_at = len(rig.driver.calls)
    assert await rig.safe() == "off"
    assert rig.driver.calls[mark_at:] == ["emergency_off", "collect_errors"]
    [port] = rig.ports[ports_before:]  # one new port, on the new connection
    assert port.clear_calls == 1 and not port._closed
    assert all(old._closed for old in rig.ports[:ports_before])
    state = rig.worker.state
    assert state.health is Health.OK and state.generation == 2
    # The next normal item identifies, then runs on_connect once.
    mark_at = len(rig.driver.calls)
    await rig.run(mark(rig.driver, "normal"))
    await rig.run(mark(rig.driver, "again"))
    calls = [c for c in rig.driver.calls[mark_at:] if c != "collect_errors"]
    assert calls == ["identify", "on_connect", "normal", "again"]


async def test_safe_item_on_a_healthy_unit_defers_on_connect(make_rig):
    rig = make_rig()
    await rig.safe(mark(rig.driver, "safe"))
    await rig.run(mark(rig.driver, "normal"))
    calls = [c for c in rig.driver.calls if c != "collect_errors"]
    assert calls == ["identify", "safe", "on_connect", "normal"]


async def test_wedged_unit_retries_one_reopen(make_rig):
    rig = make_rig()
    rig.driver.hooks["recover"] = lambda ctx, error: Health.WEDGED
    await rig.initialize()
    with pytest.raises(AmbiguousIO):
        await rig.run(query("instrument.combine"))
    state = rig.worker.state
    assert state.health is Health.WEDGED and not state.connected
    since = state.health_since
    # The device is still stalled: the reopen's identity check wedges again.
    opened = len(rig.transports)
    with pytest.raises(UnitUnavailable, match="supply is wedged since") as raised:
        await rig.run(lambda ctx: None)
    assert len(rig.transports) == opened + 1  # one reopen attempt
    assert isinstance(raised.value.__cause__, AmbiguousIO)
    assert state.health is Health.WEDGED and state.health_since == since
    assert not state.connected
    # The device comes back by itself: the next call's one attempt succeeds.
    rig.device.stalled = False
    await rig.run(mark(rig.driver, "normal"))
    assert len(rig.transports) == opened + 2
    assert state.health is Health.OK
    assert rig.driver.calls[-3:] == ["on_connect", "normal", "collect_errors"]


async def test_a_new_generation_never_shows_the_old_connections_state(make_rig):
    """bench_status reads the cached state without the worker's lock (final review
    G8). So a new connection drops what was cached about the old one, its snapshot,
    when that was read, the verified off and the outputs this service turned on,
    before it bumps the generation: a reader who sees the new generation sees none
    of the old. A wedged unit's close keeps them until its reopen, so the reopen
    drops them here; the state records what a reader sees as its generation
    changes."""
    rig = make_rig()
    rig.driver.hooks["recover"] = lambda ctx, error: Health.WEDGED
    await rig.initialize()
    with pytest.raises(AmbiguousIO):
        await rig.run(query("instrument.combine"))
    state = rig.worker.state
    assert state.health is Health.WEDGED and not state.connected
    generation = state.generation
    # What the old connection left cached.
    state.snapshot = {"master": True}
    state.snapshot_at = 1.0
    state.off_verified = True
    state.turned_on_by = {"CH1": "an op ID"}
    seen: list[tuple] = []

    class Watched(type(state)):
        def __setattr__(self, name, value):
            if name == "generation" and value != self.generation:
                seen.append(
                    (
                        value,
                        self.snapshot,
                        self.snapshot_at,
                        self.off_verified,
                        self.turned_on_by,
                    )
                )
            super().__setattr__(name, value)

    state.__class__ = Watched
    rig.device.stalled = False
    await rig.run(lambda ctx: None)
    assert state.health is Health.OK
    assert seen == [(generation + 1, None, None, False, {})]


async def wedge_with(rig: Rig, health: Health) -> None:
    """Make the unit QUARANTINED or WEDGED, with its transport closed."""
    if health is Health.QUARANTINED:
        await rig.quarantine()
        return
    rig.driver.hooks["recover"] = lambda ctx, error: Health.WEDGED
    with pytest.raises(AmbiguousIO):
        await rig.run(query("instrument.combine"))
    del rig.driver.hooks["recover"]
    assert rig.worker.state.health is Health.WEDGED


@pytest.mark.parametrize("health", [Health.QUARANTINED, Health.WEDGED])
async def test_bench_safe_retries_after_one_that_couldnt_verify_off(make_rig, health):
    rig = make_rig()
    await rig.initialize()
    await wedge_with(rig, health)
    state = rig.worker.state
    rig.driver.hooks["emergency_off"] = writing_emergency_off(verified=False)
    assert await rig.safe() == "unknown"
    assert state.health is health and state.connected  # left open, unidentified
    rig.driver.hooks["emergency_off"] = writing_emergency_off(verified=True)
    received = len(rig.device.received)
    assert await rig.safe() == "off"
    assert rig.device.received[received:] == [b"*IDN?\n", b"OUTPUT OFF\n"]
    assert state.health is Health.OK
    assert rig.device.received.count(b"OUTPUT OFF\n") == 2


async def test_bench_safe_retries_after_one_that_overran_its_deadline(make_rig):
    rig = make_rig()
    await rig.initialize()
    await rig.quarantine()

    def overrun(ctx):
        ctx.transport.clear(ctx.deadline)
        ctx.query("common.idn")
        rig.clock.now += 100  # past the deadline: the write isn't sent
        ctx.send("output.state", {"state": False})

    rig.driver.hooks["emergency_off"] = overrun
    with pytest.raises(DeadlineExceeded):
        await rig.safe()
    assert rig.worker.state.connected
    rig.driver.hooks["emergency_off"] = writing_emergency_off(verified=True)
    assert await rig.safe() == "off"
    assert rig.worker.state.health is Health.OK


async def test_bench_safe_retries_after_one_whose_caller_left_after_the_open(
    make_rig,
):
    reached, release = threading.Event(), threading.Event()
    hold = []

    def held_open(unit, generation):
        if hold:
            reached.set()
            assert release.wait(WAIT_S)

    rig = make_rig(on_generation=held_open)
    await rig.initialize()
    await rig.quarantine()
    rig.driver.hooks["emergency_off"] = writing_emergency_off(verified=True)
    hold.append(True)
    first = asyncio.create_task(rig.safe())
    await wait_for(reached)  # bench_safe has opened the unit
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first  # the item is marked cancelled before the worker goes on
    hold.clear()
    release.set()
    await rig.idle()
    state = rig.worker.state
    assert state.connected and state.health is Health.QUARANTINED
    assert "emergency_off" not in rig.driver.calls  # it never got that far
    assert await rig.safe() == "off"
    assert state.health is Health.OK


def turning_off(ctx):
    """bench_safe's sequence as Task 19 dispatches it: emergency_off's shape (clear,
    its own identity check, then the write) where the worker delegated identity,
    otherwise make_safe's (the write alone, the worker having identified it)."""
    if ctx.identity_delegated:
        ctx.transport.clear(ctx.deadline)
        ctx.query("common.idn")
    ctx.send("output.state", {"state": False})
    ctx.unit.off_verified = True
    return Noted("off")


async def leave_a_stale_connection(rig: Rig, health: Health) -> None:
    """Leave the unit ``health`` with its transport open, then replug the device, so
    the open descriptor is on the old USB connection (ruling: Task 19's in-item
    reopen). A quarantined or wedged unit keeps its transport open after a bench_safe
    that couldn't verify the outputs off."""
    await rig.initialize()
    if health is not Health.OK:
        await wedge_with(rig, health)
        rig.driver.hooks["emergency_off"] = writing_emergency_off(verified=False)
        assert await rig.safe() == "unknown"
        del rig.driver.hooks["emergency_off"]
    state = rig.worker.state
    assert state.connected and state.health is health
    rig.device.gone = True  # unplugged and plugged back in
    rig.device.gone = False


@pytest.mark.parametrize("health", [Health.OK, Health.QUARANTINED, Health.WEDGED])
async def test_bench_safe_reopens_a_stale_connection_once(make_rig, health):
    """Controller ruling (carried from Task 12): a bench_safe item that meets
    DeviceGone on a connection opened before it (a USB replug since) reopens once
    within the item and goes on, so one bench_safe turns the outputs off; identity
    still comes first on the new connection: the worker's on a healthy unit, the
    driver's (after its clear) on a quarantined or wedged one."""
    rig = make_rig()
    await leave_a_stale_connection(rig, health)
    state = rig.worker.state
    generation = state.generation
    opened = len(rig.transports)
    received = len(rig.device.received)
    result = await rig.safe(turning_off)
    assert result.value == "off"
    assert len(rig.transports) == opened + 1  # one reopen
    assert state.generation == generation + 1
    assert rig.calls_to("on_generation")[-1] == (
        "on_generation",
        "supply",
        generation + 1,
    )
    # Nothing reached the device on the stale descriptor; on the new one, identity
    # came before the write.
    assert rig.device.received[received:] == [b"*IDN?\n", b"OUTPUT OFF\n"]
    if health is Health.OK:
        assert "identify" in rig.driver.calls  # the worker's
    else:
        assert rig.ports[-1].clear_calls == 1  # the clear went to the new connection
    assert any("is trying to reopen it once" in note for note in result.notes)
    assert state.health is Health.OK and state.connected
    # on_connect waits for the next item that isn't bench_safe's. The connection is
    # identified already: by the worker, or by the driver's own accepted *IDN?.
    mark_at = len(rig.driver.calls)
    await rig.run(mark(rig.driver, "normal"))
    calls = [c for c in rig.driver.calls[mark_at:] if c != "collect_errors"]
    assert calls == ["on_connect", "normal"]


async def test_a_delegated_write_needs_an_accepted_identity(make_rig):
    """Delegation routes bench_safe to the driver's emergency_off, which identifies
    before its first write (ledger ruling R1); it doesn't lift the write gate."""
    rig = make_rig()
    await leave_a_stale_connection(rig, Health.QUARANTINED)

    def unidentified_off(ctx):
        assert ctx.identity_delegated
        ctx.transport.clear(ctx.deadline)
        ctx.send("output.state", {"state": False})

    received = len(rig.device.received)
    with pytest.raises(Refused, match="identity"):
        await rig.safe(unidentified_off)
    assert rig.device.received[received:] == []  # reopened, cleared, wrote nothing
    assert rig.worker.state.identity is None
    # With its own identity check first, the same turn-off goes through.
    assert await rig.safe(writing_emergency_off(verified=True)) == "off"
    assert rig.device.received[received:] == [b"*IDN?\n", b"OUTPUT OFF\n"]
    assert rig.worker.state.health is Health.OK


async def test_bench_safe_reopens_only_once_and_reports_a_device_still_gone(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.device.gone = True  # unplugged, and not back
    opened = len(rig.transports)
    with pytest.raises(DeviceGone) as raised:
        await rig.safe(turning_off)
    assert len(rig.transports) == opened + 1  # the one reopen, which failed
    state = rig.worker.state
    assert state.health is Health.ABSENT and not state.connected
    notes = "\n".join(raised.value.__notes__)
    assert "is trying to reopen it once" in notes
    assert "next step:" in notes  # the fault report


def reopen_notices(rig: Rig) -> list[str]:
    return [
        r["detail"]["notice"]
        for r in rig.journal.recent_audit(500)
        if r["type"] == "notice"
        and "is trying to reopen it once" in r["detail"].get("notice", "")
    ]


@pytest.mark.parametrize("health", [Health.OK, Health.QUARANTINED])
async def test_bench_safe_journals_its_reopen(make_rig, health):
    """Review round 1 of Task 19 (R46): the in-item reopen is in the audit log as a
    notice, not only in the result's notes and the service log. A healthy unit never
    passes through ABSENT, so no health change records it."""
    rig = make_rig()
    await leave_a_stale_connection(rig, health)
    result = await rig.safe(turning_off)
    assert result.value == "off"
    [notice] = reopen_notices(rig)
    assert "supply" in notice and "bench_safe" in notice
    assert notice not in rig.worker.state.notices  # an event, not a standing notice


async def test_a_failed_reopen_reports_the_command_the_stale_connection_lost(
    make_rig,
):
    """Review round 1 of Task 19 (R46): when the one reopen fails too, the fault
    report still names the command in flight when the stale connection failed."""
    rig = make_rig()
    await rig.initialize()
    rig.device.gone = True  # unplugged, and not back
    with pytest.raises(DeviceGone) as raised:
        await rig.safe(turning_off)
    notes = "\n".join(raised.value.__notes__)
    assert "command in flight: OUTPUT OFF" in notes
    assert raised.value.fault.command == "OUTPUT OFF"
    assert len(reopen_notices(rig)) == 1


async def test_bench_safe_does_not_reopen_a_connection_it_opened(make_rig):
    """A device lost on the connection the item opened itself is gone: no retry."""
    rig = make_rig()
    await rig.initialize()
    await rig.quarantine()  # closes the transport
    calls = []

    def lost_on_the_new_connection(ctx):
        calls.append("ran")
        rig.device.gone = True
        return turning_off(ctx)

    with pytest.raises(DeviceGone):
        await rig.safe(lost_on_the_new_connection)
    assert calls == ["ran"]
    assert rig.worker.state.health is Health.QUARANTINED


@pytest.mark.parametrize("route", ["none", "prompt", "arming"])
async def test_only_a_route_none_item_reopens(make_rig, route):
    rig = make_rig()
    await leave_a_stale_connection(rig, Health.OK)
    opened = len(rig.transports)
    received = len(rig.device.received)
    calls = len(rig.driver.calls)
    state = rig.worker.state
    authority = Authority(
        READER.session,
        READER.label,
        route,
        grant_id="grant" if route == "arming" else None,
    )

    def write(ctx):
        ctx.send("source.voltage", {"volts": 1})
        return ctx.unit.generation

    if route == "none":
        assert await rig.run(write, authority=authority, writes=True) == 2
        assert len(rig.transports) == opened + 1
        assert rig.device.received[received:] == [b"*IDN?\n", b"VOLTAGE 1\n"]
        assert rig.driver.calls[calls:] == ["identify", "on_connect", "collect_errors"]
        assert state.health is Health.OK and state.identity is not None
        return

    with pytest.raises(DeviceGone):
        await rig.run(write, authority=authority, writes=True)
    assert len(rig.transports) == opened
    assert rig.device.received[received:] == []
    assert state.health is Health.ABSENT


async def test_a_route_none_item_does_not_reopen_a_connection_it_opened(make_rig):
    def unplug_on_open(unit, generation):
        rig.device.gone = True  # lose the new connection before its first send

    rig = make_rig(on_generation=unplug_on_open)
    with pytest.raises(DeviceGone) as raised:
        await rig.run(query("source.voltage"), authority=READER)
    assert len(rig.transports) == 1
    assert reopen_notices(rig) == []
    assert raised.value.fault.command == "*IDN?"
    state = rig.worker.state
    assert state.health is Health.ABSENT and not state.connected


async def test_a_call_that_sent_something_is_not_retried(make_rig):
    rig = make_rig()
    await rig.initialize()
    received = len(rig.device.received)

    def write_then_query(ctx):
        ctx.send("source.voltage", {"volts": 1})
        if ctx.unit.generation == 1:
            rig.device.gone = True
            rig.device.gone = False
        ctx.query("source.voltage")

    with pytest.raises(DeviceGone):
        await rig.run(write_then_query, writes=True)
    assert len(rig.transports) == 1
    assert rig.device.received[received:] == [b"VOLTAGE 1\n"]
    assert await rig.run(query("source.voltage")) == "5"
    assert rig.worker.state.generation == 2
    assert rig.device.received[received:] == [b"VOLTAGE 1\n", b"*IDN?\n", b"VOLTAGE?\n"]


async def test_a_reopened_call_that_fails_again_reports_the_device_gone(make_rig):
    def replug_again(unit, generation):
        if generation == 2:
            rig.device.gone = True
            rig.device.gone = False

    rig = make_rig(on_generation=replug_again)
    await leave_a_stale_connection(rig, Health.OK)
    with pytest.raises(DeviceGone) as raised:
        await rig.run(query("source.voltage"))
    assert len(rig.transports) == 2
    assert len(reopen_notices(rig)) == 1
    assert raised.value.fault.command == "*IDN?"
    state = rig.worker.state
    assert state.health is Health.ABSENT and not state.connected
    assert await rig.run(query("source.voltage")) == "5"
    assert state.generation == 3


async def test_a_query_sent_before_the_device_went_is_not_replayed(
    make_rig, monkeypatch
):
    rig = make_rig()
    await rig.initialize()
    read = rig.ports[-1].read
    received = len(rig.device.received)

    def replug_before_reply(size):
        rig.device.gone = True
        rig.device.gone = False
        return read(size)

    monkeypatch.setattr(rig.ports[-1], "read", replug_before_reply)
    with pytest.raises(DeviceGone) as raised:
        await rig.run(query("source.voltage"))
    assert raised.value.fault.command == "VOLTAGE?"
    assert len(rig.transports) == 1
    assert rig.device.received[received:] == [b"VOLTAGE?\n"]
    await rig.run(lambda ctx: None)
    assert rig.worker.state.generation == 2
    assert rig.device.received[received:] == [b"VOLTAGE?\n", b"*IDN?\n"]


async def test_a_hand_back_after_a_replug_opens_nothing(make_rig):
    rig = make_rig()
    await rig.initialize()
    received = len(rig.device.received)

    def replug_while_remote(ctx):
        rig.device.gone = True
        rig.device.gone = False
        ctx.record_remote("held")  # the worker queues a hand-back when this item ends

    await rig.run(replug_while_remote)
    await rig.idle()
    assert rig.driver.calls.count("hand_back") == 1
    assert len(rig.transports) == 1
    assert reopen_notices(rig) == []
    assert rig.device.received[received:] == []
    state = rig.worker.state
    assert state.health is Health.ABSENT and not state.connected
    assert state.last_error.startswith("hand-back: DeviceGone:")


async def test_identity_delegated_only_for_bench_safe_on_an_unhealthy_unit(make_rig):
    rig = make_rig()
    await rig.initialize()
    seen = []
    await rig.run(lambda ctx: seen.append(ctx.identity_delegated))
    await rig.safe(lambda ctx: seen.append(ctx.identity_delegated))
    await rig.quarantine()
    await rig.safe(lambda ctx: seen.append(ctx.identity_delegated))
    assert seen == [False, False, True]


# Draining: bench_safe still runs (ruling R36: turning off is never blocked by a
# condition that isn't a safety problem)


async def test_bench_safe_runs_while_draining(make_rig):
    rig = make_rig()
    await rig.initialize()
    reached, release = threading.Event(), threading.Event()

    def held(ctx):
        reached.set()
        assert release.wait(WAIT_S)

    running = asyncio.create_task(rig.run(held))
    await wait_for(reached)
    order = []
    queued_normal = asyncio.create_task(rig.run(lambda ctx: order.append("normal")))
    queued_safe = asyncio.create_task(rig.safe(lambda ctx: order.append("safe 1")))
    await wait_until(lambda: rig.worker.state.queued == 2)
    rig.worker.drain()
    with pytest.raises(UnitUnavailable, match="restarting"):
        await queued_normal  # cancelled by the drain
    with pytest.raises(UnitUnavailable, match="restarting"):
        await rig.run(lambda ctx: order.append("refused"))
    later_safe = asyncio.create_task(rig.safe(lambda ctx: order.append("safe 2")))
    await wait_until(lambda: rig.worker.state.queued == 2)
    release.set()
    await running
    await queued_safe
    await later_safe
    assert order == ["safe 1", "safe 2"]


async def test_bench_safe_queued_during_stop_runs_before_the_worker_ends(make_rig):
    rig = make_rig()
    await rig.initialize()
    reached, release = threading.Event(), threading.Event()

    def held(ctx):
        reached.set()
        assert release.wait(WAIT_S)

    running = asyncio.create_task(rig.run(held))
    await wait_for(reached)
    stopping = asyncio.create_task(rig.worker.stop(drain_s=WAIT_S))
    await wait_until(lambda: rig.worker.draining)
    order = []
    safe = asyncio.create_task(rig.safe(lambda ctx: order.append("safe")))
    await wait_until(lambda: rig.worker.state.queued >= 1)
    release.set()
    await running
    await safe
    assert await stopping is True
    assert order == ["safe"]
    # With no commit outstanding, stop() can return before exit and a turn-off can still run (backlog).
    await wait_until(rig.worker._exited.is_set)
    # Once the worker has stopped, nothing runs, bench_safe's items included.
    with pytest.raises(UnitUnavailable, match="restarting"):
        await rig.safe(lambda ctx: order.append("too late"))
    assert order == ["safe"]


async def test_a_bench_safe_submitted_as_the_stop_marker_is_taken_is_refused(make_rig):
    """Review round 1 of Task 19 (R46), the race ``_end_of_queue`` closes: a bench_safe
    submitted after stop()'s marker has left the queue, but before the worker has
    marked itself stopped, is refused (the service is restarting) instead of waiting
    for ever, and nothing runs after the marker."""
    rig = make_rig()
    await rig.initialize()
    worker = rig.worker
    taken, submitted = threading.Event(), threading.Event()
    real_get = worker._queue.get

    def get(*args, **kwargs):
        entry = real_get(*args, **kwargs)
        if entry[2] is None and not taken.is_set():
            taken.set()  # the marker is out of the queue; the worker isn't stopped
            assert submitted.wait(WAIT_S)
        return entry

    worker._queue.get = get
    # The idle worker is waiting in the real get(); one item brings it back to the
    # loop, whose next get() is this one.
    await rig.run(lambda ctx: None)
    stopping = asyncio.create_task(worker.stop(drain_s=WAIT_S))
    await wait_for(taken)
    ran = []
    late = asyncio.create_task(rig.safe(lambda ctx: ran.append("safe")))
    await wait_until(lambda: worker.state.queued == 1)  # it got into the queue
    submitted.set()
    async with asyncio.timeout(WAIT_S):
        with pytest.raises(UnitUnavailable, match="restarting"):
            await late
        assert await stopping is True
    assert ran == []
    assert worker.state.queued == 0


async def test_stop_counts_a_bench_safe_still_running_as_unfinished(make_rig, caplog):
    """Review round 1 of Task 19 (R46): bench_safe runs during a drain (ruling R36)
    and never commits. One still turning the unit off when the drain time runs out
    is unfinished: stop returns False and says so in the service log, and its
    caller is told the outputs are unknown."""
    rig = make_rig()
    await rig.initialize()
    reached, release = threading.Event(), threading.Event()

    def held(ctx):
        reached.set()
        assert release.wait(WAIT_S)
        return "off"

    safe = asyncio.create_task(rig.safe(held))
    await wait_for(reached)
    caplog.set_level(logging.ERROR, logger="beamfind.workers")
    try:
        assert await rig.worker.stop(drain_s=1.0) is False
    finally:
        release.set()
    with pytest.raises(UnitUnavailable, match="bench_safe") as raised:
        await safe
    assert "unknown" in str(raised.value)
    assert "outputs off" in rig.worker.unfinished  # Task 22: why, for the daemon
    assert "journaled" not in rig.worker.unfinished
    [record] = [
        r
        for r in caplog.records
        if r.name == "beamfind.workers" and "bench_safe" in r.getMessage()
    ]
    assert record.levelno == logging.ERROR


async def test_start_up_racing_an_item_that_loses_the_device_ends_ok(make_rig):
    rig = make_rig()
    reached, release = threading.Event(), threading.Event()

    def held(ctx):
        reached.set()
        assert release.wait(WAIT_S)
        try:
            ctx.query("source.voltage")  # the device is gone: DeviceGone
        finally:
            rig.device.gone = False  # back before start-up opens it

    task = asyncio.create_task(rig.run(held))
    await wait_for(reached)
    rig.worker.initialize()
    rig.device.gone = True
    release.set()
    with pytest.raises(DeviceGone):
        await task
    await rig.idle()
    state = rig.worker.state
    assert state.connected and state.generation == 2
    assert state.health is Health.OK
    await rig.run(
        lambda ctx: ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1),
        authority=PROMPT,
        writes=True,
    )
    [op] = rig.journal.operations()
    assert op["generation"] == 2


async def test_commit_refuses_after_the_device_went_away(make_rig):
    rig = make_rig()

    def fn(ctx):
        rig.device.gone = True
        try:
            ctx.query("source.voltage")
        except DeviceGone:
            ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)

    with pytest.raises(Refused, match="went away"):
        await rig.run(fn, authority=PROMPT, writes=True)
    assert rig.journal.operations() == []
    assert rig.calls_to("authorize") == []


# Health


async def test_health_changes_set_reason_since_and_a_notice(make_rig):
    rig = make_rig()
    await rig.initialize()
    state = rig.worker.state
    assert state.health is Health.OK and state.health_since is not None
    before = time.time()
    rig.device.gone = True
    with pytest.raises(DeviceGone):
        await rig.run(query("source.voltage"))
    assert state.health is Health.ABSENT
    assert before <= state.health_since <= time.time()
    assert "test call" in state.health_reason
    initialized, reopened, absent = [
        r for r in rig.journal.recent_audit(100) if r["type"] == "notice"
    ]
    assert "is trying to reopen it once" in reopened["detail"]["notice"]
    notices = [initialized, absent]
    assert [(n["detail"]["previous"], n["detail"]["health"]) for n in notices] == [
        ("initializing", "ok"),
        ("ok", "absent"),
    ]


def recording_sleep(clock: FakeClock, sleeps: list, received: list | None = None):
    """A fake sleep that records each wait (with how many messages the device had
    received by then) and advances ``clock``."""

    def sleep(seconds: float) -> None:
        sleeps.append((seconds, None if received is None else len(received)))
        clock.sleep(seconds)

    return sleep


async def test_waits_before_first_query_after_an_incomplete_intent(make_rig):
    clock, sleeps = FakeClock(), []
    driver = FakeDriver(idn_query="common.idn", startup_wait_s=0.2)
    received: list = []
    rig = make_rig(
        driver=driver, clock=clock, sleep=recording_sleep(clock, sleeps, received)
    )
    rig.device.received = received
    rig.journal.intent(
        rig.journal.new_op_id(),
        session=None,
        label="earlier run",
        unit="supply",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={"CH1": {"volts": 5.0, "amps": 0.2}},
        detail={},
    )
    await rig.initialize()
    assert sleeps == [(0.2, 0)]  # before the first query
    assert rig.device.received[0] == b"*IDN?\n"
    # Only before the first query: a reopen doesn't wait again.
    rig.device.gone = True
    rig.device.gone = False
    assert await rig.run(query("source.voltage")) == "5"
    assert rig.worker.state.generation == 2
    assert sleeps == [(0.2, 0)]


async def test_no_wait_without_an_incomplete_intent_for_the_unit(make_rig):
    clock, sleeps = FakeClock(), []
    driver = FakeDriver(idn_query="common.idn", startup_wait_s=0.2)
    rig = make_rig(driver=driver, clock=clock, sleep=recording_sleep(clock, sleeps))
    rig.journal.intent(
        rig.journal.new_op_id(),
        session=None,
        label="earlier run",
        unit="scope",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=[],
        values={},
        detail={},
    )
    await rig.initialize()
    assert sleeps == []
    assert rig.worker.state.health is Health.OK


def stamp_messages(rig: Rig) -> list[tuple[float, bytes]]:
    """Record each message the device handles, with the wall time on the rig's clock
    when it got there."""
    stamped: list[tuple[float, bytes]] = []
    handle = rig.device.handle

    def stamping(message: bytes) -> None:
        stamped.append((rig.clock.wall(), message))
        handle(message)

    rig.device.handle = stamping
    return stamped


def busy_notices(rig: Rig) -> list[str]:
    return [
        r["detail"]["notice"]
        for r in rig.journal.recent_audit(100)
        if r["type"] == "notice" and "busy" in r["detail"].get("notice", "")
    ]


async def test_startup_waits_out_a_busy_marker(make_rig, caplog):
    """A run that died inside ctx.busy left its marker: nothing goes to the unit, its
    identity query included, until the marker's time has passed on the worker's wall
    clock (the App's), and the wait is noted."""
    rig = make_rig()
    stamped = stamp_messages(rig)
    until = rig.clock.wall() + 42.5
    rig.journal.busy("supply", until, "the transfer of CH1")
    with caplog.at_level(logging.WARNING, logger="beamfind.workers"):
        await rig.initialize()
    assert stamped, "nothing was sent"
    first_at, first = stamped[0]
    assert first == b"*IDN?\n"
    assert first_at >= until
    assert rig.worker.state.health is Health.OK
    (notice,) = busy_notices(rig)
    assert "42.5 s" in notice
    assert notice in caplog.text
    # Once per service run: a reopen doesn't wait again. The call meets the replug's
    # dead descriptor before any send returned, so it reopens once within itself.
    rig.journal.busy("supply", rig.clock.wall() + 30.0, "a marker this run left")
    rig.device.gone = True
    rig.device.gone = False
    now = rig.clock.wall()
    await rig.run(query("source.voltage"))
    assert stamped[-2:] == [(now, b"*IDN?\n"), (now, b"VOLTAGE?\n")]


async def test_startup_wait_is_capped(make_rig):
    clock, sleeps, received = FakeClock(), [], []
    rig = make_rig(clock=clock, sleep=recording_sleep(clock, sleeps, received))
    rig.device.received = received
    rig.journal.busy("supply", clock.wall() + 1000.0, "a marker from a wrong clock")
    await rig.initialize()
    assert BUSY_WAIT_MAX_S == 180.0
    assert sleeps == [(BUSY_WAIT_MAX_S, 0)]  # before the first query
    assert received[0] == b"*IDN?\n"
    (notice,) = busy_notices(rig)
    assert "1000.0 s" in notice and "180.0 s" in notice


class LaggingWall(FakeClock):
    """The wall loses the first lag seconds of sleep, or never advances."""

    def __init__(self, lag):
        super().__init__()
        self.start = self.now
        self.lag = lag

    def wall(self):
        return super().wall() - min(self.lag, self.now - self.start)


@pytest.mark.parametrize("lag", [0.25, math.inf])
async def test_busy_marker_wait_rechecks_the_wall_up_to_the_cap(make_rig, lag):
    clock = LaggingWall(lag)
    rig = make_rig(clock=clock)
    stamped = stamp_messages(rig)
    until = clock.wall() + 42.5
    rig.journal.busy("supply", until, "an earlier transfer")
    await rig.initialize()
    first_at, first = stamped[0]
    assert first == b"*IDN?\n"
    if math.isfinite(lag):
        assert first_at >= until
    assert clock.now - clock.start == min(42.5 + lag, BUSY_WAIT_MAX_S)
    assert len(busy_notices(rig)) == 1
    assert rig.worker.state.health is Health.OK


@pytest.mark.parametrize("tool", ["supply_output_off", "bench_safe"])
@pytest.mark.parametrize("delay,lag", [(42.5, 0.25), (42.5, math.inf), (180, 0.25)])
async def test_turn_off_queued_during_busy_wait(tmp_path, tool, delay, lag):
    clock = LaggingWall(lag)
    entered, release = threading.Event(), threading.Event()

    def sleep(seconds):
        if not entered.is_set():
            entered.set()
            assert release.wait(WAIT_S)
        clock.sleep(seconds)

    sim = srv.sim_on(clock)
    sim.panel_enable("CH1", True)
    sim.panel_press_output()
    Journal(tmp_path).busy("supply", clock.wall() + delay, "an earlier transfer")
    app = App(
        srv.example(tmp_path),
        simulate=True,
        sims={"supply": sim},
        monotonic=clock.monotonic,
        sleep=sleep,
        wall=clock.wall,
        hand_back_poll_s=None,
    )
    session = srv.new_session()
    async with (
        srv.running(app, session),
        srv.connected(app, "2026-07-28", session) as client,
    ):
        await wait_for(entered)
        try:
            task = asyncio.create_task(client.call_tool(tool))
            await wait_until(lambda: app.workers["supply"].state.queued == 1)
            assert sim.master and not sim.received
        finally:
            release.set()
        result = await task
        assert not result.is_error, srv.text(result)
        assert not sim.master
        (off,) = [t for t in sim.transitions if t.field == "master" and not t.new]
        assert off.origin == "server"
        assert off.t - clock.start == min(delay + lag, BUSY_WAIT_MAX_S)


async def test_cleared_marker_means_no_wait(make_rig):
    clock, sleeps = FakeClock(), []
    rig = make_rig(clock=clock, sleep=recording_sleep(clock, sleeps))
    rig.journal.busy("supply", clock.wall() + 60.0, "the transfer of CH1")
    rig.journal.busy_cleared("supply")
    await rig.initialize()
    assert sleeps == []
    assert busy_notices(rig) == []
    assert rig.worker.state.health is Health.OK


@pytest.mark.parametrize(
    "unit, after_s",
    [("supply", -0.5), ("supply", 0.0), ("scope", 60.0)],
    ids=["time-passed", "time-now", "another-unit"],
)
async def test_no_wait_for_a_marker_past_or_for_another_unit(make_rig, unit, after_s):
    clock, sleeps = FakeClock(), []
    rig = make_rig(clock=clock, sleep=recording_sleep(clock, sleeps))
    rig.journal.busy(unit, clock.wall() + after_s, "the transfer of CH1")
    await rig.initialize()
    assert sleeps == []
    assert busy_notices(rig) == []
    assert rig.worker.state.health is Health.OK


async def test_a_busy_marker_and_an_incomplete_intent_wait_once_for_the_longer(
    make_rig,
):
    """Both waits count from the same moment, so one sleep of the longer serves both."""
    clock, sleeps = FakeClock(), []
    driver = FakeDriver(idn_query="common.idn", startup_wait_s=5.0)
    rig = make_rig(driver=driver, clock=clock, sleep=recording_sleep(clock, sleeps))
    rig.journal.intent(
        rig.journal.new_op_id(),
        session=None,
        label="earlier run",
        unit="supply",
        generation=1,
        effect=Effect.ENERGIZE,
        route="prompt",
        grant_id=None,
        channels=["CH1"],
        values={"CH1": {"volts": 5.0, "amps": 0.2}},
        detail={},
    )
    rig.journal.busy("supply", clock.wall() + 12.0, "the transfer of CH1")
    await rig.initialize()
    assert sleeps == [(12.0, None)]


async def test_an_unreadable_busy_marker_is_logged_not_waited_on(
    make_rig, monkeypatch, caplog
):
    """An audit log that can't be read is no sign of a marker, and the wait holds up
    every item on the unit, a turn-off included: it is logged, and not waited on."""
    clock, sleeps = FakeClock(), []
    rig = make_rig(clock=clock, sleep=recording_sleep(clock, sleeps))

    def unreadable(unit):
        raise JournalError("audit.jsonl: can't read it: I/O error")

    monkeypatch.setattr(rig.journal, "busy_until", unreadable)
    with caplog.at_level(logging.WARNING, logger="beamfind.workers"):
        await rig.initialize()
    assert sleeps == []
    assert rig.worker.state.health is Health.OK
    assert "couldn't read the busy marker" in caplog.text
    assert "I/O error" in caplog.text


# SequenceContext.busy


async def test_ctx_busy_marks_and_clears_even_on_error(make_rig):
    rig = make_rig()
    await rig.settle()
    seen = {}

    def transfer(ctx):
        sent = len(rig.device.received)
        entered = rig.clock.wall()
        with ctx.busy(30.0, "the transfer of CH1"):
            seen["marker"] = (rig.journal.busy_until("supply"), entered + 30.0)
            seen["sent by busy"] = len(rig.device.received) - sent
            ctx.query("source.voltage")
            raise RuntimeError("the transfer failed")

    with pytest.raises(RuntimeError, match="the transfer failed"):
        await rig.run(transfer, writes=True)
    marker, expected = seen["marker"]
    assert marker == expected  # synced and readable while the body ran
    assert seen["sent by busy"] == 0
    assert rig.journal.busy_until("supply") is None
    records = rig.journal.recent_audit(100)
    kinds = [r.get("command", r["type"]) for r in records]
    start = kinds.index("busy")
    assert kinds[start : start + 3] == ["busy", "VOLTAGE?", "busy_cleared"]
    assert records[start]["reason"] == "the transfer of CH1"
    assert records[start]["unit"] == "supply"
    # Not a write: the call is admitted (it writes=True) and ends with nothing written.
    assert rig.calls_to("finished")[-1] == ("finished", "token-a", "supply", False)


async def test_ctx_busy_clears_after_ambiguous_io(make_rig):
    """After ambiguous I/O inside it, the marker is cleared too: the worker's recovery
    owns the device from there, and a marker left standing would only hold up the
    next start-up."""
    rig = make_rig()
    await rig.settle()

    def transfer(ctx):
        with ctx.busy(30.0, "the transfer of CH1"):
            ctx.query("instrument.combine")  # never answered: ambiguous I/O

    with pytest.raises(AmbiguousIO):
        await rig.run(transfer)
    assert rig.driver.calls[-1] == "recover"
    assert rig.journal.busy_until("supply") is None


async def test_ctx_busy_refuses_when_its_marker_cant_be_journaled(
    make_rig, monkeypatch
):
    rig = make_rig()
    await rig.settle()
    ran = []

    def unwritable(unit, until_wall, reason):
        raise JournalError("audit.jsonl: can't append the busy record: disk full")

    monkeypatch.setattr(rig.journal, "busy", unwritable)
    sent = len(rig.device.received)

    def transfer(ctx):
        with ctx.busy(30.0, "the transfer of CH1"):
            ran.append(True)
            ctx.query("source.voltage")

    with pytest.raises(Refused, match="busy marker.*disk full.*nothing was sent"):
        await rig.run(transfer)
    assert ran == []
    assert len(rig.device.received) == sent


async def test_ctx_busy_notes_a_clearing_it_couldnt_journal(make_rig, monkeypatch):
    """Like any audit record that can't be written, it is a note and a log line, and
    the result stands; the marker left behind only makes the next start-up wait."""
    rig = make_rig()
    await rig.settle()

    def unwritable(unit):
        raise JournalError("audit.jsonl: can't append the busy_cleared record")

    monkeypatch.setattr(rig.journal, "busy_cleared", unwritable)

    def transfer(ctx):
        with ctx.busy(30.0, "the transfer of CH1"):
            return Noted(ctx.query("source.voltage"))

    result = await rig.run(transfer)
    assert result.value == "5"
    (note,) = result.notes
    assert "couldn't clear the busy marker" in note
    assert "the transfer of CH1" in note
    assert rig.journal.busy_until("supply") is not None


@pytest.mark.parametrize(
    "seconds, reason",
    [
        (0, "a transfer"),
        (-1.0, "a transfer"),
        (math.nan, "a transfer"),
        (math.inf, "a transfer"),
        (True, "a transfer"),
        ("30", "a transfer"),
        (30.0, ""),
        (30.0, "  "),
        (30.0, None),
    ],
)
async def test_ctx_busy_refuses_bad_arguments(make_rig, seconds, reason):
    rig = make_rig()
    await rig.settle()

    def transfer(ctx):
        with ctx.busy(seconds, reason):
            pass

    with pytest.raises(ValueError):
        await rig.run(transfer)
    assert [r for r in rig.journal.recent_audit(100) if r["type"] == "busy"] == []


async def test_ctx_busy_does_not_nest(make_rig):
    """An inner marker's clearing would end the outer one while its operation ran."""
    rig = make_rig()
    await rig.settle()

    def transfer(ctx):
        with ctx.busy(30.0, "the outer transfer"), ctx.busy(10.0, "the inner one"):
            pass

    with pytest.raises(RuntimeError, match="already inside ctx.busy"):
        await rig.run(transfer)
    busy = [r for r in rig.journal.recent_audit(100) if r["type"] == "busy"]
    assert [r["reason"] for r in busy] == ["the outer transfer"]
    assert rig.journal.busy_until("supply") is None


async def test_a_failed_on_generation_closes_the_connection(make_rig):
    def revoke_fails(unit, generation):
        raise RuntimeError("couldn't revoke the grants")

    rig = make_rig(on_generation=revoke_fails)
    with pytest.raises(RuntimeError, match="revoke"):
        await rig.run(lambda ctx: None)
    state = rig.worker.state
    assert not state.connected and state.health is Health.ABSENT
    assert rig.device.received == []  # nothing was sent on it
    assert rig.ports[-1]._closed


async def test_recover_ok_on_a_still_poisoned_transport_is_wedged(make_rig):
    rig = make_rig()
    rig.driver.hooks["recover"] = lambda ctx, error: Health.OK  # it cleared nothing
    with pytest.raises(AmbiguousIO) as raised:
        await rig.run(query("instrument.combine"))
    state = rig.worker.state
    assert state.health is Health.WEDGED and not state.connected
    assert "still needs recovery" in raised.value.fault.tried


async def test_wedging_again_while_quarantined_stays_quarantined(make_rig):
    rig = make_rig()
    await rig.initialize()
    await rig.quarantine()
    rig.driver.hooks["recover"] = lambda ctx, error: Health.WEDGED

    def turn_off_without_clearing(ctx):
        ctx.query("source.voltage")  # the device is still stalled: the write fails

    with pytest.raises(AmbiguousIO):
        await rig.safe(turn_off_without_clearing)
    state = rig.worker.state
    assert state.health is Health.QUARANTINED
    assert any("wedged again" in notice for notice in state.notices)


async def test_a_failed_safe_item_on_a_quarantined_unit_reads_no_error_queue(
    make_rig,
):
    driver = FakeDriver(idn_query="common.idn", error_query="system.error")
    rig = make_rig(driver=driver)
    await rig.initialize()
    await rig.quarantine()

    class Mismatch(Exception):
        pass

    def wrong_device(ctx):
        ctx.transport.clear(ctx.deadline)
        raise Mismatch("expected serial 1234567, found 7654321")

    driver.hooks["emergency_off"] = wrong_device
    received = len(rig.device.received)
    with pytest.raises(Mismatch):
        await rig.safe()
    assert rig.device.received[received:] == []  # not even the error queue
    assert rig.worker.state.health is Health.QUARANTINED


async def test_safe_item_on_a_wedged_unit_skips_identify(make_rig):
    rig = make_rig()
    rig.driver.hooks["recover"] = lambda ctx, error: Health.WEDGED
    await rig.initialize()
    with pytest.raises(AmbiguousIO):
        await rig.run(query("instrument.combine"))
    mark_at = len(rig.driver.calls)
    assert await rig.safe() == "off"
    assert rig.driver.calls[mark_at:] == ["emergency_off", "collect_errors"]
    assert rig.worker.state.health is Health.OK  # it verified every output off


async def test_commit_refuses_while_the_unit_isnt_ok(make_rig):
    rig = make_rig()
    reached, release = threading.Event(), threading.Event()

    def held_then_energize(ctx):
        reached.set()
        assert release.wait(WAIT_S)
        ctx.commit(Effect.ENERGIZE, {"why": "test"}, CH1)

    task = asyncio.create_task(
        rig.run(held_then_energize, authority=PROMPT, writes=True)
    )
    await wait_for(reached)
    rig.worker.initialize()  # INITIALIZING while the call is still preparing
    release.set()
    with pytest.raises(Refused, match="initializing"):
        await task
    assert rig.journal.operations() == []
    await rig.idle()
    assert rig.worker.state.health is Health.OK


async def test_the_start_up_item_logs_its_failure(make_rig, caplog):
    rig = make_rig()
    rig.device.gone = True
    with caplog.at_level(logging.WARNING, logger="beamfind.workers"):
        rig.worker.initialize()
        # Logged as the item is handed over, just after the worker stops being busy.
        await wait_until(lambda: "start-up failed: DeviceGone" in caplog.text)
    assert "next step:" in caplog.text  # the fault report, from the error's notes


# The untested notice and the notes for a connection's first result

# The scripted 2230 on firmware the bench didn't check, and the fake driver's
# untested notice for it.
UNCHECKED = IDN.replace(b"1.15-1.03", b"1.16-1.04")
UNTESTED = FakeDriver().untested(Identity(FakeDriver.models[0], "1234567", "1.16-1.04"))


def note(generation: int) -> str:
    """The driver's note for a connection, naming its generation."""
    return f"a note for connection {generation}"


def unchecked_rig(make_rig) -> Rig:
    """A rig whose 2230 answers ``*IDN?`` on firmware the bench didn't check, and
    whose driver has a note for each connection (``note``)."""
    rig = make_rig()
    rig.device.script[b"*IDN?\n"] = [(UNCHECKED, True)]
    rig.driver.hooks["connection_notes"] = lambda identity: [
        note(rig.worker.state.generation)
    ]
    return rig


def fails(error: Exception):
    """A sequence that raises ``error``."""

    def sequence(ctx):
        raise error

    return sequence


async def test_untested_notice_stands_for_its_connection(make_rig):
    rig = unchecked_rig(make_rig)
    assert UNTESTED is not None and UNTESTED.startswith("Not yet checked on a bench:")
    await rig.initialize()
    state = rig.worker.state
    assert state.notices == [UNTESTED]
    await rig.run(lambda ctx: Noted())
    assert state.notices == [UNTESTED]  # it stands: it isn't a one-time note
    # A replug, to a unit on the firmware the bench checked.
    rig.device.script[b"*IDN?\n"] = [(IDN, True)]
    rig.device.gone = True  # keep the reopen from replacing the old notice
    with pytest.raises(DeviceGone):
        await rig.run(query("source.voltage"))
    assert state.notices == []  # gone with its connection's identity
    rig.device.gone = False
    await rig.run(lambda ctx: None)
    assert state.generation == 2 and state.identity.bench_checked
    assert state.notices == []


async def test_connection_notes_reach_the_first_delivered_result_once(make_rig):
    rig = unchecked_rig(make_rig)
    await rig.initialize()  # start-up identifies, with no caller to hand them to
    state = rig.worker.state
    assert state.connection_notes == [UNTESTED, note(1)]

    def noted(ctx):
        ctx.note("the call's own note")
        return Noted("first", ["the result's own note"])

    first = await rig.run(noted)
    assert first.notes == [
        UNTESTED,
        note(1),
        "the result's own note",
        "the call's own note",
    ]
    assert state.connection_notes == []
    assert (await rig.run(lambda ctx: Noted("second"))).notes == []
    assert state.notices == [UNTESTED]  # the notice still stands


async def test_a_cancelled_call_leaves_connection_notes_pending(make_rig):
    rig = unchecked_rig(make_rig)
    await rig.initialize()
    reached, release = threading.Event(), threading.Event()

    def blocking(ctx):
        reached.set()
        assert release.wait(WAIT_S)
        return Noted("its caller went away")

    running = asyncio.create_task(rig.run(blocking))
    await wait_for(reached)
    queued = asyncio.create_task(rig.run(lambda ctx: Noted("never runs")))
    await wait_until(lambda: rig.worker.state.queued == 1)
    # One cancelled while queued, which never runs, and one cancelled while it
    # runs, whose result nobody receives.
    for task in (queued, running):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    release.set()
    result = await rig.run(lambda ctx: Noted("next"))
    assert result.notes == [UNTESTED, note(1)]


async def test_connection_notes_reach_a_reported_error(make_rig):
    rig = unchecked_rig(make_rig)
    await rig.initialize()
    # A result with no notes, and an unexpected error, which the caller is told
    # only as an internal error, would lose them: they stay pending.
    assert await rig.run(lambda ctx: "no notes") == "no notes"
    with pytest.raises(ValueError) as unexpected:
        await rig.run(fails(ValueError("a bug")))
    assert getattr(unexpected.value, "__notes__", []) == []
    with pytest.raises(ToolError) as reported:
        await rig.run(fails(ToolError("refused")))
    assert reported.value.__notes__ == [UNTESTED, note(1)]
    assert (await rig.run(lambda ctx: Noted())).notes == []


def test_connection_notes_go_to_the_errors_the_server_reports():
    """The worker hands them to an error only if the caller is shown its notes."""
    reported = set(workers._reported_errors())
    assert reported == set(server.REPORTED) == set(bench_tools.REPORTED)


async def test_connection_notes_are_dropped_with_their_connection(make_rig):
    rig = unchecked_rig(make_rig)
    await rig.initialize()
    state = rig.worker.state
    assert state.connection_notes == [UNTESTED, note(1)]
    rig.device.gone = True  # keep it unplugged through the call so the reopen fails
    with pytest.raises(DeviceGone) as gone:
        await rig.run(query("source.voltage"))
    # Dropped as the connection closed, before the error was handed over.
    assert UNTESTED not in gone.value.__notes__
    assert note(1) not in gone.value.__notes__
    assert state.connection_notes == []
    rig.device.gone = False
    result = await rig.run(lambda ctx: Noted())
    assert state.generation == 2
    assert result.notes == [UNTESTED, note(2)]


async def test_take_connection_notes_takes_them_once(make_rig):
    """bench_status takes them without an item."""
    rig = unchecked_rig(make_rig)
    await rig.initialize()
    assert rig.worker.take_connection_notes() == [UNTESTED, note(1)]
    assert rig.worker.take_connection_notes() == []
    assert (await rig.run(lambda ctx: Noted())).notes == []


async def test_a_bench_safe_first_call_delivers_them(make_rig):
    rig = unchecked_rig(make_rig)
    await rig.initialize()
    assert (await rig.run(lambda ctx: Noted())).notes == [UNTESTED, note(1)]
    await rig.quarantine()
    assert rig.worker.state.notices == []  # the quarantine closed the connection
    rig.device.gone = True  # unplugged and plugged back in
    rig.device.gone = False
    calls = len(rig.driver.calls)

    def emergency_off(ctx):
        writing_emergency_off(verified=True)(ctx)  # it identifies before writing
        return Noted("off")

    result = await rig.safe(emergency_off)
    assert result.notes == [UNTESTED, note(2)]
    assert "on_connect" not in rig.driver.calls[calls:]
    state = rig.worker.state
    assert state.generation == 2 and state.health is Health.OK
    assert state.notices == [UNTESTED]


async def test_a_reclaim_in_the_same_generation_queues_nothing_again(make_rig):
    rig = unchecked_rig(make_rig)
    await rig.initialize()
    assert (await rig.run(lambda ctx: Noted())).notes == [UNTESTED, note(1)]
    await rig.run(lambda ctx: ctx.report_takeover("found local"))
    assert rig.worker.reclaimed(rig.worker.takeovers())
    # The first write after the reclaim runs on_connect again, which here reads
    # *IDN? afresh, and its sequence checks the identity again: the same
    # connection, so nothing is queued again.
    rig.driver.hooks["on_connect"] = lambda ctx: ctx.query("common.idn")
    calls = len(rig.driver.calls)
    result = await rig.run(
        lambda ctx: Noted(ctx.query("common.idn")), authority=PROMPT, writes=True
    )
    assert rig.driver.calls[calls:].count("on_connect") == 1
    assert result.notes == []
    state = rig.worker.state
    assert state.generation == 1 and state.connection_notes == []
    assert state.notices == [UNTESTED]


async def test_a_lost_identity_withdraws_the_untested_notice(make_rig):
    rig = unchecked_rig(make_rig)
    await rig.initialize()
    state = rig.worker.state
    assert (await rig.run(lambda ctx: Noted())).notes == [UNTESTED, note(1)]
    # A re-check whose *IDN? names another serial: the record drops, and the
    # notice with it.
    other = UNCHECKED.replace(b"1234567", b"7654321")
    rig.device.script[b"*IDN?\n"] = [(other, True)]
    with pytest.raises(ToolError, match="7654321"):
        await rig.run(query("common.idn"))
    assert state.identity is None and state.notices == []
    # Identified again on the same connection, the notice stands again; the
    # connection's notes went once, and aren't queued again.
    rig.device.script[b"*IDN?\n"] = [(UNCHECKED, True)]
    result = await rig.run(lambda ctx: Noted())
    assert state.generation == 1 and state.identity is not None
    assert state.notices == [UNTESTED]
    assert result.notes == []


# Kernel log lines


def test_kernel_lines_device_and_hub_only():
    lines = [
        "2026-12-10T09:00:00+0000 labhost kernel: usb 1-8.4: USB disconnect, device number 7",
        "2026-12-10T09:00:00+0000 labhost kernel: usb 1-8.40: new full-speed USB device",
        "2026-12-10T09:00:00+0000 labhost kernel: usb 1-8.6: reset high-speed USB device",
        "2026-12-10T09:00:01+0000 labhost kernel: hub 1-8:1.0: over-current condition",
        "2026-12-10T09:00:01+0000 labhost kernel: usb 1-8-port4: Cannot enable. Maybe the USB cable is bad?",
        "2026-12-10T09:00:02+0000 labhost kernel: usbtmc 1-8.4:1.0: usbtmc_read: error -110",
        "2026-12-10T09:00:02+0000 labhost kernel: usb 1-7: new high-speed USB device",
    ]
    argvs = []
    kept = kernel_lines(
        "1-8.4", 1765357200.7, run=lambda argv: argvs.append(argv) or "\n".join(lines)
    )
    assert kept == [lines[0], lines[3], lines[4], lines[5]]
    assert argvs == [
        [
            "journalctl",
            "-k",
            "--since",
            "@1765357200",
            "-o",
            "short-iso",
            "--no-pager",
        ]
    ]


def test_kernel_lines_keeps_at_most_the_last_twenty():
    lines = [
        f"2026-12-10T09:00:{i:02d}+0000 labhost kernel: usb 1-8.4: event {i}"
        for i in range(30)
    ]
    kept = kernel_lines("1-8.4", 0, run=lambda argv: "\n".join(lines))
    assert MAX_LINES == 20
    assert kept == lines[-20:]


def test_kernel_lines_from_an_unreadable_journal():
    def unreadable(argv):
        raise FileNotFoundError(2, "No such file or directory", "journalctl")

    [line] = kernel_lines("1-8.4", 0, run=unreadable)
    assert "couldn't be read" in line and "journalctl" in line


def test_kernel_lines_for_a_device_on_a_root_port():
    lines = [
        "x kernel: usb 3: something about bus 3's root hub",
        "x kernel: usb 3-1: USB disconnect, device number 2",
        "x kernel: usb 3-10: another device",
    ]
    assert kernel_lines("3-1", 0, run=lambda argv: "\n".join(lines)) == [lines[1]]


def test_transport_fault_names_every_part():
    fault = TransportFault(
        unit="supply",
        node=NODE,
        usb_path=USB_PATH,
        command="OUTPUT?",
        tried="recover returned quarantined; closed the transport",
        kernel_lines=("usb 1-8.4: reset",),
        next_step="call bench_safe",
    )
    text = "\n".join(fault.lines())
    for part in (
        "supply",
        NODE,
        "1-8.4 (hub 1-8)",
        "OUTPUT?",
        "recover returned",
        "usb 1-8.4: reset",
        "call bench_safe",
    ):
        assert part in text
    assert fault.hub == "1-8"


def test_transport_error_is_still_a_transport_error():
    # The worker passes transport errors through with notes, so callers that catch
    # TransportError keep working.
    assert issubclass(DeviceGone, TransportError)
