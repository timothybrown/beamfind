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
from pathlib import Path

import pytest
from conftest import FakeClock, FakeDriver, FakeSysfs, FakeTransport
from test_workers_health import WAIT_S, health_catalog, query, wait_until

from beamfind.app import App
from beamfind.config import load_bench
from beamfind.instruments.base import Driver, ModelRow, ToolError, check_driver
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.journal import Journal
from beamfind.transports import discovery
from beamfind.transports.base import AmbiguousIO, DeviceGone
from beamfind.transports.discovery import DiscoveryError, SysfsUsb, find_usbtmc
from beamfind.workers import (
    NEXT_STEPS,
    REENUMERATION_NEXT_STEP,
    REENUMERATION_WAIT_S,
    Authority,
    Health,
    InstrumentWorker,
    Priority,
    UnitUnavailable,
)

pytestmark = pytest.mark.anyio

USB_PATH = "3-2.1"
READER = Authority("token-a", "session A", "none")
SAFE = Authority("token-a", "session A", "safe")
NEXT_STEP = "the fake scope stopped answering: power-cycle it, then call again"
DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


class ScopeDouble(FakeDriver):
    """A FakeDriver for a unit without outputs that leaves a quarantine by
    re-enumeration and re-authorizes its device once per quarantine. Its recover,
    like the scope's, quarantines with no I/O; it reads ``*IDN?`` to identify."""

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
    write to ``authorized``. ``events`` holds, in order: ``("open", devnum)``,
    ``("close",)``, ``("send", command)``, ``("authorized", usb_path, value)`` and
    ``("sleep", seconds)`` for every sleep but the wait's polls (``polls``)."""

    def __init__(self, tmp_path: Path, unit_config, monkeypatch, *, driver=None):
        self.driver = driver or ScopeDouble()
        self.clock = FakeClock()
        self.events: list[tuple] = []
        self.polls: list[float] = []
        self.scope = FakeScope(self.events)
        self.sysfs = FakeSysfs(tmp_path / "sys")
        self.journal = Journal(tmp_path)
        self.node_back_on_authorize = True
        self.refuse_writes = False
        self.gone_at_open = False
        self.during_pause = None  # called during the re-authorization's pause
        if isinstance(self.driver, ScopeDouble):
            self.ids = ("0699", "03a4", "C000000")
            unit = unit_config(
                name="scope", usb_serial="C000000", instrument_serial="C000000"
            )
        else:  # the 2230's double
            self.ids = ("05e6", "2230", "1234567")
            unit = unit_config()
        self.plug(devnum=7)
        real_write = discovery._write_authorized

        def write(directory: Path, value: str) -> None:
            if self.refuse_writes:
                raise DiscoveryError(
                    f"couldn't write {value} to {directory}/authorized: EACCES"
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

    def plug(self, *, devnum: int) -> None:
        vid, pid, serial = self.ids
        self.sysfs.add(0, USB_PATH, vid=vid, pid=pid, serial=serial, devnum=devnum)

    def power_cycle(self, *, devnum: int) -> None:
        """Off and on again: a new devnum, every old link dead, any hang over."""
        self.sysfs.remove(0, USB_PATH)
        self.plug(devnum=devnum)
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
        vid, pid, serial = self.ids
        node = find_usbtmc(
            vid, (pid,), serial, sysfs_root=self.sysfs.root, dev_root=self.sysfs.dev
        )
        if node is None or self.gone_at_open:
            raise DeviceGone("no usbtmc node for the scope")
        devnum = int(self.sysfs.attribute(node.usb_path, "devnum"))
        return ScopeLink(self.scope, devnum, self.driver.idn_reply())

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


async def test_a_reauthorization_that_failed_its_second_check_resets_nothing(make_rig):
    rig = make_rig()
    await rig.initialize()

    def replaced():
        rig.sysfs.set_attribute(USB_PATH, "serial", "C000099")

    rig.during_pause = replaced
    mark = len(rig.events)
    await rig.hang()
    rig.sysfs.set_attribute(USB_PATH, "serial", "C000000")  # the scope, devnum 7
    assert rig.writes() == [(USB_PATH, "0"), (USB_PATH, "1")]  # written back
    [_, finished] = rig.reauthorizations()
    assert "C000099" in finished["result"]
    await rig.refused()
    assert rig.since(mark, "open") == []  # devnum 7, not reset: never probed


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
    # The next power cycle gets its own one probe.
    del rig.driver.hooks["on_connect"]
    rig.power_cycle(devnum=9)
    assert await rig.run(query("source.voltage")) == "5"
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


@pytest.mark.parametrize(
    "field, value",
    [("serial", "C000001"), ("pid", "0399"), ("devnum", 8), ("usb_path", "3-2.9")],
)
async def test_startup_leaves_a_device_that_isnt_the_journals_alone(
    make_rig, field, value
):
    rig = make_rig()
    record = {
        "usb_path": USB_PATH,
        "vid": "0699",
        "pid": "03a4",
        "serial": "C000000",
        "devnum": 7,
    }
    rig.journal.reauthorize_started("scope", **record | {field: value})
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
    # The device goes away as a power cycle's probe opens it (_lost).
    rig.power_cycle(devnum=8)
    rig.gone_at_open = True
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
    """Simulated, the App gives the worker no USB access: the incident says
    re-authorization isn't available, nothing is opened, and the quarantine
    stands."""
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


class Quiet(Driver):
    """A driver with no outputs and no tools."""

    model = "quiet"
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
    example = (DEPLOY / "bench.example.toml").read_text(encoding="utf-8")
    config_file.write_text(f'state_dir = "{tmp_path / "state"}"\n{example}')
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
