"""A unit without outputs (the scope) comes back from a hang by re-enumeration: the
worker closes it, re-authorizes its USB device once, waits for the link to be reset,
and probes it once (``QuarantineIncident``).

The worker runs over a fake sysfs tree (``FakeSysfs``) through the real
``SysfsUsb``, and over a fake scope (``FakeScope``) whose links answer while it isn't
hung. The test plays the kernel: a write of 0 to the device's ``authorized`` file
removes its usbtmc node and kills every link opened on it; a write of 1 puts the
node back (unless the test holds it back) and ends the hang if the scope
``recovers``. Neither changes the device's devnum, as in Linux; a power cycle gives a
new one. Every wait is on the worker's fake clock.
"""

import asyncio
import errno
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeClock, FakeDriver, FakeSysfs, FakeTransport
from test_workers_health import WAIT_S, health_catalog, query, wait_until

from beamfind.app import App
from beamfind.config import load_bench
from beamfind.instruments.base import Driver, ModelRow, ToolError, check_driver
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.journal import Journal, JournalError
from beamfind.leases import UNUSABLE_FILE
from beamfind.scope.incident import (
    HANG_RECOVERY,
    REENUMERATION_NEXT_STEP,
    REENUMERATION_POLL_S,
    REENUMERATION_WAIT_S,
)
from beamfind.transports import discovery
from beamfind.transports.base import AmbiguousIO, DeviceGone, TransportError
from beamfind.transports.discovery import DiscoveryError, SysfsUsb, find_usbtmc
from beamfind.transports.open import Usbtmc
from beamfind.workers import (
    NEXT_STEPS,
    TAKEN_BACK,
    TREATED_AS_TAKEN_BACK,
    Authority,
    Health,
    InstrumentWorker,
    Priority,
    Refused,
    UnitUnavailable,
)

pytestmark = pytest.mark.anyio

USB_PATH = "3-2.1"
READER = Authority("token-a", "session A", "none")
SAFE = Authority("token-a", "session A", "safe")
NEXT_STEP = "the fake scope stopped answering: power-cycle it, then call again"
TESTS = Path(__file__).resolve().parent


class ScopeDouble(FakeDriver):
    """A FakeDriver for a unit without outputs that leaves a quarantine by
    re-enumeration and re-authorizes its device once per quarantine. Its recover,
    like the scope's, quarantines with no I/O; it reads ``*IDN?`` to identify."""

    output_bearing = False
    quarantine_exit = "reenumeration"
    reauthorize_on_quarantine = True
    quarantine_next_step: str | None = NEXT_STEP
    local_key = None
    vid = "0699"
    models = (
        ModelRow("TEKTRONIX", "MSO2024B", "03a4", True, frozenset({"CF:91.1CT"})),
    )
    serial = "C000000"
    checked_text = "an MSO2024B on firmware CF:91.1CT"

    def __init__(self, **options) -> None:
        super().__init__(idn_query="common.idn", **options)

    @classmethod
    def pids(cls) -> tuple[str, ...]:
        return ("03a4",)

    def recover(self, ctx, error) -> Health:
        self.calls.append("recover")
        self.recovered.append(error)
        return Health.QUARANTINED


class FakeScope:
    """The instrument behind the links: ``hung`` stops it answering; ``link`` counts
    what kills the links opened before (a deauthorization, a power cycle)."""

    def __init__(self, events: list[tuple]) -> None:
        self.events = events
        self.hung = False
        self.recovers = True  # whether a re-authorization ends a hang
        self.link = 0


class ScopeLink(FakeTransport):
    """One open of the scope, on the devnum its device had then. It records each
    open, close and command that reaches the scope in the rig's ``events``."""

    def __init__(self, scope: FakeScope, devnum: int, idn: str) -> None:
        super().__init__({"*IDN?": idn, "VOLTAGE?": "5"})
        self.scope = scope
        self.devnum = devnum
        self.link = scope.link
        self.usb_path = USB_PATH
        self.node = "/dev/usbtmc0"

    def open(self) -> None:
        super().open()
        self.scope.events.append(("open", self.devnum))

    def close(self) -> None:
        super().close()
        self.scope.events.append(("close",))

    def send(self, command: str, deadline: float) -> None:
        if self.link != self.scope.link:
            raise DeviceGone(f"{command!r}: the link is gone")
        super().send(command, deadline)
        self.scope.events.append(("send", command))

    def receive(self, contract, deadline: float) -> bytes:
        if self.scope.hung:
            self.poisoned = True
            raise AmbiguousIO("read", self._last or "", "no reply: the scope is hung")
        return super().receive(contract, deadline)


class Rig:
    """A started worker for unit ``scope`` (or, with ``driver``, any FakeDriver's
    unit) on a FakeScope in a fake sysfs tree, with the kernel's part played on every
    write to ``authorized``; ``usb_serial`` is the scope's serial as the bench file
    gives it. ``events`` holds, in order: ``("open", devnum)``,
    ``("close",)``, ``("send", command)``, ``("authorized", usb_path, value)`` and
    ``("sleep", seconds)`` for every sleep but the wait's polls (``polls``)."""

    def __init__(
        self,
        tmp_path: Path,
        unit_config,
        monkeypatch,
        *,
        driver=None,
        usb_serial: str = "C000000",
    ):
        self.driver = driver or ScopeDouble()
        self.clock = FakeClock()
        self.events: list[tuple] = []
        self.polls: list[float] = []
        self.scope = FakeScope(self.events)
        self.sysfs = FakeSysfs(tmp_path / "sys")
        self.journal = Journal(tmp_path)
        self.node_back_on_authorize = True
        self.refuse_writes = False
        # What the next opens raise, in turn, before any link is made (a node not
        # yet given to the bench group, or gone again); how many opens were tried;
        # and whether a link dies as soon as it is opened (the scope unplugged
        # then).
        self.fail_opens: list[BaseException] = []
        self.open_attempts = 0
        self.gone_after_open = False
        self.during_pause = None  # called during the re-authorization's pause
        if isinstance(self.driver, ScopeDouble):
            self.ids = ("0699", "03a4", "C000000")
            unit = unit_config(
                name="scope", usb_serial=usb_serial, instrument_serial="C000000"
            )
        else:  # the 2230's double
            self.ids = ("05e6", "2230", "1234567")
            unit = unit_config()
        self.plug(devnum=7)
        real_write = discovery._write_authorized

        def write(directory, value: str) -> None:
            if self.refuse_writes:
                raise DiscoveryError(
                    f"couldn't write {value} to {directory.name}/authorized: EACCES"
                )
            real_write(directory, value)
            self.events.append(("authorized", directory.name, value))
            if value == "0":
                self.sysfs.remove_node(0, USB_PATH)
                self.scope.link += 1
            elif self.node_back_on_authorize:
                self.node_back()

        monkeypatch.setattr(discovery, "_write_authorized", write)
        self.worker = InstrumentWorker(
            unit,
            self.driver,
            self.open_transport,
            health_catalog(),
            self.journal,
            admit=lambda authority, unit, *, label: None,
            authorize=lambda *args, **kwargs: None,
            finished=lambda authority, unit, wrote, *, label, stimulus_wall: None,
            on_generation=lambda unit, generation: None,
            clock=self.clock.monotonic,
            sleep=self.sleep,
            kernel_log=lambda usb_path, since: [],
            wall=self.clock.wall,
            usb=SysfsUsb(self.sysfs.root),
        )

    def plug(self, *, devnum: int, usb_path: str = USB_PATH) -> None:
        vid, pid, serial = self.ids
        self.sysfs.add(0, usb_path, vid=vid, pid=pid, serial=serial, devnum=devnum)

    def power_cycle(self, *, devnum: int, usb_path: str = USB_PATH) -> None:
        """Off and on again: a new devnum (or a move to ``usb_path``), every old
        link dead, any hang over."""
        self.sysfs.remove(0, USB_PATH)
        self.plug(devnum=devnum, usb_path=usb_path)
        self.scope.link += 1
        self.scope.hung = False

    def node_back(self) -> None:
        """The kernel binds the authorized device's interface again."""
        if not (self.sysfs.root / "class" / "usbmisc" / "usbtmc0").exists():
            self.sysfs.add_node(0, USB_PATH)
        if self.scope.recovers:
            self.scope.hung = False

    def sleep(self, seconds: float) -> None:
        if seconds == discovery.REAUTHORIZE_PAUSE_S and self.during_pause:
            self.during_pause()
        if seconds == discovery.REAUTHORIZE_PAUSE_S:
            self.events.append(("sleep", seconds))
        else:
            self.polls.append(seconds)
        self.clock.sleep(seconds)

    def open_transport(self) -> ScopeLink:
        self.open_attempts += 1
        vid, pid, serial = self.ids
        node = find_usbtmc(
            vid, (pid,), serial, sysfs_root=self.sysfs.root, dev_root=self.sysfs.dev
        )
        if node is None:
            raise DeviceGone("no usbtmc node for the scope")
        if self.fail_opens:
            raise self.fail_opens.pop(0)
        devnum = int(self.sysfs.attribute(node.usb_path, "devnum"))
        link = ScopeLink(self.scope, devnum, self.driver.idn_reply())
        link.usb_path = node.usb_path
        if self.gone_after_open:
            self.scope.link += 1
        return link

    async def run(self, fn, *, authority=READER, **options):
        return await self.worker.submit(
            fn,
            label=options.pop("label", "test call"),
            authority=authority,
            writes=options.pop("writes", False),
            deadline_s=30.0,
            **options,
        )

    async def initialize(self) -> None:
        self.worker.initialize()
        state = self.worker.state
        await wait_until(lambda: state.queued == 0 and state.busy is None)

    async def hang(self) -> AmbiguousIO:
        """Hang the scope under a call; the call's error, once the worker's recovery
        has run."""
        self.scope.hung = True
        with pytest.raises(AmbiguousIO) as raised:
            await self.run(query("source.voltage"), label="the hung call")
        return raised.value

    async def refused(self) -> UnitUnavailable:
        with pytest.raises(UnitUnavailable) as raised:
            await self.run(query("source.voltage"))
        return raised.value

    def since(self, mark: int, *kinds: str) -> list[tuple]:
        return [e for e in self.events[mark:] if not kinds or e[0] in kinds]

    def writes(self) -> list[tuple]:
        return [e[1:] for e in self.events if e[0] == "authorized"]

    def reauthorizations(self) -> list[dict]:
        return [
            record
            for record in self.journal.recent_audit(1000)
            if record["type"] in ("reauthorize_started", "reauthorize_finished")
        ]

    def health_changes(self) -> list[str]:
        return [
            record["detail"]["health"]
            for record in self.journal.recent_audit(1000)
            if record["type"] == "notice" and "health" in record["detail"]
        ]


@pytest.fixture
async def make_rig(tmp_path, unit_config, monkeypatch):
    rigs: list[Rig] = []

    def make(**options) -> Rig:
        directory = tmp_path / f"rig{len(rigs)}"
        directory.mkdir()
        rig = Rig(directory, unit_config, monkeypatch, **options)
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


# The incident


async def test_incident_closes_before_reauthorizing(make_rig):
    rig = make_rig()
    await rig.initialize()
    mark = len(rig.events)
    error = await rig.hang()
    # Nothing reaches the scope after the read that hung but the probe, on the link
    # the re-authorization reset.
    assert rig.since(mark) == [
        ("send", "VOLTAGE?"),
        ("close",),
        ("authorized", USB_PATH, "0"),
        ("sleep", 2.0),
        ("authorized", USB_PATH, "1"),
        ("open", 7),
        ("send", "*IDN?"),
    ]
    assert rig.driver.calls[-3:] == ["recover", "identify", "on_connect"]
    state = rig.worker.state
    assert state.health is Health.OK and state.generation == 2
    started, finished = rig.reauthorizations()
    assert started | {"wall_time": 0} == {
        "type": "reauthorize_started",
        "wall_time": 0,
        "unit": "scope",
        "usb_path": USB_PATH,
        "vid": "0699",
        "pid": "03a4",
        "serial": "C000000",
        "devnum": 7,
    }
    assert finished["unit"] == "scope" and "authorized" in finished["result"]
    # The call that hung says what recovery did, and that the scope is back.
    assert "re-authorized" in error.fault.tried
    assert error.fault.next_step == NEXT_STEPS[Health.OK]
    notes = "\n".join(error.__notes__)
    assert "back in service" in notes and "connection 2" in notes
    # The probe's commands are the worker's own.
    probe = [r for r in rig.journal.recent_audit(100) if r.get("command") == "*IDN?"]
    assert probe[-1]["session_id"] is None


async def test_one_reauthorization_per_incident(make_rig):
    rig = make_rig()
    rig.scope.recovers = False  # re-authorizing doesn't end this hang
    await rig.initialize()
    await rig.hang()
    assert rig.worker.state.health is Health.QUARANTINED
    for _ in range(3):
        await rig.refused()
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]
    assert [r["type"] for r in rig.reauthorizations()] == [
        "reauthorize_started",
        "reauthorize_finished",
    ]
    # A power cycle ends the incident, with no second re-authorization.
    rig.power_cycle(devnum=8)
    assert await rig.run(query("source.voltage")) == "5"
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]
    # A new hang is a new incident, with its own one re-authorization.
    rig.scope.recovers = True
    await rig.hang()
    assert rig.worker.state.health is Health.OK
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")] * 2


@pytest.mark.parametrize("reset", ["new devnum", "re-authorized"])
async def test_probe_only_on_a_reset_link(make_rig, reset):
    rig = make_rig()
    if reset == "new devnum":
        rig.refuse_writes = True  # no re-authorization: the udev rule is missing
    else:
        rig.node_back_on_authorize = False  # it comes back, but after the wait
    await rig.initialize()
    mark = len(rig.events)
    await rig.hang()
    # The wait ran its 10 s: the device is still on devnum 7, and either it wasn't
    # re-authorized or its node hasn't come back, so nothing was opened.
    assert sum(rig.polls) >= REENUMERATION_WAIT_S == 10.0
    assert rig.since(mark, "open", "send") == [("send", "VOLTAGE?")]
    assert rig.worker.state.health is Health.QUARANTINED
    for _ in range(2):
        await rig.refused()
    # Not even a bench_safe item gets through: there is nothing to turn off.
    with pytest.raises(UnitUnavailable):
        await rig.run(
            lambda ctx: None,
            authority=SAFE,
            writes=True,
            priority=Priority.SAFE,
            allow_unhealthy=True,
        )
    assert rig.since(mark, "open", "send") == [("send", "VOLTAGE?")]
    # The link is reset: the next call probes it once, then runs on it.
    if reset == "new devnum":
        rig.power_cycle(devnum=8)
    else:
        rig.node_back()
    assert await rig.run(query("source.voltage")) == "5"
    assert await rig.run(query("source.voltage")) == "5"
    devnum = 8 if reset == "new devnum" else 7
    assert rig.since(mark, "open", "send") == [
        ("send", "VOLTAGE?"),
        ("open", devnum),
        ("send", "*IDN?"),
        ("send", "VOLTAGE?"),
        ("send", "VOLTAGE?"),
    ]
    assert rig.worker.state.health is Health.OK


async def test_probe_after_a_reauthorization_on_the_same_devnum(make_rig):
    """Re-authorizing keeps the device's devnum and sysfs path (Linux removes and
    re-creates only its interfaces), so a completed re-authorization resets the link
    on the same devnum."""
    rig = make_rig()
    await rig.initialize()
    mark = len(rig.events)
    await rig.hang()
    assert rig.sysfs.attribute(USB_PATH, "devnum") == "7"
    assert rig.since(mark, "open") == [("open", 7)]
    assert rig.worker.state.health is Health.OK


async def test_a_device_swapped_in_during_the_pause_is_never_probed(make_rig):
    """A 2230 takes the scope's USB port while the scope is deauthorized. It gets the
    1, which changes nothing for a device just plugged in, and nothing is opened on
    it. The scope, plugged in again, gets its probe."""
    rig = make_rig()
    await rig.initialize()

    def swapped():
        rig.sysfs.remove(0, USB_PATH)
        rig.sysfs.add(0, USB_PATH, devnum=8)

    rig.during_pause = swapped
    attempts = rig.open_attempts
    await rig.hang()
    await rig.refused()
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]
    assert rig.open_attempts == attempts
    rig.power_cycle(devnum=9)
    assert await rig.run(query("source.voltage")) == "5"


async def test_power_cycle_after_a_failed_probe_gets_one_probe(make_rig):
    rig = make_rig()
    rig.scope.recovers = False
    await rig.initialize()
    mark = len(rig.events)
    await rig.hang()
    # The re-authorized link was probed once, at once, and didn't answer.
    assert rig.since(mark, "open") == [("open", 7)]
    assert rig.worker.state.health is Health.QUARANTINED
    await rig.refused()
    assert rig.since(mark, "open") == [("open", 7)]
    # A power cycle gets one probe; its set-up fails, so the quarantine stands...

    def set_up_fails(ctx):
        raise ToolError("the fake scope's set-up failed")

    rig.driver.hooks["on_connect"] = set_up_fails
    rig.power_cycle(devnum=8)
    refusal = await rig.refused()
    assert "set-up failed" in str(refusal) + "".join(refusal.__notes__)
    await rig.refused()  # ...and devnum 8 isn't probed again
    assert rig.since(mark, "open") == [("open", 7), ("open", 8)]
    # One notice stands, on the latest probe, until the scope is back.
    state = rig.worker.state
    [notice] = [n for n in state.notices if n.startswith(HANG_RECOVERY)]
    assert "devnum 8" in notice
    # The next power cycle gets its own one probe.
    del rig.driver.hooks["on_connect"]
    rig.power_cycle(devnum=9)
    assert await rig.run(query("source.voltage")) == "5"
    assert not [n for n in state.notices if n.startswith(HANG_RECOVERY)]
    assert rig.since(mark, "open") == [("open", 7), ("open", 8), ("open", 9)]
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]  # still only once


async def test_health_ok_only_after_on_connect(make_rig):
    rig = make_rig()
    await rig.initialize()
    seen = []

    def set_up(ctx):
        seen.append(rig.worker.state.health)
        if len(seen) == 1:
            raise ToolError("the fake scope's set-up failed")

    rig.driver.hooks["on_connect"] = set_up
    await rig.hang()
    state = rig.worker.state
    assert seen == [Health.QUARANTINED]
    assert state.health is Health.QUARANTINED and not state.connected
    rig.power_cycle(devnum=8)
    assert await rig.run(query("source.voltage")) == "5"
    assert seen == [Health.QUARANTINED, Health.QUARANTINED]
    assert state.health is Health.OK
    assert "connection 3" in state.health_reason
    assert rig.health_changes()[-2:] == ["quarantined", "ok"]


async def test_reenumerated_but_silent_stays_quarantined_with_drivers_text(make_rig):
    rig = make_rig()
    rig.scope.recovers = False
    await rig.initialize()
    error = await rig.hang()
    state = rig.worker.state
    assert state.health is Health.QUARANTINED and not state.connected
    assert error.fault.next_step == NEXT_STEP
    refusal = str(await rig.refused())
    assert NEXT_STEP in refusal and "bench_safe" not in refusal
    assert "re-authorized" in refusal and "didn't pass" in refusal
    [notice] = [n for n in state.notices if "re-authorized" in n]
    assert "didn't pass" in notice


async def test_startup_finishes_a_half_done_reauthorization(make_rig):
    rig = make_rig()
    # The last run died during the pause: the device is deauthorized, its node gone.
    rig.journal.reauthorize_started(
        "scope", usb_path=USB_PATH, vid="0699", pid="03a4", serial="C000000", devnum=7
    )
    rig.sysfs.set_attribute(USB_PATH, "authorized", "0")
    rig.sysfs.remove_node(0, USB_PATH)
    await rig.initialize()
    assert rig.events[:2] == [("authorized", USB_PATH, "1"), ("open", 7)]
    assert rig.worker.state.health is Health.OK
    assert rig.journal.reauthorize_pending("scope") is None
    assert "finished" in rig.reauthorizations()[-1]["result"]


async def test_the_probe_takes_the_bench_serial_as_discovery_does(make_rig):
    """A bench serial with spaces round it is the one discovery finds the scope
    by, so its reset link is the scope's own, and is probed."""
    rig = make_rig(usb_serial=" C000000 ")
    await rig.initialize()
    assert rig.worker.state.health is Health.OK
    found = find_usbtmc("0699", ("03a4",), " C000000 ", rig.sysfs.root, rig.sysfs.dev)
    assert found is not None
    await rig.hang()
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]
    assert await rig.run(query("source.voltage")) == "5"


async def test_startup_takes_the_bench_serial_as_discovery_does(make_rig):
    """Start-up finishes a half-done re-authorization of the scope even when the
    bench serial has spaces round it."""
    rig = make_rig(usb_serial=" C000000 ")
    rig.journal.reauthorize_started(
        "scope", usb_path=USB_PATH, vid="0699", pid="03a4", serial="C000000", devnum=7
    )
    rig.sysfs.set_attribute(USB_PATH, "authorized", "0")
    rig.sysfs.remove_node(0, USB_PATH)
    await rig.initialize()
    assert rig.events[:2] == [("authorized", USB_PATH, "1"), ("open", 7)]
    assert rig.journal.reauthorize_pending("scope") is None
    assert "finished" in rig.reauthorizations()[-1]["result"]


@pytest.mark.parametrize(
    "changes, there",
    [
        ({"serial": "C000001"}, False),
        ({"pid": "0399"}, False),
        ({"devnum": 8}, False),
        ({"usb_path": "3-2.9"}, False),
        # The bench file named another scope then, and that one is still plugged in.
        ({"serial": "C000001", "usb_path": "3-2.9"}, True),
    ],
    ids=["serial", "pid", "devnum", "usb_path", "another scope"],
)
async def test_startup_leaves_a_device_that_isnt_the_journals_alone(
    make_rig, changes, there
):
    rig = make_rig()
    record = {
        "usb_path": USB_PATH,
        "vid": "0699",
        "pid": "03a4",
        "serial": "C000000",
        "devnum": 7,
    }
    record |= changes
    if there:
        rig.sysfs.add(1, **record)
    rig.journal.reauthorize_started("scope", **record)
    await rig.initialize()
    assert rig.writes() == []
    assert rig.journal.reauthorize_pending("scope") is None
    assert "not finished" in rig.reauthorizations()[-1]["result"]


# Texts


@pytest.mark.parametrize("next_step", [NEXT_STEP, None], ids=["driver's", "generic"])
async def test_next_step_text_everywhere(make_rig, next_step):
    driver = ScopeDouble()
    driver.quarantine_next_step = next_step
    wanted = next_step or REENUMERATION_NEXT_STEP
    rig = make_rig(driver=driver)
    rig.scope.recovers = False
    await rig.initialize()
    error = await rig.hang()  # _fault
    texts = {"fault": error.fault.next_step}
    texts["refusal"] = str(await rig.refused())  # _check_health, _unavailable_text
    # The device goes away just after a power cycle's probe opens it (_lost).
    rig.power_cycle(devnum=8)
    rig.gone_after_open = True
    await rig.refused()
    [texts["went away"]] = [n for n in rig.worker.state.notices if "went away" in n]
    for where, text in texts.items():
        assert wanted in text, where
        assert "bench_safe" not in text, where
    assert "Output" not in wanted


async def test_output_units_unchanged(make_rig):
    """A unit with outputs (the 2230's double, quarantine_exit "safe") is never
    re-authorized, even with USB access, and bench_safe still ends its quarantine."""
    rig = make_rig(driver=FakeDriver(idn_query="common.idn"))
    rig.driver.hooks["recover"] = lambda ctx, error: Health.QUARANTINED
    await rig.initialize()
    mark = len(rig.events)
    error = await rig.hang()
    assert "bench_safe" in error.fault.next_step
    assert rig.since(mark) == [("send", "VOLTAGE?"), ("close",)]
    assert rig.reauthorizations() == [] and rig.polls == []
    # Refused at once, at submit, with the bench_safe wording.
    with pytest.raises(UnitUnavailable, match="call bench_safe"):
        await rig.run(query("source.voltage"))
    assert rig.worker.state.queued == 0
    rig.power_cycle(devnum=8)  # a new devnum doesn't end it either
    with pytest.raises(UnitUnavailable, match="call bench_safe"):
        await rig.run(query("source.voltage"))
    assert rig.since(mark, "open") == []


@pytest.mark.parametrize("outputs", [False, True], ids=["none", "the 2230's"])
async def test_non_output_unit_texts_skip_outputs(make_rig, outputs):
    """Task 8: a unit without outputs has none to turn off, so neither the refusal
    of a write after a failed on_connect nor a takeover's notice speaks of outputs
    or bench_safe. A unit with outputs (the 2230's double) still says that turning
    them off works (the turn-off rule)."""
    rig = make_rig(driver=FakeDriver(idn_query="common.idn") if outputs else None)

    def fails(ctx):
        raise ValueError("the set-up didn't read back")

    rig.driver.hooks["on_connect"] = fails
    await rig.initialize()  # a read: it goes on with a note
    with pytest.raises(Refused, match="read back") as refused:
        await rig.run(lambda ctx: None, writes=True)
    texts = {"refusal": refused.value.reason}
    state = rig.worker.state
    rig.worker.mark_taken_back(time.time())
    [texts["takeover"]] = [n for n in state.notices if n.startswith(TAKEN_BACK)]
    rig.worker.mark_taken_back(time.time(), why=UNUSABLE_FILE)
    [texts["lease file"]] = [
        n for n in state.notices if n.startswith(TREATED_AS_TAKEN_BACK)
    ]
    for where, text in texts.items():
        if outputs:
            assert "bench_safe" in text and "off" in text, where
        else:
            assert "bench_safe" not in text, where
            assert "output" not in text.lower(), where
    assert "bench_reclaim" in texts["takeover"] and "refused" in texts["lease file"]


# Other paths into and out of the incident


async def test_a_wedged_answer_quarantines_a_unit_that_reenumerates(make_rig):
    rig = make_rig()
    rig.driver.recover = lambda ctx, error: Health.WEDGED
    rig.scope.recovers = False
    await rig.initialize()
    mark = len(rig.events)
    await rig.hang()
    assert rig.worker.state.health is Health.QUARANTINED
    await rig.refused()  # no reopen per call, as a wedged unit would get
    assert rig.since(mark, "open") == [("open", 7)]  # the incident's one probe


async def test_without_usb_access_the_quarantine_stands(make_rig, tmp_path):
    """Without USB access (a driver that lists no USB IDs, simulated), the
    incident says re-authorization isn't available, nothing is opened, and the
    quarantine stands."""
    rig = make_rig()
    rig.worker._usb = None
    await rig.initialize()
    mark = len(rig.events)
    error = await rig.hang()
    assert "isn't available" in error.fault.tried
    assert rig.writes() == [] and rig.polls == []
    rig.power_cycle(devnum=8)
    await rig.refused()
    assert rig.since(mark, "open") == []
    assert rig.worker.state.health is Health.QUARANTINED


async def test_a_drain_ends_the_wait_but_not_a_started_reauthorization(make_rig):
    rig = make_rig()
    rig.node_back_on_authorize = False
    await rig.initialize()
    rig.during_pause = rig.worker.drain
    await rig.hang()
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]  # its 1 written
    assert rig.polls == []  # and no wait after it
    assert rig.worker.state.health is Health.QUARANTINED


async def test_a_drain_during_the_pause_restores_the_device_without_probing(make_rig):
    """The node comes back as the 1 is written, but the worker is draining by then:
    the re-authorization finishes, and nothing is probed."""
    rig = make_rig()
    await rig.initialize()
    in_pause, release = threading.Event(), threading.Event()

    def pause():
        in_pause.set()
        if not release.wait(WAIT_S):
            raise RuntimeError("the test never ended the pause")

    rig.during_pause = pause
    mark = len(rig.events)
    hung = asyncio.create_task(rig.hang())
    try:
        await wait_until(in_pause.is_set)
        queued = asyncio.create_task(rig.run(query("source.voltage")))
        await wait_until(lambda: rig.worker.state.queued == 1)
        rig.worker.drain()
        with pytest.raises(UnitUnavailable):
            await queued
    finally:
        release.set()
        await hung
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]
    assert rig.since(mark, "open", "send") == [("send", "VOLTAGE?")]


# The reset link: what counts as one, and what counts as its probe


async def test_a_failed_lookup_never_counts_as_a_reset_link(make_rig, monkeypatch):
    """The incident's lookup of the device fails once: nothing is re-authorized,
    and the device the next poll finds is the hung connection's (devnum 7, read as
    it opened), so it isn't probed."""
    rig = make_rig()
    await rig.initialize()
    find = discovery.find_usb_device

    def fails_once(*args, **kwargs):
        monkeypatch.setattr(discovery, "find_usb_device", find)
        raise OSError(errno.EIO, "a sysfs read failed")

    monkeypatch.setattr(discovery, "find_usb_device", fails_once)
    mark = len(rig.events)
    error = await rig.hang()
    assert rig.writes() == []
    assert rig.since(mark, "open", "send") == [("send", "VOLTAGE?")]
    assert "couldn't be looked up" in error.fault.tried
    # A power cycle is still a reset link.
    rig.power_cycle(devnum=8)
    assert await rig.run(query("source.voltage")) == "5"


async def test_a_probe_counts_against_the_link_it_opened(make_rig, monkeypatch):
    """A poll sees devnum 8, but the scope is power-cycled again as the probe opens
    it, so the probe runs on devnum 9: its failure counts against devnum 9, which
    isn't probed again."""
    rig = make_rig()
    rig.refuse_writes = True
    await rig.initialize()
    await rig.hang()

    def set_up(ctx):
        ctx.poison("the set-up's reply made no sense")

    rig.driver.hooks["on_connect"] = set_up
    rig.power_cycle(devnum=8)
    open_transport = rig.worker._open_transport

    def power_cycled_at_the_open():
        monkeypatch.setattr(rig.worker, "_open_transport", open_transport)
        rig.power_cycle(devnum=9)
        return open_transport()

    monkeypatch.setattr(rig.worker, "_open_transport", power_cycled_at_the_open)
    mark = len(rig.events)
    await rig.refused()
    await rig.refused()
    assert rig.since(mark, "open", "send") == [("open", 9), ("send", "*IDN?")]


@pytest.mark.parametrize("read", [True, False], ids=["the hung devnum", "unread"])
async def test_a_probe_on_a_link_that_isnt_reset_sends_nothing(
    make_rig, monkeypatch, read
):
    """A poll sees a reset link, but the link the probe opens reads as the hung
    connection's devnum, or can't be read: nothing is sent on it, and it isn't
    counted as probed."""
    rig = make_rig()
    rig.refuse_writes = True
    await rig.initialize()
    mark = len(rig.events)
    await rig.hang()
    rig.power_cycle(devnum=8)
    real = SysfsUsb.device_at
    with monkeypatch.context() as patch:
        patch.setattr(
            SysfsUsb,
            "device_at",
            lambda usb, usb_path: (
                replace(real(usb, usb_path), devnum=7) if read else None
            ),
        )
        await rig.refused()
    assert rig.since(mark, "send") == [("send", "VOLTAGE?")]
    assert await rig.run(query("source.voltage")) == "5"


@pytest.mark.parametrize(
    "failure",
    [
        TransportError("no access to /dev/usbtmc0: the service lacks group testgear"),
        DeviceGone("/dev/usbtmc0 went away as it was opened"),
    ],
    ids=["permissions not applied yet", "node flapped"],
)
async def test_a_link_that_cant_be_opened_yet_isnt_probed(make_rig, failure):
    """Just after the 1 is written, udev may not yet have given the new node to the
    bench group, or the node may flap: a failed open sent nothing, so it isn't the
    link's probe. The wait polls on, and the next poll's probe passes."""
    rig = make_rig()
    await rig.initialize()
    rig.fail_opens = [failure]
    mark = len(rig.events)
    error = await rig.hang()
    assert rig.worker.state.health is Health.OK
    assert rig.polls == [REENUMERATION_POLL_S]
    assert rig.since(mark, "open") == [("open", 7)]
    assert "testgear" not in error.fault.tried and "went away" not in str(
        rig.worker.state.notices
    )


async def test_a_link_that_stays_unopenable_is_tried_once_per_call(make_rig):
    rig = make_rig()
    await rig.initialize()
    rig.fail_opens = [TransportError("no access: lacks group testgear")] * 1000
    attempts = rig.open_attempts
    await rig.hang()
    # The wait still ends at its 10 s, having tried the link at each poll.
    assert sum(rig.polls) == REENUMERATION_WAIT_S
    assert rig.open_attempts - attempts == len(rig.polls) + 1
    assert rig.worker.state.health is Health.QUARANTINED
    refusal = str(await rig.refused())
    assert "couldn't be opened" in refusal and "testgear" in refusal
    attempts = rig.open_attempts
    await rig.refused()
    assert rig.open_attempts - attempts == 1
    rig.fail_opens = []
    assert await rig.run(query("source.voltage")) == "5"


async def test_a_failed_scan_without_a_baseline_never_counts_as_a_reset_link(
    make_rig, monkeypatch
):
    """The connection's link couldn't be read as it opened, and the incident's scan
    of the USB devices fails (which ``Path.glob`` reads as no devices at all):
    nothing is re-authorized, and the device a later poll finds is taken as the
    dead link, not a reset one, though an earlier connection was on another devnum.
    A power cycle still ends the quarantine."""
    rig = make_rig()
    await rig.initialize()
    rig.power_cycle(devnum=8)
    with monkeypatch.context() as patch:

        def unreadable(usb, usb_path):
            raise OSError(errno.EIO, "a sysfs read failed")

        patch.setattr(SysfsUsb, "device_at", unreadable)
        assert await rig.run(query("source.voltage")) == "5"
    devices = rig.sysfs.root / "bus" / "usb" / "devices"
    scandir = os.scandir

    def fails_once(path):
        if Path(path) == devices:
            monkeypatch.setattr(os, "scandir", scandir)
            raise OSError(errno.EIO, "the scan of the USB devices failed")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", fails_once)
    mark = len(rig.events)
    await rig.hang()
    assert rig.writes() == []
    assert rig.since(mark, "open", "send") == [("send", "VOLTAGE?")]
    await rig.refused()
    assert rig.since(mark, "open", "send") == [("send", "VOLTAGE?")]
    rig.power_cycle(devnum=9)
    assert await rig.run(query("source.voltage")) == "5"


@pytest.mark.parametrize(
    "vid, pid, serial",
    [("05e6", "2230", "1234567"), ("0699", "03a4", "C000001")],
    ids=["a 2230", "another scope"],
)
async def test_a_different_device_on_the_node_gets_nothing_sent(
    make_rig, monkeypatch, vid, pid, serial
):
    """The node the probe opens turns out to belong to another instrument, plugged in
    where the scope was: its IDs or its serial aren't the scope's, so nothing is sent
    to it, and it isn't kept open."""
    rig = make_rig()
    rig.refuse_writes = True
    await rig.initialize()
    await rig.hang()
    rig.power_cycle(devnum=8)
    open_transport = rig.worker._open_transport
    other = FakeScope([])

    def another_device_on_the_node():
        assert open_transport().devnum == 8
        rig.sysfs.remove(0, USB_PATH)
        rig.sysfs.add(0, USB_PATH, vid=vid, pid=pid, serial=serial, devnum=9)
        return ScopeLink(other, 9, "its *IDN? is never asked")

    monkeypatch.setattr(rig.worker, "_open_transport", another_device_on_the_node)
    refusal = await rig.refused()
    assert other.events == [("open", 9), ("close",)]
    assert f"{vid}:{pid}, serial '{serial}'" in str(refusal)


@pytest.mark.parametrize(
    "usb_path, devnum",
    [(USB_PATH, 8), ("1-4", 7)],
    ids=["power-cycled", "moved to another bus"],
)
async def test_a_link_already_reset_is_probed_without_reauthorizing(
    make_rig, usb_path, devnum
):
    """The scope hangs, and is power-cycled or moved to another bus, where devnums
    are counted apart, before the incident looks for it. Its link is a reset one
    already, so nothing is written to the device, and the link gets its probe."""
    rig = make_rig()
    await rig.initialize()
    recover = rig.driver.recover

    def reset_first(ctx, error):
        rig.power_cycle(devnum=devnum, usb_path=usb_path)
        return recover(ctx, error)

    rig.driver.recover = reset_first
    mark = len(rig.events)
    error = await rig.hang()
    assert rig.writes() == []
    assert rig.since(mark, "open") == [("open", devnum)]
    assert rig.worker.state.health is Health.OK
    assert "it has re-enumerated since" in error.fault.tried


@pytest.mark.parametrize("record", ["reauthorize_started", "reauthorize_finished"])
async def test_a_journal_that_fails_leaves_the_scope_a_way_back(
    make_rig, monkeypatch, record
):
    """The journal can't record a re-authorization's start, so nothing is written to
    the device: a run that died half-way would leave it deauthorized with no record.
    Or it can't record the end. Either way the incident goes on, and a power cycle
    ends it."""
    rig = make_rig()
    rig.scope.recovers = False
    await rig.initialize()

    def fails(*args, **kwargs):
        raise JournalError("the disk is full")

    monkeypatch.setattr(rig.journal, record, fails)
    await rig.hang()
    written = [(USB_PATH, "0"), (USB_PATH, "1")]
    assert rig.writes() == ([] if record == "reauthorize_started" else written)
    rig.power_cycle(devnum=8)
    assert await rig.run(query("source.voltage")) == "5"


@pytest.mark.parametrize("inline", [True, False], ids=["inline", "later-call"])
async def test_a_drain_during_the_probes_open_sends_nothing(
    make_rig, monkeypatch, inline
):
    rig = make_rig()
    await rig.initialize()
    if not inline:
        rig.refuse_writes = True
        await rig.hang()
        rig.power_cycle(devnum=8)
    open_transport = rig.worker._open_transport

    def drained_during_the_open():
        transport = open_transport()
        open_link = transport.open

        def open_then_drain():
            open_link()
            rig.worker.drain()

        transport.open = open_then_drain
        return transport

    monkeypatch.setattr(rig.worker, "_open_transport", drained_during_the_open)
    mark = len(rig.events)
    if inline:
        await rig.hang()
        assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]
    else:
        with pytest.raises(UnitUnavailable):
            await rig.run(query("source.voltage"))
    assert rig.since(mark, "send") == ([("send", "VOLTAGE?")] if inline else [])
    assert rig.worker.draining and rig.worker.state.health is Health.QUARANTINED


async def test_a_probe_whose_set_up_met_a_fault_doesnt_pass(make_rig):
    """The driver's on_connect swallows the ambiguous I/O it met and returns: the
    probe still fails, and the link counts as probed."""
    rig = make_rig()
    await rig.initialize()

    def set_up(ctx):
        try:
            ctx.poison("the set-up's reply made no sense")
        except AmbiguousIO:
            pass

    rig.driver.hooks["on_connect"] = set_up
    mark = len(rig.events)
    await rig.hang()
    assert rig.worker.state.health is Health.QUARANTINED
    await rig.refused()
    assert rig.since(mark, "open") == [("open", 7)]


async def test_the_fault_names_the_hung_connections_node(make_rig, monkeypatch):
    """The probe opens a new node before the hung call's fault report is made: the
    report names the node, and reads the kernel log from the time, of the
    connection that hung."""
    rig = make_rig()
    kernel_log = []
    rig.worker._kernel_log = lambda usb_path, since: kernel_log.append(since) or []
    await rig.initialize()
    opened_wall = rig.worker._last_good_wall
    open_transport = rig.worker._open_transport

    def new_node():
        transport = open_transport()
        transport.node = "/dev/usbtmc1"
        return transport

    monkeypatch.setattr(rig.worker, "_open_transport", new_node)
    error = await rig.hang()
    assert rig.worker.state.health is Health.OK
    assert error.fault.node == "/dev/usbtmc0"
    assert kernel_log == [opened_wall]


# A re-authorization whose 1 wasn't written


@pytest.mark.parametrize("startup", [False, True], ids=["incident", "start-up"])
async def test_a_failed_restore_keeps_the_reauthorization_pending(
    make_rig, monkeypatch, startup
):
    """The 1 can't be written, so the device may still be deauthorized: its start
    stays pending in the journal, for the next start-up to finish."""
    rig = make_rig()
    write = discovery._write_authorized

    def ones_fail(directory, value):
        if value == "1":
            raise DiscoveryError(f"couldn't write 1 to {directory.name}: EACCES")
        write(directory, value)

    monkeypatch.setattr(discovery, "_write_authorized", ones_fail)
    if startup:
        rig.journal.reauthorize_started(
            "scope",
            usb_path=USB_PATH,
            vid="0699",
            pid="03a4",
            serial="C000000",
            devnum=7,
        )
        rig.sysfs.set_attribute(USB_PATH, "authorized", "0")
        rig.sysfs.remove_node(0, USB_PATH)
        await rig.initialize()
    else:
        await rig.initialize()
        error = await rig.hang()
        assert "may still be deauthorized" in error.fault.tried
    assert rig.sysfs.attribute(USB_PATH, "authorized") == "0"
    assert rig.journal.reauthorize_pending("scope") is not None
    assert [r["type"] for r in rig.reauthorizations()] == ["reauthorize_started"]
    notices = [
        record["detail"]["notice"]
        for record in rig.journal.recent_audit(100)
        if record["type"] == "notice" and "notice" in record["detail"]
    ]
    assert any("next start-up" in notice for notice in notices)


async def test_a_start_up_that_cant_read_the_device_keeps_the_reauthorization_pending(
    make_rig, monkeypatch
):
    """Start-up can't read the device in sysfs, so it couldn't try the repair: the
    start stays pending for a later run, with a notice."""
    rig = make_rig()
    rig.journal.reauthorize_started(
        "scope", usb_path=USB_PATH, vid="0699", pid="03a4", serial="C000000", devnum=7
    )
    rig.sysfs.set_attribute(USB_PATH, "authorized", "0")
    rig.sysfs.remove_node(0, USB_PATH)
    read = discovery._read_usb_device

    def fails_once(directory):
        monkeypatch.setattr(discovery, "_read_usb_device", read)
        raise OSError(errno.EIO, "the device couldn't be read")

    monkeypatch.setattr(discovery, "_read_usb_device", fails_once)
    await rig.initialize()
    assert rig.sysfs.attribute(USB_PATH, "authorized") == "0"
    assert rig.journal.reauthorize_pending("scope") is not None
    notices = [
        record["detail"]["notice"]
        for record in rig.journal.recent_audit(100)
        if record["type"] == "notice" and "notice" in record["detail"]
    ]
    assert any("couldn't be finished" in notice for notice in notices)


async def test_startup_finishes_a_reauthorization_with_new_ones_turned_off(make_rig):
    rig = make_rig()
    rig.driver.reauthorize_on_quarantine = False
    rig.journal.reauthorize_started(
        "scope", usb_path=USB_PATH, vid="0699", pid="03a4", serial="C000000", devnum=7
    )
    rig.sysfs.set_attribute(USB_PATH, "authorized", "0")
    rig.sysfs.remove_node(0, USB_PATH)
    await rig.initialize()
    assert rig.writes() == [(USB_PATH, "1")]
    assert rig.worker.state.health is Health.OK


class Quiet(Driver):
    """A driver with no outputs and no tools."""

    model = "quiet"
    reached_by = (Usbtmc(),)
    models = (ModelRow("TEKTRONIX", "MSO2024B", "03a4", True, frozenset({"v1.56"})),)
    vid = "0699"
    catalog_file = "keithley2230.json"
    family_label = "Quiet"
    checked_text = "an MSO2024B on firmware v1.56"
    untested_sentence = "It should work."


def test_check_driver_keeps_reenumeration_for_units_without_outputs():
    check_driver(Quiet)
    scope = {
        "quarantine_exit": "reenumeration",
        "reauthorize_on_quarantine": True,
        "quarantine_next_step": "power-cycle it",
    }
    check_driver(type("Scope", (Quiet,), scope))
    check_driver(type("Scope", (Quiet,), {"quarantine_exit": "reenumeration"}))
    for attributes, match in (
        (scope | {"output_bearing": True}, "output"),
        ({"reauthorize_on_quarantine": True}, "reauthorize_on_quarantine"),
        ({"quarantine_next_step": "power-cycle it"}, "quarantine_next_step"),
        ({"quarantine_exit": "replug"}, "quarantine_exit"),
        (scope | {"reauthorize_on_quarantine": 1}, "reauthorize_on_quarantine"),
        (scope | {"quarantine_next_step": " "}, "quarantine_next_step"),
    ):
        with pytest.raises(TypeError, match=match):
            check_driver(type("Bad", (Quiet,), attributes))


def test_the_app_gives_real_units_sysfs_and_simulated_ones_none(tmp_path):
    config_file = tmp_path / "bench.toml"
    bench = (TESTS / "fixtures" / "bench.toml").read_text(encoding="utf-8")
    config_file.write_text(f'state_dir = "{tmp_path / "state"}"\n{bench}')
    config = load_bench(config_file)
    for simulate, usb in ((False, SysfsUsb(Path("/sys"))), (True, None)):
        app = App(config, simulate=simulate)
        app.journal = Journal(tmp_path)
        worker = app._worker("supply", config.units["supply"])
        assert worker._usb == usb


def test_the_2230_keeps_the_bench_safe_exit():
    assert Keithley2230.quarantine_exit == "safe"
    assert Keithley2230.reauthorize_on_quarantine is False
    assert Keithley2230.quarantine_next_step is None
    check_driver(Keithley2230)
