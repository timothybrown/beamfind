"""The App (Design 5): the process-wide objects every connection shares.

It holds the bench file, the drivers and their catalogs, the tool registry, the
journal, the leases, arming and one worker per unit. Connections come and go; the
App is built once, before the first is accepted (Design 5.1).

- **Construction** (which ``beamfindd --check`` also runs) loads the drivers, builds
  one per unit, loads each catalog and fills the registry. It opens no device and
  creates or writes no file, so a check never changes anything. A driver that can't
  load, a unit naming a driver that doesn't exist, a catalog naming a live-state
  predicate its driver can't establish, two tools with one name, or drivers whose
  paragraphs would take the server's instructions to Claude Code's cut
  (``server.check_instructions``, Task 8) raise ``ConfigError``: the service doesn't
  start. A driver's paragraph over its budget on a bench whose instructions fit is
  a logged warning and a start-up notice instead (Task 13b's fix round 3).
- **Drivers** are the package's, the entry points', and the drop-in files in
  ``drivers_dir`` (Design 6). The daemon passes the ``instruments`` folder beside
  the bench file, by default ``~/.config/beamfind/instruments/`` (Task 22);
  with None there are no drop-ins.
- **start()** creates the state directory, the journal and the lease manager,
  reads the journal's incomplete intents (for bench_status), compares the
  loaded limits with ``limits-written.json``, and opens the capture store.
  Opening the store writes nothing (it only checks its folders' types), so a disk
  that stalls writes can't hold up start-up and bench_safe with it: the store's
  first stage clears abandoned stages, and its next prune clears what an
  interrupted prune left in ``.trash``. Start-up prunes nothing, since the capture
  path prunes before each capture. A store that can't open becomes a notice in
  bench_status. Start-up
  builds the workers, lends each driver its services (``Driver.attach``: the
  leases, the stimulus stamps, the wall clock, the state directory and its
  worker's background schedule), restores the service timers on a thread, starts
  the workers, freezes the registry and queues each worker's initialization.
  The timer loops then submit due stops on the safe route. Startup never waits
  for a device, so the tool list answers while instruments initialize.
  An instrument without outputs whose driver
  couldn't attach takes no call but bench_safe's (``unattached``).
- **The transport of a unit whose driver declares** ``no_class_requests``, as every
  scope's does, sends no USBTMC class control request: every
  transport its worker opens, its driver's own ``open_transport``'s included, is
  barred from them first (``bar_class_requests``; Global Constraints: a clear sent
  while the MSO2024B was busy hung its USB link until a power cycle). One that
  can't be barred, anything but a UsbtmcTransport over the real node's or the
  simulator's port, fails the unit closed at the first open that yields one, which
  may be the first, made at start-up, or a later one after a re-enumeration, once
  the unit has connected: from then it never connects, a notice says why, and it
  takes no call but bench_safe's (``unattached``), as for a failed attach. One with
  outputs is never told to refuse calls: it can't be opened, so each says why itself.
- **The limits record.** ``limits-written.json`` holds each unit's limits as
  Beamfind last wrote them. At start-up a field the file loosened against it is a
  standing "raised by hand" line in that unit's notices, until Beamfind next
  changes that unit's limits. A file that is the newest unfinished limits change's
  own (a crash between its rename and its record) is adopted for that unit only.
  A file that the newest bench-file change that didn't fail wrote (a limits change
  or bench_file_edit) is Beamfind's own: a unit it has that the record doesn't, one
  an edit added, is recorded with no notice. Every unit the record has is compared
  as usual, so its standing lines stay.
- **Bench-file changes and the freeze.** ``commit_bench`` renames a unit's change
  into the bench file and publishes it with ``swap_unit``, under the writer's lock.
  Any failure once the rename has landed freezes the service (``frozen_reason``,
  logged as an error, and a notice in bench_status and each unit's status): until
  a restart, the workers run only reads, turn-offs and hand-backs, and a connect
  installs only caps that tighten (``Keithley2230.on_connect``).
- **Edits that wait for a restart.** ``commit_edit`` renames bench_file_edit's
  change and publishes only the file's configuration (``file_config``) and a line
  in ``waiting_for_restart``: the running units keep what they loaded. While a line
  waits, the limits tools refuse (``check_writable_bench``). A unit an edit removed,
  or gave another instrument serial, is ``retiring``: ``authorize`` refuses its every
  energizing commit, so until the restart it only reads and turns off. An edit that
  goes ahead because the unit never passed identity, or removes it unread, retires it
  before the rename (``retire_if``). ``restart`` is the tools' way to that
  restart, which the daemon sets only when systemd starts the service again.
- **No turn-off waits on an edit's disk work.** An edit in the setup tools' thread
  holds the writer's lock across reads, a check and writes. Every caller of the
  writer on a worker goes through ``bench_access``, which refuses at once while an
  edit runs, and such an edit (``bench_edit``) starts only once none is inside, so
  a worker, and a bench_safe queued behind it, never waits on that lock for it.
- **stop()** sets ``draining`` first, so no new call starts, drains every worker at
  once, then waits for them together. ``unfinished`` then names each unit whose work
  didn't finish, with why, in words that say whether anything was journaled. An
  instrument whose outputs mustn't outlast the service (``TimerHooks.clean_stop``)
  has them turned off at once if a service timer is pending.
- **Calls in flight.** ``calls`` counts, by tool name, the calls the server has let
  past its draining check and not yet answered (Task 22). The server counts a call
  in the same step on the event loop as the check, so the daemon's idle check sees
  every call that could still reach a worker. Only the event loop changes it.
- **Time.** ``monotonic`` and ``sleep`` reach every part that waits or measures time:
  the workers, the drivers, arming, and in simulate mode each transport and simulated
  port. A test's fake clock is then the only clock (Global Constraints). Leases run
  on ``wall``, the wall clock, because they persist across restarts, and so do the
  stimulus stamps below: one wall clock for them and for whatever is compared with
  them. ``boot`` counts time asleep too: every grant ends on it as well as on
  ``monotonic`` (``Arming``). A custom monotonic clock needs an explicit ``boot`` for
  grants and service timers. A test can pass its one fake clock for both readings.
- **Simulate mode** gives each unit one simulated device for the life of the App, so
  its state survives reopening, and opens a fresh transport and port around it on
  every open, as a replug would: for a serial driver, a
  ``SerialTransport`` over a simulated serial port at the unit's line settings,
  with the instrument at the cable's far end. Simulators are refused without
  simulate mode: a test that forgot it must not open the real instruments. A
  simulated unit's kernel log is the simulated one, which reads nothing, and a
  simulated unit that leaves a quarantine by re-enumeration (a scope) gets its
  device's simulated USB link (``SimUsb``) in place of the real ``/sys``, so its
  recovery runs simulated too.
- **The worker's gate** (Global Constraints, Task 11): ``admit`` claims the unit's
  lease as an item leaves the queue, ``authorize`` checks an energizing commit's
  final values, ``authorize_limits`` checks a raise of limits (approved in Claude
  Code's prompt only), ``finished`` ends the claim, and ``on_generation`` and
  ``on_unreachable`` end the grants on a connection replaced or lost. ``authorize``
  and ``authorize_limits`` run under the worker's item lock, so they are synchronous
  and in memory: they never wait on the event loop.
- **When a call sent its stimulus** (Plan 2's arm watch). ``finished`` also
  remembers, for each session, when each of its calls that wrote sent its stimulus,
  on ``wall``: the moment just before its last counted write, whether or not it
  committed. ``stimulus_snapshot`` finds those since a scope's arm, on units other
  than the scope, while the arm is pending: they are kept with the arm, bounded, and
  go when it ends. Without an arm it finds the newest: each session keeps its newest
  stamp on each unit, in memory, for the service's life, a few hundred bytes for
  each session seen. A restart forgets them all. A call's stamp is there only once
  it ends, so ``admit`` also records each admitted call as running, bench_safe's
  included, and ``finished`` clears that as it keeps the stamp, under one lock:
  ``stimulus_snapshot`` also names the session's calls still running on other
  units, both answers from one look.
- **Remote while held** (Design 5.2; Task 31). ``hold`` tells each worker who holds
  its unit: ``"taken_back"`` once the user took its panel back, ``"held"`` while any
  session has a lease (grace included) or a claim on it, else ``"free"``. A worker
  hands its unit back once it is free: after each item, every ``hand_back_poll_s``
  while idle, and when ``request_hand_backs`` asks (bench_release does).
  ``on_taken_back`` records a takeover: it ends the unit's leases and grants, and
  journals it. A lease file set aside at start-up (it couldn't be read or used) may
  have held a takeover, now lost, so every unit in the bench file is taken back as
  if its panel had been (final review F14, backlog 3), with a notice saying why:
  writes need bench_reclaim.
"""

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import threading
import time
from annotationlib import Format
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import (
    AbstractContextManager,
    ExitStack,
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Final

import anyio
import anyio.to_thread

from beamfind import benchfile
from beamfind.arming import Arming, LevelRange, outside_limits
from beamfind.bench_tools import bench_tool_specs
from beamfind.benchfile import BenchFile, Candidate, RenamedButUnfinished, Written
from beamfind.capture_tools import capture_tool_specs
from beamfind.catalog.model import Catalog, is_request, load_catalog
from beamfind.command_tools import command_tool_specs
from beamfind.config import BenchConfig, ChannelLimit, ConfigError, UnitConfig
from beamfind.effects import Effect
from beamfind.instruments.base import (
    Driver,
    DriverServices,
    ToolError,
    known_by_cable,
)
from beamfind.instruments.loader import load_drivers
from beamfind.journal import SETUP_AUDIT, Journal, JournalError, public_id
from beamfind.kept import Kept
from beamfind.kernlog import kernel_lines
from beamfind.leases import UNUSABLE_FILE, LeaseManager
from beamfind.limits import ChannelPolicy, LimitsError, PolicyValue, classify
from beamfind.network_setup import network_setup_spec
from beamfind.registry import Registry
from beamfind.report import report_tool_specs
from beamfind.scope.captures import CaptureRefused, CaptureStore
from beamfind.scope.counting import CountingScope
from beamfind.scope.watch import PendingArm
from beamfind.service_timer import (
    BOOTTIME_REQUIRED,
    TIMER_AUTHORITY,
    TIMER_ITEM_S,
    TIMER_LABEL,
    TimerBook,
    TimerHooks,
    Wakeup,
    run_timer,
    suspend_counting_clock,
)
from beamfind.setup_record import DeviceLocks, SetupRecord
from beamfind.setup_tools import (
    EDIT_RUNNING,
    EDIT_WAITING,
    WRITER_BUSY,
    removed_refusal,
    setup_tool_specs,
)
from beamfind.sim.ar488 import SimAr488
from beamfind.sim.kernel import SimDevice, SimKernelPort
from beamfind.sim.serial_port import SimLineDevice, SimSerialPort
from beamfind.sim.usb import SimUsb
from beamfind.sim.usb import kernel_lines as sim_kernel_lines
from beamfind.sim.usbgpib import SimUsbGpib, SimUsbGpibPort
from beamfind.sim.vxi11 import SimAnswerer, SimGateway, SimOnLink
from beamfind.stores import make_directories, sync_directory
from beamfind.transports import ar488
from beamfind.transports.base import ReplyKind, Transport
from beamfind.transports.discovery import SysfsUsb, UsbAccess
from beamfind.transports.open import (
    OWN_PORT,
    Ar488,
    Serial,
    UsbGpib,
    Vxi11,
    gpib_address,
    kinds_of,
    link_of,
)
from beamfind.transports.usbtmc import (
    ForeignTransport,
    _without_class_requests,
)
from beamfind.workers import (
    BENCH_FILE_FROZEN,
    DOOR,
    HAND_BACK_POLL_S,
    IDN_ENTRY,
    NO_GRANT,
    TAKEN_BACK,
    Authority,
    Health,
    Hold,
    InstrumentWorker,
    Priority,
    Refused,
    SequenceContext,
    UnitState,
)

log = logging.getLogger(__name__)

# The routes whose commits authorize checks; "none" and "safe" never commit.
_APPROVED_ROUTES = ("prompt", "arming")
# A raise of limits drops protection: the user approves each one in Claude Code's
# prompt, never through an arming grant (authorize_limits).
RAISE_NEEDS_PROMPT = "raising limits needs the user's approval in Claude Code's prompt"
_RAISE_ROUTES = {
    "none": "this call wasn't approved there: the tool isn't marked (a bug in its"
    " driver)",
    "arming": "an arming grant never covers a raise",
}
_FIELDS = (("volts", "V"), ("amps", "A"))
_LIMITS_WRITTEN = "limits-written.json"
CLEAN_STOP_LABEL = "service stop"
# The freeze's reason until the failure is described (which can't fail either).
_UNFINISHED = "the bench file was replaced, but the change didn't finish in memory"
# How waiting_for_restart names each edit's action.
_EDITED = {"add": "added", "change": "changed", "remove": "removed"}
# The journal's kinds of intent that write the bench file: the limits tools', and
# bench_file_edit's.
_LIMITS_KINDS = ("limits_lower", "limits_raise")
_BENCH_FILE_KINDS = (*_LIMITS_KINDS, "bench_edit")
type _LimitsRecord = dict[str, dict[str, dict[str, PolicyValue]]]


@dataclass(frozen=True)
class SessionInfo:
    """Who is calling: the session's token (the bridge's or the CLI's, never shown,
    so it is left out of the repr), its label, this connection's ID and the peer's
    uid where the platform gives it."""

    token: str = field(repr=False)
    label: str
    connection_id: str
    peer_uid: int | None

    @property
    def public_id(self) -> str:
        """The ID shown in place of the token (Task 3)."""
        return public_id(self.token)


class App:
    """See the module docstring."""

    def __init__(
        self,
        config: BenchConfig,
        *,
        simulate: bool = False,
        sims: dict[str, SimDevice | SimLineDevice | SimGateway | SimAr488]
        | None = None,
        sim_state_dir: Path | None = None,
        sim_kill_after: str | None = None,
        sim_stall_after: str | None = None,
        drivers_dir: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        boot: Callable[[], float] | None = None,
        wall: Callable[[], float] = time.time,
        hand_back_poll_s: float | None = HAND_BACK_POLL_S,
        bench_file: BenchFile | None = None,
    ) -> None:
        if not simulate and (
            sims is not None
            or sim_state_dir is not None
            or sim_kill_after is not None
            or sim_stall_after is not None
        ):
            raise ValueError(
                "simulators are for simulate mode only: without simulate=True the App"
                " opens the real instruments"
            )
        for name, value in (("sleep", sleep), ("monotonic", monotonic), ("wall", wall)):
            if not callable(value):
                raise TypeError(f"{name} must be callable, not {value!r}")
        if boot is None and monotonic is time.monotonic:
            boot = _sleep_clock()
        elif boot is not None and not callable(boot):
            raise TypeError(f"boot must be callable, not {boot!r}")
        given = dict(sims or {})
        unknown = sorted(given.keys() - config.units.keys())
        if unknown:
            raise ValueError(
                f"simulators given for {', '.join(unknown)}, which the bench file"
                " doesn't name"
            )

        self.config = config
        self.file_config: BenchConfig = self.config
        self.bench_file = bench_file
        self.limits_revision = dict.fromkeys(config.units, 0)
        self.frozen_reason: str | None = None
        self.hand_raised: dict[str, list[str]] = {}
        self._frozen_limit_units: dict[str, tuple[UnitConfig, UnitConfig]] = {}
        # None until start-up records it (``_open_limits_record``); empty once
        # Beamfind has written it with no unit's limits in it.
        self._limits_written: _LimitsRecord | None = None
        # The drivers folder the check loads from, for the setup tools.
        self.drivers_dir = None if drivers_dir is None else Path(drivers_dir)
        # One line for each edit bench_file_edit wrote since start-up, and the units
        # it removed or gave another serial (module docstring).
        self.waiting_for_restart: list[str] = []
        self.retiring: set[str] = set()
        self.removed: set[str] = set()  # the units removed since start-up
        # What each unit's removal unread may give for its approval: each text was true
        # when bench_file_read or a refusal gave it.
        self.offered: dict[str, set[str]] = {}
        # The thread running an edit (bench_edit), and how many worker-side callers
        # of the writer are inside bench_access, under the gate's lock.
        self._edit_gate = threading.Condition()
        self._editor: int | None = None
        self._bench_users = 0
        self.simulate = simulate
        self.scan_root: Path | None = None if simulate else Path("/sys")
        self.sleep = sleep
        self.monotonic = monotonic
        self.boot = boot
        self.wall = wall
        # Set first by stop(), or by the daemon's drain_if_idle, so the server
        # refuses new calls (Task 22).
        self.draining = False
        # The tools' restart (``daemon.restart_if_idle``, bound), set by the
        # daemon only when systemd starts the service again; None otherwise.
        self.restart: Callable[..., Awaitable[dict]] | None = None
        # The calls past the server's draining check, by tool name (module
        # docstring); and after stop(), each unit that didn't finish, with why.
        self.calls: Counter[str] = Counter()
        self.unfinished: dict[str, str] = {}
        self.registry = Registry()
        self.arming = Arming(monotonic, boot)
        # Made by start().
        self.workers: dict[str, InstrumentWorker] = {}
        self.kept = Kept()  # the newest results of the tools that read
        # Each timed instrument's service timer book, by name, made at start-up
        # (``_restore_timers``).
        self._timer_books: dict[str, TimerBook] = {}
        self._timer_tasks: list[asyncio.Task[None]] = []
        self._timer_supervisor: asyncio.Task[None] | None = None
        self._stopping_timers = False
        # The units whose drivers attached their services (``Driver.attach``), and
        # why calls to each unit without outputs whose driver didn't are refused,
        # or to each scope unit whose opener gave a transport the guard can't bar.
        self.attached: set[str] = set()
        self._unattached: dict[str, str] = {}
        self.journal: Journal | None = None
        self.setup_log = Journal(config.state_dir, audit=SETUP_AUDIT)
        self.leases: LeaseManager | None = None
        self.capture_store: CaptureStore | None = None
        # Capture reads take these permits, so bench_safe's audit writes keep the
        # default thread permits.
        self.capture_read_limiter = anyio.CapacityLimiter(4)
        # And the tools' other reads of the disk (a scope's kept setups, the audit
        # log, the command index): a disk that stalls them never holds a default
        # thread, which a turn-off needs (a lease check, a new connection).
        self.disk_read_limiter = anyio.CapacityLimiter(4)
        self.setup_limiter = anyio.CapacityLimiter(1)
        # Setup's first contacts (bench_identify), each of which may wait for its
        # instrument: apart from the setup tools' one thread. The locks they share with
        # the workers' opens, and the record of what was asked.
        self.identify_limiter = anyio.CapacityLimiter(4)
        self.device_locks = DeviceLocks()
        self.setup_record = SetupRecord(config.state_dir)
        # What setup heard behind a network adapter since this start, by its address and
        # link: the driver's model, and the adapter's *IDN? reply (``network_setup``).
        self.network_answers: dict[
            tuple[str, str | None], tuple[str, str, str | None]
        ] = {}
        # The journal's intents with no outcome, read at start (bench_status).
        self.incomplete: list[dict] = []
        # Problems found starting, for bench_status.
        self.notices: list[str] = []
        self.drivers: dict[str, Driver] = {}
        # Each unit's catalog: the instance its worker uses, which direct commands
        # are parsed with too (Task 20).
        self.catalogs: dict[str, Catalog] = {}
        self.sims: dict[str, SimDevice | SimLineDevice | SimGateway | SimAr488] = {}
        # Each session's newest stimulus stamp on each unit (``_stamp``),
        # unit -> (stimulus_wall, recorded, label), where ``recorded`` counts the
        # stamps kept, so that of two at one time the later one wins; and the label
        # of each call admitted and not yet finished, by (session, unit)
        # (``stimulus_snapshot``). A session is kept by its token's SHA-256, so no
        # token is kept.
        self._writes: dict[str, dict[str, tuple[float, int, str]]] = {}
        self._recorded = 0
        self._running: dict[tuple[str, str], str] = {}
        self._writes_lock = threading.Lock()
        self._sim_state_dir = None if sim_state_dir is None else Path(sim_state_dir)
        self._started = False
        self._hand_back_poll_s = hand_back_poll_s

        self.driver_classes: dict[str, type[Driver]] = load_drivers(self.drivers_dir)
        catalogs: dict[type[Driver], Catalog] = {}
        entries: dict[tuple[object, ...], str] = {}
        for name, unit in config.units.items():
            cls = self.driver_classes.get(unit.driver)
            if cls is None:
                raise ConfigError(
                    f"instrument {name}: there is no driver for {unit.driver!r}; the drivers"
                    f" are {', '.join(sorted(self.driver_classes)) or 'none'}"
                )
            driver = cls(unit, sleep=sleep)
            # Two of them can have the same name, and on their USB side the same number. With
            # only those, the "off" of one could pass for the other's.
            if driver.known_by_its_cable and unit.usb_port is None:
                raise ConfigError(
                    f"instrument {name} needs usb_port, the USB port that its cable is in, in"
                    " place of usb_serial: that number can be the same on another one"
                )
            # Else each could undo what the other set, and the looser limits would hold.
            if serial := unit.instrument_serial:
                own: tuple[object, ...] = (cls.one_of(), serial)
                if known_by_cable(cls, serial):
                    cable = unit.usb_serial.strip(), unit.usb_port, unit.address
                    own += (unit.usb_vid, unit.usb_pid, *cable)
                first = entries.setdefault(own, name)
                if first != name and driver.known_by_its_cable and "/" in serial:
                    raise ConfigError(
                        f"{name} and {first} would have the same name, {serial}: these"
                        " supplies give no serial number, so Beamfind couldn't tell their"
                        " timers and records apart. Only one of them can be in the bench file"
                    )
                if first != name:
                    raise ConfigError(
                        f"{first} and {name} are the same instrument: both have a"
                        f" {cls.model} driver and instrument_serial {serial}. Keep one of"
                        " them"
                    )
            catalog = catalogs.get(cls)
            if catalog is None:
                catalog = load_catalog(cls.catalog_path())
                _check_predicates(cls, catalog)
                _check_framing(cls, catalog)
                _check_manual(cls, catalog)
                _check_question(cls, catalog)
                catalogs[cls] = catalog
            self.drivers[name] = driver
            self.catalogs[name] = catalog
            for spec in driver.tool_specs(name):
                self.registry.add(spec)
            if simulate:
                sim = given.get(name)
                if sim is None:
                    sim = self._simulator(driver, unit, sim_kill_after, sim_stall_after)
                self.sims[name] = sim
        for spec in [
            *bench_tool_specs(self),
            *setup_tool_specs(self),
            network_setup_spec(),
            *command_tool_specs(self),
            *capture_tool_specs(),
            *report_tool_specs(self),
        ]:
            self.registry.add(spec)
        from beamfind.server import check_instructions  # server imports this module

        for warning in check_instructions(
            {name: type(d) for name, d in self.drivers.items()}
        ):
            log.warning("%s", warning)
            self.notices.append(warning)

    def _simulator(
        self,
        driver: Driver,
        unit: UnitConfig,
        kill_after: str | None,
        stall_after: str | None,
    ) -> SimDevice | SimLineDevice | SimGateway | SimAr488:
        """The unit's simulated device, built once (it reads a state file that
        exists, but writes nothing until it is used), on the App's clock if its
        builder takes one."""
        build = type(driver).simulator
        if build is None:
            raise ConfigError(
                f"instrument {unit.name}: the {driver.model} driver has no simulator, so it"
                " can't run simulated"
            )
        state_file = (
            None
            if self._sim_state_dir is None
            else self._sim_state_dir / f"{unit.name}.json"
        )
        # A builder that takes a clock gets the App's, so the device keeps the
        # same time as the worker and the simulated port around it.
        options = {"clock": self.monotonic} if _takes_clock(build) else {}
        return build(unit, state_file, kill_after, stall_after, **options)

    # Starting and stopping

    async def start(self) -> None:
        """Refuse a second start and check the clocks before opening state."""
        if self._started:
            raise RuntimeError("the App has already started")
        # Check the clock chosen for arming. With the system clock even a
        # bench without a timed instrument needs CLOCK_BOOTTIME at start-up.
        if self.boot is None:
            if self.monotonic is time.monotonic:
                raise RuntimeError(BOOTTIME_REQUIRED)
            timed = [d for d in self.drivers.values() if d.service_timer() is not None]
            if timed:
                raise RuntimeError(
                    f"A {timed[0].instrument_label} timer needs an explicit boot"
                    " clock with a custom monotonic clock."
                )
        self._started = True
        await anyio.to_thread.run_sync(self._open_state)
        self.workers = {
            name: self._worker(name, unit) for name, unit in self.config.units.items()
        }
        for name, notices in self.hand_raised.items():
            self.workers[name].state.notices.extend(notices)
        try:
            self._attach_drivers()
            timers = await self._restore_timers()
            for driver in self.drivers.values():
                await anyio.to_thread.run_sync(driver.read_journal, self.journal)
            await anyio.to_thread.run_sync(self._read_left_on)
            assert self.leases is not None
            # A takeover from before this start keeps its notice (Task 31), saying
            # why if the lease file couldn't be read (F14).
            for name, record in self.leases.taken_back_snapshot().items():
                if name in self.workers:
                    why = UNUSABLE_FILE if record["detail"] == UNUSABLE_FILE else None
                    self.workers[name].mark_taken_back(record["since_epoch"], why=why)
            for worker in self.workers.values():
                worker.start()
            self.registry.freeze()
            for worker in self.workers.values():
                worker.initialize()
            if timers:
                # start() and stop() can run in different tasks. Give the group
                # its own parent and register all timers before start returns.
                self._timer_supervisor = asyncio.create_task(
                    self._supervise_timers(timers), eager_start=True
                )
        except BaseException:
            # Nothing is left half-started: every worker started is stopped again.
            with anyio.CancelScope(shield=True):
                await self.stop(0.0)
            raise

    def _read_left_on(self) -> None:
        """What the last run turned on and hadn't read off (``UnitState.left_on``)."""
        assert self.journal is not None
        try:
            for name, last in self.journal.left_on_last().items():
                if name in self.workers:
                    self.workers[name].take_left_on(last)
        except JournalError, TypeError:
            log.exception("couldn't read what was left on")

    async def _supervise_timers(
        self, timers: list[tuple[TimerHooks, TimerBook, Wakeup]]
    ) -> None:
        async with asyncio.TaskGroup() as group:
            for hooks, book, wakeup in timers:
                task = group.create_task(
                    self._run_timer(hooks, book, wakeup), eager_start=True
                )
                self._timer_tasks.append(task)

    async def _run_timer(
        self, hooks: TimerHooks, book: TimerBook, wakeup: Wakeup
    ) -> None:
        """Report a lost timer without cancelling any other instrument's timer."""
        try:
            await run_timer(
                book,
                wakeup,
                submit=self.workers[book.unit].submit,
                stamps=self,
                turn_off=hooks.turn_off,
            )
        except asyncio.CancelledError:
            if not self._stopping_timers:
                log.error(
                    "%s: service timer stopped unexpectedly (cancelled)", book.unit
                )
                _report_stopped(book)
            raise
        except Exception:
            log.exception("%s: service timer stopped unexpectedly", book.unit)
        else:
            log.error("%s: service timer stopped unexpectedly (returned)", book.unit)
        _report_stopped(book)

    async def _restore_timers(self) -> list[tuple[TimerHooks, TimerBook, Wakeup]]:
        """Replay before the workers take their first readings. Each driver with
        a service timer (``Driver.service_timer``) makes and keeps its own book,
        and each wakes independently so a slow stop on one never delays
        another."""
        assert self.journal is not None
        timers = []
        for name, driver in self.drivers.items():
            hooks = driver.service_timer()
            if hooks is None:
                continue
            wakeup = Wakeup()
            worker = self.workers[name]
            book = hooks.new_book(
                name,
                self.config.state_dir,
                state=worker.state,
                clock=self.boot,
                wall=self.wall,
                edit_notices=worker._edit_notices,
                on_change=wakeup.set,
            )
            book.in_doubt = partial(getattr, worker, "link_remade")
            standing = partial(_overdue, book, driver.unit.limits, ahead=True)
            worker.standing_timers = standing
            self._timer_books[name] = book
            problems = await anyio.to_thread.run_sync(book.restore_from, self.journal)
            for problem in problems:
                self.notices.append(f"{name} service timer reported {problem}")
            timers.append((hooks, book, wakeup))
        return timers

    def _open_state(self) -> None:
        """The state directory, made if missing; the journal, the leases, captures
        and incomplete intents; and, with a bench file, the limits record
        (``_open_limits_record``). File I/O, so start() runs it on a thread."""
        state_dir = self.config.state_dir
        make_directories(state_dir)
        if self._sim_state_dir is not None:
            self._sim_state_dir.mkdir(parents=True, exist_ok=True)
        self.journal = Journal(state_dir)
        self.leases = LeaseManager(state_dir, clock=self.wall)
        try:
            capture_store = CaptureStore(state_dir / "captures", clock=self.wall)
        except (OSError, CaptureRefused) as e:
            message = f"couldn't open the capture store at start: {e}"
            log.error("%s", message)
            self.notices.append(message)
        else:
            self.capture_store = capture_store
        if self.leases.set_aside is not None:
            # Final review F14 (backlog 3): a takeover the file held may be lost, so
            # every unit is taken back, recorded as at a takeover.
            log.error(
                "the lease file was set aside (%s): every instrument is taken back until"
                " the user approves bench_reclaim",
                self.leases.set_aside,
            )
            for name in self.config.units:
                self.on_taken_back(name, UNUSABLE_FILE)
        try:
            self.incomplete = self.journal.incomplete()
        except JournalError as e:
            # Starting anyway keeps bench_safe available; the workers wait their
            # start-up time when they can't read it either (Task 12).
            message = f"couldn't read the journal's incomplete intents at start: {e}"
            log.error("%s", message)
            self.notices.append(message)
        if self.bench_file is not None:
            self._open_limits_record(self.bench_file)

    def _limits_record_now(self) -> _LimitsRecord:
        """The limits record as Beamfind last wrote it, which may be empty (every
        unit with limits removed); only before start-up has recorded it, each
        running driver's policies."""
        if self._limits_written is not None:
            return self._limits_written
        return {
            name: self._unit_policies(driver) for name, driver in self.drivers.items()
        }

    def _unit_policies(self, driver: Driver) -> dict[str, dict[str, PolicyValue]]:
        if driver.limits_model is None:
            return {}
        return {name: dict(driver.policy(name)) for name in driver.unit.limits}

    def _open_limits_record(self, writer: BenchFile) -> None:
        """Compare the loaded policies with the last ones written by Beamfind."""
        current = {
            name: self._unit_policies(driver) for name, driver in self.drivers.items()
        }
        path = self.config.state_dir / _LIMITS_WRITTEN
        try:
            raw = json.loads(path.read_bytes())
        except FileNotFoundError:
            raw = None
        except (OSError, ValueError, RecursionError) as e:
            self._limits_record_problem(f"couldn't compare {_LIMITS_WRITTEN}: {e}")
            raw = None
        else:
            if not isinstance(raw, dict):
                self._limits_record_problem(
                    f"couldn't compare {_LIMITS_WRITTEN}: expected a table of instruments"
                )
                raw = None

        if raw is None:
            self._limits_written = current
        else:
            # A crash between a limits change's rename and its record: the file is
            # that change's, so its unit's limits are adopted with no notice. Every
            # other unit is compared with the record as usual. A unit that a file of
            # Beamfind's own has and the record doesn't is recorded quietly.
            adopted, own = self._adopt_limits(writer.sha256)
            baselines = raw
            if adopted in current:
                baselines = {**raw, adopted: current[adopted]}
            self._limits_written, repaired = self._compare_limits(
                baselines, current, quiet_new=own
            )
            # JSON numbers and booleans can compare equal even after type repair.
            if not repaired and self._limits_written == raw:
                return
        try:
            self._write_limits_record(self._limits_written)
        except OSError as e:
            self._limits_record_problem(f"couldn't save {_LIMITS_WRITTEN}: {e}")

    def _adopt_limits(self, loaded_hash: str | None) -> tuple[str | None, bool]:
        """What the journal says of the loaded file: the unit whose limits change
        wrote it, if the newest limits intent did and didn't fail (nothing is
        renamed on a failure), else None; and whether it is Beamfind's own, written
        by the newest bench-file change that didn't fail (``_own_file``)."""
        assert self.journal is not None
        if loaded_hash is None:
            return None, False
        try:
            operations = self.journal.operations()
        except JournalError as e:
            self._limits_record_problem(f"couldn't check the last limits change: {e}")
            return None, False
        own = _own_file(operations, loaded_hash)
        for op in reversed(operations):
            detail = op["detail"]
            if detail.get("kind") in _LIMITS_KINDS:
                if (
                    op["status"] in ("pending", "done", "unknown")
                    and detail.get("sha256_after") == loaded_hash
                ):
                    return op["unit"], own
                return None, own
        return None, own

    def _compare_limits(
        self, raw: dict, current: _LimitsRecord, *, quiet_new: bool = False
    ) -> tuple[_LimitsRecord, bool]:
        """Keep comparable baselines and replace unusable entries from the file.
        With ``quiet_new`` (the file is Beamfind's own), a unit the record lacks
        is recorded with no notice: an edit added it."""
        baseline: _LimitsRecord = {}
        repaired = False
        for unit, policies in current.items():
            baseline[unit] = {}
            previous = raw.get(unit)
            if not isinstance(previous, dict) and policies:
                # A unit added since the record was written, or an entry that
                # isn't a table: one line for the unit, and its limits recorded now.
                baseline[unit] = dict(policies)
                repaired = True
                if previous is None and quiet_new:
                    continue  # an edit added it to a file of Beamfind's own
                self.hand_raised.setdefault(unit, []).append(
                    f"no limits are recorded for {unit} in {_LIMITS_WRITTEN} yet,"
                    " so none were compared; they are recorded now"
                    if previous is None
                    else f"couldn't compare {_LIMITS_WRITTEN}: {unit}'s entry isn't"
                    " a table of channels; its limits are recorded again now"
                )
                continue
            model = self.drivers[unit].limits_model
            for channel, policy in policies.items():
                assert model is not None
                table = previous.get(channel) if isinstance(previous, dict) else None
                try:
                    if not isinstance(table, dict):
                        raise LimitsError("expected a table of fields")
                    old = model.parse_complete(channel, table)
                except (LimitsError, RecursionError) as e:
                    baseline[unit][channel] = policy
                    repaired = True
                    self.hand_raised.setdefault(unit, []).append(
                        f"{channel}: couldn't compare {_LIMITS_WRITTEN}: {e}"
                    )
                    continue
                baseline[unit][channel] = dict(old)
                for key, new in policy.items():
                    direction = model.direction(key, old[key], new)
                    if direction in ("looser", "changed"):
                        action = "raised" if direction == "looser" else "changed"
                        shown = _shown_as(self.drivers[unit], channel, policy, "now ")
                        self.hand_raised.setdefault(unit, []).append(
                            f"{channel} {key} {action} by hand:"
                            f" {json.dumps(old[key])} → {json.dumps(new)}{shown}"
                        )
        return baseline, repaired

    def _limits_record_problem(self, message: str) -> None:
        if not self.drivers:
            self.notices.append(message)
        for name in self.drivers:
            self.hand_raised.setdefault(name, []).append(message)

    def _write_limits_record(self, limits: _LimitsRecord) -> None:
        path = self.config.state_dir / _LIMITS_WRITTEN
        data = (json.dumps(limits, indent=2, allow_nan=False) + "\n").encode()
        temporary = benchfile._write_beside(path, data, sync=True)
        try:
            os.replace(temporary, path)
            sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)

    def check_writable_bench(self, *, edits_waiting_ok: bool = False) -> None:
        """Refuse a change unless the service can write its bench file: the limits
        tools also while an edit waits for a restart, which ``edits_waiting_ok``
        (bench_file_edit's) allows."""
        self.check_bench_state(edits_waiting_ok=edits_waiting_ok)
        assert self.bench_file is not None
        with self.bench_access(edits_waiting_ok=edits_waiting_ok):
            unchanged = self.bench_file.unchanged()
        if not unchanged:
            raise ToolError(f"the bench file has changed on disk: {benchfile.RESTART}")

    def check_bench_state(self, *, edits_waiting_ok: bool = False) -> None:
        """``check_writable_bench``'s checks that read memory only, never the disk:
        a removal's first step on a worker, before its outputs read off."""
        if self.bench_file is None:
            raise ToolError(benchfile.NO_BENCH_FILE)
        if self.frozen_reason is not None:
            raise ToolError(BENCH_FILE_FROZEN)
        if self.waiting_for_restart and not edits_waiting_ok:
            raise ToolError(EDIT_WAITING)

    @contextmanager
    def bench_access(self, *, edits_waiting_ok: bool = False) -> Iterator[None]:
        """Around a use of the bench-file writer: refuse at once (ToolError) while
        an edit runs on another thread (``bench_edit``), and, unless
        ``edits_waiting_ok``, while one waits for a restart. It never waits, so a
        worker never waits on the writer's lock for an edit's disk work. The thread
        running the edit itself passes."""
        with self._edit_gate:
            if self._editor == threading.get_ident():
                counted = False
            elif self._editor is not None:
                raise ToolError(EDIT_RUNNING)
            elif self.waiting_for_restart and not edits_waiting_ok:
                raise ToolError(EDIT_WAITING)
            else:
                self._bench_users += 1
                counted = True
        try:
            yield
        finally:
            if counted:
                with self._edit_gate:
                    self._bench_users -= 1
                    self._edit_gate.notify_all()

    @contextmanager
    def bench_edit(self, *, on_worker: bool) -> Iterator[None]:
        """Around one bench_file_edit, from its first look at the file to its
        outcome. In the setup tools' thread it waits for an edit running on a
        worker, then claims the writer and waits for every caller already inside
        ``bench_access`` to leave, before it touches the writer's lock. On a
        worker (a removal) it never waits: another edit running, or any caller
        inside ``bench_access``, is a refusal, so a change already admitted on
        another worker never waits on the writer's lock for the removal's disk
        work."""
        me = threading.get_ident()
        with self._edit_gate:
            if on_worker and self._editor is not None:
                raise ToolError(EDIT_RUNNING)
            if on_worker and self._bench_users:
                raise ToolError(WRITER_BUSY)
            while self._editor is not None:
                self._edit_gate.wait()
            self._editor = me
        try:
            if not on_worker:
                with self._edit_gate:
                    while self._bench_users:
                        self._edit_gate.wait()
            yield
        finally:
            with self._edit_gate:
                self._editor = None
                self._edit_gate.notify_all()

    def commit_edit(
        self,
        candidate: Candidate,
        op_id: str,
        unit: str,
        action: str,
        running: UnitConfig | None = None,
    ) -> Written:
        """Rename bench_file_edit's change into the bench file and publish it
        (``_publish_edit``), freezing on any failure once the rename has landed.
        Run within ``bench_edit``."""
        if self.bench_file is None:
            raise ToolError(benchfile.NO_BENCH_FILE)
        if self.frozen_reason is not None:
            raise ToolError(BENCH_FILE_FROZEN)
        renamed: list[bool] = []
        retired = unit in self.retiring
        try:
            return self.bench_file.commit(
                candidate,
                op_id,
                publish=partial(self._publish_edit, unit, action, op_id, running),
                replaced=lambda: renamed.append(True),
            )
        except BaseException as e:
            if not renamed and not isinstance(e, RenamedButUnfinished):
                if not retired:  # the edit's last check may have retired it
                    self.retiring.discard(unit)
                    if worker := self.workers.get(unit):
                        worker.state.left_unread = False
                raise
            if action == "remove":
                self.retiring.add(unit)  # first: the file no longer has it
            self._freeze(e)
            raise

    def controlled_since_start(self, unit: str) -> str | None:
        """Why Beamfind may have controlled ``unit`` since the service started, or
        owe it a turn-off: it passed identity on some connection, or a service timer
        stands for it. None if neither. A stop that goes on is neither: it may be for one
        that never answered. In memory only."""
        worker = self.workers.get(unit)
        if worker is not None and worker.state.ever_identified:
            return f"{unit} has passed its identity check since Beamfind started"
        book = self._timer_books.get(unit)
        reasons = [] if book is None else book.busy_reasons(stops=False)
        return reasons[0] if reasons else None

    def retire_if(
        self, unit: str, holds: Callable[[UnitState], bool], *, unread: bool = False
    ) -> bool:
        """Retire ``unit`` if ``holds`` is true of its state, for an edit about to be
        renamed on that ground, such as that it never passed identity; False, with nothing
        changed, if it isn't. The check and the retiring are one step under the lock that
        its first identity is recorded and each turn-on commits under, so whatever comes
        later finds it retired, and nothing energizing is ever sent to it. ``unread``:
        the edit removes it without its outputs read off (``UnitState.left_unread``).
        ``commit_edit`` takes this back if nothing was renamed."""
        worker = self.workers.get(unit)
        if worker is None:  # added since start-up, so never connected to
            return True
        with worker.commit_barrier():
            if not holds(worker.state):
                return False
            self.retiring.add(unit)
            if unread:
                worker.state.left_unread = True
                worker.state.left_at = worker.state.snapshot_at
        return True

    def _publish_edit(
        self,
        unit: str,
        action: str,
        op_id: str,
        running: UnitConfig | None,
        config: BenchConfig,
    ) -> None:
        """Under the writer's lock, in rename order: a removed unit retires before
        anything else; then the file's configuration and the line saying the edit
        waits for a restart; last, a removed unit's limits leave the limits record
        (a failure there freezes the service, with the rest already published). The
        running units and their drivers are untouched, but for ``running``: the unit's
        entry with the notes on its wiring that the edit changed and nothing else, which
        count at once."""
        if action == "remove":
            self.retiring.add(unit)
            self.removed.add(unit)
        self.file_config = config
        if running is not None:
            self._take_notes(unit, running)
            return
        self.waiting_for_restart.append(f"{unit} {_EDITED[action]} (op {op_id})")
        if action == "remove":
            limits = self._limits_record_now()
            if unit in limits:
                limits = {name: kept for name, kept in limits.items() if name != unit}
                self._write_limits_record(limits)
                self._limits_written = limits

    def _take_notes(self, unit: str, new: UnitConfig) -> None:
        """Put ``new`` onto the running instrument, which is its entry with other notes on
        its wiring. What was approved for the old wiring ends, if more than a date changed.
        No timer does, and nothing at the instrument."""
        driver, worker = self.drivers[unit], self.workers[unit]
        old = driver.unit
        with worker.commit_barrier():
            driver.take_notes(new)
            worker.unit = new
        units = {**self.config.units, unit: new}
        self.config = self.config.model_copy(update={"units": units})
        self._end_if_rewired(unit, old, new)

    def _end_if_rewired(self, unit: str, old: UnitConfig, new: UnitConfig) -> None:
        if (old.wiring, old.current_jack) == (new.wiring, new.current_jack):
            return
        self.workers[unit].state.rewired += 1
        # A request that's being approved is refused too, as after a loss.
        self.arming.revoke_unit(unit, lost=True, why=f"{unit}'s wiring note changed")

    def commit_bench(self, unit: str, candidate: Candidate, op_id: str) -> Written:
        """Rename and publish one unit's change, freezing on an unfinished rename."""
        if self.bench_file is None:
            raise ToolError(benchfile.NO_BENCH_FILE)
        if self.frozen_reason is not None:
            raise ToolError(BENCH_FILE_FROZEN)
        old = self.drivers[unit].unit
        # Set by the writer the moment the rename lands, before any step that can
        # fail: from then on any failure freezes, whatever it is (a SystemExit
        # too) and whether or not it arrives as RenamedButUnfinished.
        renamed: list[bool] = []
        try:
            with self.bench_access():
                return self.bench_file.commit(
                    candidate,
                    op_id,
                    publish=partial(self.swap_unit, unit),
                    replaced=lambda: renamed.append(True),
                )
        except BaseException as e:
            if not renamed and not isinstance(e, RenamedButUnfinished):
                raise
            # The freeze first: nothing below may skip it. A swap that refused the
            # candidate has set it already.
            refused = self.frozen_reason is not None
            self._freeze(e)
            if not refused:
                self._freeze_targets(unit, old, candidate)
            raise

    def begin_safe(self) -> None:
        """Begin a bench_safe on every unit at once: each unit's epoch moves in one
        step, under every unit's commit barrier, so from the moment any unit's
        commit point can see it, every unit's refuses each call made before it
        (Sol's re-review of Task 8). In memory, with no I/O; bench_safe calls it
        before it ends the arming grants, never holding the arming lock."""
        with self._commit_barriers():
            for name in sorted(self.workers):
                self.workers[name].safe_epoch_moved()

    @contextmanager
    def _commit_barriers(self) -> Iterator[None]:
        """Every unit's commit barrier, taken in one fixed order (sorted by name),
        so ``begin_safe`` and ``_freeze`` never wait on each other in a cycle."""
        with ExitStack() as barriers:
            for name in sorted(self.workers):
                barriers.enter_context(self.workers[name].commit_barrier())
            yield

    def _freeze(self, e: BaseException) -> None:
        """Freeze the service for ``e``: first, to a fixed reason, then to ``e``
        described (which can't fail either), logged as an error. The freeze is
        published under every worker's commit barrier, so each commit in flight
        either refuses at its commit point or committed before it (Sol's review of
        Task 8). The barriers are held briefly, never across I/O."""
        try:
            with self._commit_barriers():
                self.frozen_reason = _UNFINISHED
        finally:
            self.frozen_reason = _UNFINISHED  # frozen, whatever happened above
        self.frozen_reason = benchfile.describe_error(e)
        log.error("%s", self.frozen_notice())

    def frozen_notice(self) -> str | None:
        """While frozen, the line bench_status and every unit's status show: what
        the freeze allows, the restart, and why; otherwise None."""
        reason = self.frozen_reason
        if reason is None:
            return None
        return (
            f"{BENCH_FILE_FROZEN}. Until then Beamfind only reads instruments, requests"
            f" stops and hands back control. What failed: {reason}"
        )

    def _freeze_targets(self, unit: str, old: UnitConfig, candidate: Candidate) -> None:
        """While frozen, the candidate's policies are the unit's cap targets, if the
        running driver accepts them (ruling F1 refined); otherwise, however the check
        fails, the running policies stay the targets."""
        try:
            new = candidate.config.units[unit]
            self.drivers[unit]._check_replacement(new)
        except Exception as e:  # noqa: BLE001 - logged; the running caps stay
            log.warning(
                "instrument %s: the renamed bench file's limits can't be checked against"
                " the running driver (%s), so its running caps stay the targets"
                " while frozen",
                unit,
                benchfile.describe_error(e),
            )
            return
        self._frozen_limit_units[unit] = old, new

    def swap_unit(self, unit: str, config: BenchConfig) -> None:
        """Publish just this unit under the writer's lock, in rename order."""
        driver = self.drivers[unit]
        old = driver.unit
        try:
            unit_config = config.units[unit]
            updated = self.config.model_copy(
                update={"units": {**self.config.units, unit: unit_config}}
            )
            driver.replace_unit(unit_config)
        except BaseException as e:
            # Refused, or the check itself failed, before anything was assigned:
            # frozen first, with the running policies still the cap targets.
            self._freeze(e)
            raise
        self.config = updated
        worker = self.workers.get(unit)
        if worker is not None:
            worker.unit = unit_config
            self._end_if_rewired(unit, old, unit_config)  # a raise can change it too
        self.limits_revision[unit] += 1
        self.file_config = config
        limits = {**self._limits_record_now(), unit: self._unit_policies(driver)}
        self._write_limits_record(limits)
        self._limits_written = limits
        notices = self.hand_raised.pop(unit, [])
        if worker is not None and notices:
            worker._edit_notices(
                lambda standing: [n for n in standing if n not in notices]
            )

    async def stop(self, drain_s: float) -> bool:
        """Set ``draining``, drain every worker, then wait up to ``drain_s`` for them
        all together. A committed sequence or bench_safe still running, or a timed
        instrument's turn-off queued or running, prevents a clean stop. The service
        log and ``unfinished`` name each affected instrument and say what could be
        checked and journaled, including any failure to stop its worker.

        An instrument with a service timer gets its stop marker only once every
        other worker has stopped, in the time left, so a timer that falls due
        while another instrument drains still finds its worker taking turn-offs.
        A timer due by the time its loop is cancelled that hasn't read off, for
        whatever reason, also prevents a clean stop.

        One whose driver declares a ``clean_stop`` is also turned off at once if its
        timer is pending, behind whatever its worker had in flight and beside the
        others' drain. Its worker then stops last too, so until then its timer or
        bench_safe can try again. A timer still pending at the end prevents a clean
        stop however far ahead its deadline is, and ``unfinished`` says how to stop
        the instrument at its panel."""
        if (
            not isinstance(drain_s, (int, float))
            or isinstance(drain_s, bool)
            or not math.isfinite(drain_s)
            or drain_s < 0
        ):
            raise ValueError(
                f"the drain time is a finite number of seconds, not {drain_s!r}"
            )
        self.draining = True
        self.unfinished = {}
        workers = list(self.workers.values())
        for worker in workers:  # every unit refuses new calls before any waiting
            worker.drain()
        finished: dict[str, bool] = {}
        began = self.monotonic()
        timed = self._timed_units()
        # Only a running timer can still submit: its instrument stops last.
        last = timed if self._timer_supervisor is not None else {}
        clean_stops = {n: stop for n in timed if (stop := self._clean_stop(n))}
        others = [w for w in workers if w.unit.name not in last]
        timed_workers = [w for w in workers if w.unit.name in last]

        async def stop_one(worker: InstrumentWorker, drain_s: float) -> None:
            name = worker.unit.name
            try:
                finished[name] = await worker.stop(drain_s)
            except Exception:
                log.exception("%s: couldn't stop the worker", name)
                finished[name] = False
                self.unfinished[name] = (
                    "its worker couldn't be stopped (the service log has why)"
                )

        # Queued before any waiting, behind whatever each worker has in flight.
        turn_offs = [
            asyncio.create_task(
                self._turn_off_at_stop(w, clean_stops[w.unit.name]), eager_start=True
            )
            for w in timed_workers
            if w.unit.name in clean_stops
        ]
        try:
            async with anyio.create_task_group() as tg:
                for worker in others:
                    tg.start_soon(stop_one, worker, drain_s)
                if turn_offs:
                    tg.start_soon(partial(asyncio.wait, turn_offs, timeout=drain_s))
            if timed_workers:
                # Each timed instrument's worker kept taking turn-offs meanwhile,
                # its timer still running: now it stops too, within the same bound.
                left = max(0.0, drain_s - (self.monotonic() - began))
                async with anyio.create_task_group() as tg:
                    for worker in timed_workers:
                        tg.start_soon(stop_one, worker, left)
        finally:
            # Keep taking due stops through the drain. A stop already queued
            # outlives this wait if the drain time ran out.
            for turn_off in turn_offs:
                turn_off.cancel()
            if self._timer_supervisor is not None:
                self._stopping_timers = True
                for task in self._timer_tasks:
                    task.cancel()
                with anyio.CancelScope(shield=True):
                    await self._timer_supervisor
                self._timer_supervisor = None
                self._timer_tasks.clear()
        # The timer loops could submit while another worker was still draining.
        # Check without another wait, now that no timer can queue another OFF.
        for worker in workers:
            name = worker.unit.name
            if name in self.unfinished:
                continue
            if not worker.turn_offs_finished() or not finished.get(name, False):
                why = worker.unfinished or "its worker didn't say why"
                self.unfinished[name] = why
                log.error(
                    "%s: the worker didn't finish within the %s s drain: %s",
                    name,
                    drain_s,
                    why,
                )
        # A timer due by now that hasn't read off: its worker may have exited
        # before the loop could submit it, or its OFF may have failed.
        for name, book in timed.items():
            driver = self.drivers[name]
            channels = driver.unit.limits
            if name in clean_stops:
                pending = _overdue(book, channels, ahead=True)
                stops = [c for c in book.stopping() if book.view(c) is None]
                pending = " and ".join(filter(None, [pending, *stops]))
                left_on = driver.service_timer().left_on()
                if not (pending or left_on) and name not in self.unfinished:
                    continue
                message = (
                    "The service stopped without confirming that"
                    f" {pending or ' and '.join(sorted(channels))} is off. It may still"
                    f" be on. {driver.panel_stop()} Use bench_safe when the service"
                    " returns and verify off."
                )
            elif late := _overdue(book, channels):
                message = (
                    f"The service timer could not confirm a stop on {late} before"
                    " shutdown. The output state is unknown. Check at the panel now."
                    " Use bench_safe when the service returns and verify off."
                )
            else:
                continue
            why = self.unfinished.get(name)
            self.unfinished[name] = message if why is None else f"{why} {message}"
            log.error("%s: %s", name, message)
        return not self.unfinished

    def timer_book(self, unit: str) -> TimerBook | None:
        return self._timer_books.get(unit)

    def _timed_units(self) -> dict[str, TimerBook]:
        """Each instrument with a service timer, by name: its book."""
        return dict(self._timer_books)

    def _clean_stop(self, name: str) -> Callable[[SequenceContext], bool] | None:
        """The turn-off a timed instrument's driver wants as the service stops."""
        hooks = self.drivers[name].service_timer()
        return None if hooks is None else hooks.clean_stop

    async def _turn_off_at_stop(
        self, worker: InstrumentWorker, clean_stop: Callable[[SequenceContext], bool]
    ) -> None:
        """Run ``clean_stop`` on the worker as the service stops, counted as a stimulus
        no session sent, and log how it went. If this wait is cancelled, it still runs
        if the worker gets to it."""
        name = worker.unit.name

        def item(ctx: SequenceContext) -> bool:
            self.sessionless_started(name, label=CLEAN_STOP_LABEL)
            sent = True
            try:
                sent = clean_stop(ctx)
            finally:
                self.record_stimulus(
                    name,
                    label=CLEAN_STOP_LABEL,
                    stimulus_wall=self.wall() if sent else None,
                )
            return sent

        failure, sent = None, False
        try:
            sent = await worker.submit(
                item,
                label=CLEAN_STOP_LABEL,
                authority=TIMER_AUTHORITY,
                writes=True,
                deadline_s=TIMER_ITEM_S,
                priority=Priority.SAFE,
                allow_unhealthy=True,
            )
        except Exception as e:  # noqa: BLE001 - logged, and the stop goes on
            failure = e
        channels = self.drivers[name].unit.limits
        if _overdue(self._timer_books[name], channels, ahead=True):
            log.warning(
                "%s: the turn-off at the service's stop wasn't confirmed, and its timer"
                " is still pending%s",
                name,
                "" if failure is None else f": {failure!r}",
            )
        elif failure is not None:
            log.info(
                "%s: couldn't be reached at the service's stop, and had no timer"
                " pending: %r",
                name,
                failure,
            )
        elif sent and not self._timer_books[name].stopping():
            log.info(
                "%s: turned off at the service's stop, while its timer was still"
                " running",
                name,
            )

    def _worker(self, name: str, unit: UnitConfig) -> InstrumentWorker:
        driver = self.drivers[name]
        if self.simulate:
            # The simulated USB link (never the real /sys) of a unit that leaves a
            # quarantine by re-enumeration, so its recovery runs simulated too.
            usb = _sim_usb(type(driver), unit, self.sims[name], self.monotonic)
            opener = _sim_opener(
                self.sims[name],
                type(driver),
                unit,
                self.monotonic,
                self.sleep,
                usb_path=None if usb is None else usb.usb_path,
            )
            kernel_log = sim_kernel_lines  # never the real journalctl
        else:
            usb = SysfsUsb(Path("/sys"))  # where a scope's recovery re-authorizes it
            opener = _device_opener(driver)
            kernel_log = kernel_lines
        if driver.no_class_requests is not None:
            opener = _without_class_requests(
                opener, name, self._fail_closed, driver.no_class_requests
            )
        assert self.journal is not None
        return InstrumentWorker(
            unit,
            driver,
            opener,
            self.catalogs[name],
            self.journal,
            admit=self.admit,
            authorize=self.authorize,
            authorize_limits=self.authorize_limits,
            finished=self.finished,
            on_generation=self.on_generation,
            on_unreachable=self.on_unreachable,
            drain_turn_offs=driver.service_timer() is not None,
            clock=self.monotonic,
            sleep=self.sleep,
            hold=self.hold,
            on_taken_back=self.on_taken_back,
            hand_back_poll_s=self._hand_back_poll_s,
            try_hold=self.try_hold,
            wall=self.wall,
            kernel_log=kernel_log,
            usb=usb,
            bench_frozen=lambda: self.frozen_reason is not None,
            frozen_limit_units=lambda: self._frozen_limit_units.get(name),
            frozen_notice=self.frozen_notice,
            device_lock=partial(self._device_lock, name, usb),
            behind_adapter=partial(self.behind_adapter, unit),
        )

    def behind_adapter(self, unit: UnitConfig) -> list[str]:
        """The instruments behind ``unit``'s network adapter, itself included."""
        units = self.config.units.values()
        return sorted(u.name for u in units if u.link and u.address == unit.address)

    def _device_lock(
        self, unit: str, usb: UsbAccess | None, usb_path: str | None
    ) -> AbstractContextManager[None]:
        """What a worker holds as it opens the device on ``usb_path``: the lock setup
        holds while it asks that same device who it is, never another's. Setup asks no
        device that the bench file or a worker has, nor takes its lock, so a turn-off has
        nothing to wait for here. A device that can't be read is opened without it."""
        device = None
        if usb is not None and usb_path is not None:
            try:
                device = usb.device_at(usb_path)
            except Exception as e:  # noqa: BLE001 - never a reason not to open it
                log.warning("%s: couldn't read USB path %s: %s", unit, usb_path, e)
        if device is None:
            return nullcontext()
        return self.device_locks.held(device.usb_path, device.devnum, unit=unit)

    def _attach_drivers(self) -> None:
        """Lend each driver its services (``Driver.attach``), once its worker is
        built and before any worker starts, recording each unit that attached
        (``attached``). A failed attach doesn't stop the service: a notice says so,
        and bench_safe stays available for every unit. A unit without outputs whose
        driver didn't attach takes no other call (``unattached``; its worker refuses
        them too); one with outputs takes them, so its turn-off is never refused
        for it, and its driver goes on without the services."""
        assert self.leases is not None
        for name, worker in self.workers.items():
            driver = self.drivers[name]
            try:
                services = DriverServices(
                    wall=self.wall,
                    state_dir=self.config.state_dir,
                    holds_lease=self.leases.holds_lease,
                    lease_epoch=self.leases.lease_epoch,
                    taken_back=self._taken_back,
                    setup_kept=self.leases.setup_kept,
                    mark_setup_kept=self.leases.mark_setup_kept,
                    stimulus_snapshot=self.stimulus_snapshot,
                    schedule_background=worker.schedule_background,
                )
                driver.attach(services)
            except Exception as e:
                log.exception("%s: the driver couldn't attach its services", name)
                failure = (
                    f"its driver couldn't attach its services ({type(e).__name__}: {e})"
                )
                if driver.output_bearing:
                    self.notices.append(
                        f"{name}: {failure}; its tools that need them fail (the"
                        " service log has more)"
                    )
                    continue
                refusal = (
                    f"{name} takes no calls: {failure} as the service started;"
                    " restart the service (the service log has more)"
                )
                worker.refuse_calls(refusal)
                self._unattached[name] = refusal
                self.notices.append(refusal)
            else:
                self.attached.add(name)

    def _fail_closed(self, name: str, error: ForeignTransport) -> None:
        """Refuse every call to unit ``name`` but bench_safe's from now on, as
        for a failed attach, with a notice: its opener gave a transport that can't
        be barred (``_without_class_requests``). On the unit's worker thread, once,
        at the first open that yields one, which may come after a re-enumeration
        once the unit has connected; from then its worker never connects. One with
        outputs gets the notice alone, since nothing refuses a turn-off."""
        why = str(error).removeprefix(f"{name}: ")
        refusal = (
            f"{name} takes no calls: {why}. The link in its driver's reached_by must open"
            " a UsbtmcTransport over the real node's port; restart the service once it"
            " does"
        )
        log.error("%s", refusal)
        if not self.drivers[name].output_bearing:
            self.workers[name].refuse_calls(refusal)
            self._unattached[name] = refusal
        self.notices.append(refusal)

    def unattached(self, unit: str | None) -> str | None:
        """Why a call to ``unit`` is refused because it couldn't be set up as the
        service started, or None: its driver couldn't attach its services
        (``_attach_drivers``), or, a scope, its opener gave a transport that can't be
        barred (``_fail_closed``). The server asks before a unit's own tool runs.
        Never for a unit with outputs, nor for a tool of no unit, such as
        bench_safe."""
        if unit is None:
            return None
        return self._unattached.get(unit)

    def hold(self, unit: str) -> Hold:
        """Who holds the unit (module docstring): ``"taken_back"``, ``"held"`` or
        ``"free"``; ``"free"`` before start(). It may wait on the lease lock."""
        leases = self.leases
        if leases is None:
            return "free"
        if leases.taken_back(unit) is not None:
            return "taken_back"
        return "held" if leases.is_held(unit) else "free"

    def _taken_back(self, unit: str) -> bool:
        """Whether the leases hold a takeover of ``unit`` (``DriverServices``)."""
        assert self.leases is not None
        return self.leases.taken_back(unit) is not None

    def try_hold(self, unit: str, timeout: float = 0.0) -> Hold | None:
        """``hold`` waiting at most ``timeout`` seconds: None if another thread holds
        the leases' lock (saving them, say) for longer. The worker's own lookups and
        bench_safe's ask this, so they never wait on the leases (rulings R73, R74)."""
        leases = self.leases
        if leases is None:
            return "free"
        state = leases.try_hold(unit, timeout)
        if state is None:
            return None
        taken_back, held = state
        return "taken_back" if taken_back else "held" if held else "free"

    def on_taken_back(self, unit: str, detail: str) -> list[dict]:
        """The user took ``unit``'s panel back: end every lease on it (its claims are
        kept), end its arming grants and refuse every request for one already begun
        (its takeover epoch), and journal it. Returns each lease that ended,
        as ``{"holder_id", "label", "purpose"}``, never with a token. It never
        raises: a failure is logged, and the takeover still stands on the unit."""
        ended: list[dict] = []
        try:
            if self.leases is not None:
                ended = self.leases.take_back(unit, detail)
        except Exception:
            log.exception("%s: couldn't record the takeover in the leases", unit)
        try:
            # Its takeover epoch moves too: a bench_arm begun before this is refused,
            # even if the unit is reclaimed before its grant (backlog 1).
            self.arming.revoke_unit(unit, reason=TAKEN_BACK, taken_back=True)
        except Exception:
            log.exception("%s: couldn't end the arming grants on the takeover", unit)
        try:
            if self.journal is not None:
                self.journal.event(
                    "taken_back", unit, {"detail": detail, "ended": ended}
                )
        except JournalError as e:
            log.error("%s: the audit log couldn't record the takeover: %s", unit, e)
        except Exception:
            log.exception("%s: couldn't journal the takeover", unit)
        return ended

    def request_hand_backs(self, units: list[str] | None = None) -> None:
        """Ask each worker (or those of ``units``) to hand its unit back if nobody
        holds it. It asks the leases, so call it off the event loop."""
        names = list(self.workers) if units is None else units
        for name in dict.fromkeys(names):
            worker = self.workers.get(name)
            if worker is None:
                continue
            try:
                worker.request_hand_back()
            except Exception:
                log.exception("%s: couldn't ask for the hand-back", name)

    # The worker's callbacks; they run on its thread.

    def admit(self, authority: Authority, unit: str, *, label: str) -> None:
        """As a writing item leaves the queue: bench_safe's pass; any other claims
        the unit's lease, or is refused (LeaseHeld, or Refused for a session the
        lease manager can't name). One admitted is recorded as running, by its own
        ``label``, until ``finished`` (``stimulus_snapshot``)."""
        if authority.route != "safe":
            assert self.leases is not None
            try:
                self.leases.claim(unit, authority.session, authority.label)
            except ValueError as e:
                raise Refused(str(e)) from e
        if authority.session is not None:
            with self._writes_lock:
                self._running[(_session_hash(authority.session), unit)] = label
        elif authority is DOOR:
            self.sessionless_started(unit, label=label)

    def authorize(
        self,
        authority: Authority,
        unit: str,
        generation: int,
        effect: Effect,
        values: dict[str, ChannelLimit | LevelRange],
        *,
        timer_s: float | str | None = None,
    ) -> None:
        """At an energizing commit, under the item's lock: refuse (Refused) unless
        the call was approved (Claude Code's prompt or an arming grant), every final
        value is within the unit's bench limits, as its driver resolves them
        (``ceilings``: a "none" is the channel's rating; a generator's value is a
        signed range, inside its signed limits, bounds included), and an armed
        call's grant covers them on this connection generation, with its output timer
        (``timer_s``) ending within the grant (ruling R76, D2(a)). No grant covers an
        instrument that nobody has confirmed, whenever it was given. First, on every
        route: never for a unit an edit removed from the bench file, or gave another
        serial (``retiring``). In memory only."""
        if unit in self.retiring:
            driver = self.drivers.get(unit)
            outputs = driver is None or driver.output_bearing
            removed = unit not in self.file_config.units
            raise Refused(removed_refusal(unit, outputs=outputs, removed=removed))
        route = authority.route
        if route == "none":
            raise Refused(
                f"a {effect.name} action wasn't approved: the tool isn't marked, so it"
                " can't energize (a bug in its driver)"
            )
        if route not in _APPROVED_ROUTES:
            raise Refused(f"a call on the {route!r} route never commits")
        unit_config = self.config.units.get(unit)
        if unit_config is None:
            raise Refused(f"{unit} isn't in the bench file")
        driver = self.drivers[unit]
        for channel, value in sorted(values.items()):
            if channel not in unit_config.limits:
                raise Refused(
                    f"{unit} {channel} has no limits in the bench file, so nothing"
                    " energizing is sent to it"
                )
            try:
                limit = driver.ceilings(channel)
            except NotImplementedError:
                raise Refused(
                    f"{unit} {channel}: the {driver.model} driver resolves no limits,"
                    " so nothing energizing is sent to it"
                ) from None
            if isinstance(limit, LevelRange):
                problem = outside_limits(value, limit)
                if problem is not None:
                    raise Refused(
                        f"{problem}. Requested {unit} {' '.join(driver.limit_lines(ranges={channel: value}))}."
                        f" Bench limits for {unit} {' '.join(driver.limit_lines(ranges={channel: limit}))}."
                        " Choose a range inside these limits."
                        if isinstance(value, LevelRange)
                        else f"{unit} {channel}: {problem}"
                    )
                continue
            if isinstance(value, LevelRange):
                raise Refused(
                    f"{unit} {channel}: its limits are volts and amps, so a signed"
                    " range can't be checked against them"
                )
            for name, symbol in _FIELDS:
                stated = getattr(value, name, None)
                most = getattr(limit, name)
                if (
                    not isinstance(stated, (int, float))
                    or isinstance(stated, bool)
                    or not math.isfinite(stated)
                    or stated < 0
                ):
                    raise Refused(
                        f"{unit} {channel}: {stated!r} {symbol} isn't a finite value of"
                        " at least 0"
                    )
                if not stated <= most:
                    raise Refused(
                        f"{unit} {channel}: {stated:g} {symbol} is above the bench"
                        f" file's limit of {most:g} {symbol}"
                    )
        if route == "arming":
            worker = self.workers.get(unit)
            if worker is not None and worker.unconfirmed:
                raise Refused(NO_GRANT.format(unit))
            if effect is not Effect.ENERGIZE:
                # A grant covers energizing actions only: never a destructive one,
                # whatever tool asks (bench_armed_call refuses those first).
                raise Refused(
                    f"an arming grant covers ENERGIZE actions only, not {effect.name}"
                )
            reason = self.arming.covers(
                authority.grant_id,
                authority.session,
                unit,
                generation,
                values,
                timer_s=timer_s,
                show=lambda ranges: driver.limit_lines(ranges=ranges),
            )
            if reason is not None:
                raise Refused(
                    f"the arming grant doesn't cover this call: {reason}"
                    + (
                        f" Requested {unit} {' '.join(driver.limit_lines(ranges=values))}."
                        f" Approved {' '.join(authority.grant_shown)}."
                        if authority.grant_shown
                        else ""
                    )
                )

    def authorize_limits(
        self,
        authority: Authority,
        unit: str,
        generation: int,
        before: Mapping[str, ChannelPolicy],
        after: Mapping[str, ChannelPolicy],
    ) -> None:
        """At a raise's commit (``SequenceContext.commit_limits``), under the item's
        lock: refuse (Refused) unless the call was approved in Claude Code's prompt
        (an arming grant never covers a raise); ``before`` and ``after`` each name
        exactly the channels with limits in the bench file; ``before`` is the
        policy in force on every one of them,
        compared as the values the file loads to; ``classify`` finds the change a
        raise; and each channel of ``after``, read whole (so a cap's need for a
        number and the model's cross-check see the whole channel), is one the
        driver accepts (``check_policy``: within the channel's rating, not the
        limits in force). In memory only. ``generation`` is the connection the
        gate checked; no grant is involved, so nothing here depends on it."""
        route = authority.route
        if route != "prompt":
            why = _RAISE_ROUTES.get(
                route, f"a call on the {route!r} route never raises them"
            )
            raise Refused(f"{RAISE_NEEDS_PROMPT}: {why}")
        unit_config = self.config.units.get(unit)
        if unit_config is None:
            raise Refused(f"{unit} isn't in the bench file")
        driver = self.drivers[unit]
        model = driver.limits_model
        if model is None:
            raise Refused(f"{unit}: the {driver.model} driver has no limits to raise")
        channels = set(unit_config.limits)
        if not channels or set(before) != channels or set(after) != channels:
            raise Refused(
                f"{unit}: a raise's before and after each name every channel with"
                f" limits in the bench file, and no other: its channels are"
                f" {', '.join(sorted(channels)) or 'none'}; before names"
                f" {', '.join(sorted(before)) or 'none'}, after names"
                f" {', '.join(sorted(after)) or 'none'}"
            )
        loaded: dict[str, dict[str, dict[str, PolicyValue]]] = {}
        for name, given in (("before", before), ("after", after)):
            loaded[name] = {}
            for channel, policy in sorted(given.items()):
                try:
                    loaded[name][channel] = dict(model.parse_complete(channel, policy))
                except (LimitsError, TypeError, AttributeError) as e:
                    raise Refused(f"{unit} {name}: {e}") from None
        for channel, policy in loaded["before"].items():
            current = dict(driver.policy(channel))
            if policy != current:
                raise Refused(
                    f"{unit} {channel}: before isn't the limits in force"
                    f"{_shown_as(driver, channel, current, 'now ')}."
                    f" Read {unit}_status again"
                    f" and refresh the proposed change. Current settings: {json.dumps(current)}"
                )
        try:
            kind = classify(model, loaded["before"], loaded["after"])
        except LimitsError as e:
            raise Refused(f"{unit}: {e}") from None
        if kind == "lower":
            raise Refused(
                f"{unit}: this change only lowers limits, so it isn't a raise"
            )
        if kind != "raise":
            raise Refused(f"{unit}: nothing changes, so there is nothing to raise")
        for channel, policy in loaded["after"].items():
            problem = driver.check_policy(channel, policy)
            if problem is not None:
                raise Refused(f"{unit} {problem}")

    def finished(
        self,
        authority: Authority,
        unit: str,
        wrote: bool,
        *,
        label: str,
        stimulus_wall: float | None,
    ) -> None:
        """When an admitted item ends: end its claim; one that wrote leaves the
        automatic lease (bench_safe's claims none). Then remember when its stimulus
        went out, for ``stimulus_snapshot``: ``stimulus_wall``, on ``wall``, is
        the moment just before its last counted write, whether or not it committed;
        None if it wrote nothing. ``label`` is the item's own, such as
        ``supply_output_on``, not the session's. bench_safe's turn-off is remembered
        too: a trigger it causes is one Beamfind caused. The call stops counting as
        running in the same step."""
        try:
            if authority.route != "safe":
                assert self.leases is not None
                self.leases.unclaim(unit, authority.session, authority.label, wrote)
        finally:
            if authority.session is not None:
                self._ended(authority.session, unit, stimulus_wall, label)
            elif authority is DOOR:
                self.record_stimulus(unit, label=label, stimulus_wall=stimulus_wall)

    def _ended(
        self, session: str, unit: str, stimulus_wall: float | None, label: str
    ) -> None:
        """Under one lock, so no reader sees the call neither running nor stamped:
        it stops running, and its stamp is kept (``_stamp``)."""
        key = _session_hash(session)
        with self._writes_lock:
            self._running.pop((key, unit), None)
            if stimulus_wall is None:
                return
            self._stamp(key, unit, stimulus_wall, label)

    def sessionless_started(self, unit: str, *, label: str) -> None:
        """An item no session sent (a hand-back, a dead-man turn-off) is about to
        write what changes the circuit: it counts as running for every session,
        under ``EVERY_SESSION``, until ``record_stimulus``. Any thread may call it;
        it does no I/O and never touches the leases."""
        with self._writes_lock:
            self._running[(EVERY_SESSION, unit)] = label

    def record_stimulus(
        self, unit: str, *, label: str, stimulus_wall: float | None
    ) -> None:
        """The sessionless item ends: as ``_ended``, in one lock step, it stops
        running and its stamp (on ``wall``; None if it wrote nothing) is kept under
        ``EVERY_SESSION``. No I/O, no lease."""
        with self._writes_lock:
            self._running.pop((EVERY_SESSION, unit), None)
            if stimulus_wall is None:
                return
            self._stamp(EVERY_SESSION, unit, stimulus_wall, label)

    def _stamp(self, key: str, unit: str, at: float, label: str) -> None:
        """With the lock held: keep the stamp if it is the newest under ``key`` on
        ``unit`` (a call that ends later may have sent its stimulus earlier), and with
        each pending arm on another unit that it counts for (its session's, or any
        with ``EVERY_SESSION``)."""
        self._recorded += 1
        for armed in self.drivers:
            arm = None if armed == unit else self._arm_on(armed)
            if arm and key in (_session_hash(arm.session_key), EVERY_SESSION):
                arm.keep((at, self._recorded, unit, label))
        units = self._writes.setdefault(key, {})
        if unit not in units or at >= units[unit][0]:
            units[unit] = (at, self._recorded, label)

    def _arm_on(self, unit: str) -> PendingArm | None:
        """With the lock held: the pending arm on ``unit``. An arm is set a little after
        its last READY read, so the first look at it hands it what was sent elsewhere
        in between. Every stamp looks here before it is kept. But of two that a session
        sent to one instrument before the arm was set, only the newer is still there."""
        driver = self.drivers.get(unit)
        arm = driver.pending_arm if isinstance(driver, CountingScope) else None
        if arm is not None and not arm.caught_up:
            arm.caught_up = True
            key = _session_hash(arm.session_key)
            for stimulus in self._newest_on_others(key, unit):
                # One dated later was sent before the clock was set back.
                if stimulus[0] <= arm.set_wall:
                    arm.keep(stimulus)
        return arm

    def stimulus_snapshot(
        self, session: str, unit: str, since_wall: float
    ) -> tuple[list[tuple[str, str]], list[tuple[str, float, str]]]:
        """What the session whose token is ``session`` has running, and wrote, on
        units other than ``unit``. From one look under one lock, so a call that
        ends meanwhile is seen either running or stamped, never neither.

        - The ``(unit, label)`` of each call admitted and not finished, bench_safe's
          included: its stimulus may have gone out already, but its stamp isn't
          there until it finishes.
        - Each ``(unit, stimulus_wall, label)`` at or after ``since_wall`` that the
          session's pending arm on ``unit`` keeps (``PendingArm.keep``), or, without
          an arm, only the newest. Oldest first by ``stimulus_wall``: a long call can
          end after a shorter one that sent its stimulus later. Of two at one time,
          the one recorded later comes later.

        The scope's fetch asks this. Any thread may call it; it never waits on
        I/O."""
        key = _session_hash(session)
        with self._writes_lock:
            return (
                self._running_on_others(key, unit),
                self._stimuli_on_others(key, unit, since_wall),
            )

    def _running_on_others(self, key: str, unit: str) -> list[tuple[str, str]]:
        """With the lock held: the running calls for the session hashed ``key``, a
        sessionless item's (``EVERY_SESSION``) counted as its own."""
        return sorted(
            (other, label)
            for (session, other), label in self._running.items()
            if session in (key, EVERY_SESSION) and other != unit
        )

    def _stimuli_on_others(
        self, key: str, unit: str, since_wall: float
    ) -> list[tuple[str, float, str]]:
        """With the lock held: the pending arm's stamps, or the newest one, for the
        session hashed ``key``, the sessionless stamps (``EVERY_SESSION``) counted as
        its own. The ``recorded`` counter is shared, so a tie goes to the stamp
        recorded later."""
        arm = self._arm_on(unit)
        if arm is not None and _session_hash(arm.session_key) == key:
            found = arm.stimuli
        else:
            found = self._newest_on_others(key, unit)[-1:]
        return [(other, at, label) for at, _, other, label in found if at >= since_wall]

    def _newest_on_others(
        self, key: str, unit: str
    ) -> list[tuple[float, int, str, str]]:
        """With the lock held: the newest stamp on each unit but ``unit``, of the session
        hashed ``key`` and of ``EVERY_SESSION``, oldest first."""
        return sorted(
            (at, recorded, other, label)
            for owner in (key, EVERY_SESSION)
            for other, (at, recorded, label) in self._writes.get(owner, {}).items()
            if other != unit
        )

    def on_generation(self, unit: str, generation: int) -> None:
        """A new connection to ``unit``: end the grants covering it, and refuse a
        grant later recorded on an older one."""
        self.arming.revoke_unit(unit, generation, why=f"{self._the(unit)} reconnected")
        book = self._timer_books.get(unit)
        if book is not None:
            by_timer = self.workers[unit].state.busy == TIMER_LABEL
            book.on_generation(generation, by_timer=by_timer)

    def on_unreachable(self, unit: str, health: Health) -> None:
        """The worker found ``unit`` absent or set it aside: end the grants covering
        it, so that from then on nothing else they cover is energized while this
        instrument can't be read or turned off. Its timer's obligation stays. In
        memory only, since a turn-off may come next."""
        what = (
            "couldn't be reached"
            if health is Health.ABSENT
            else "was set aside after a fault; if it still is, run bench_safe before"
            " arming again"
        )
        self.arming.revoke_unit(unit, lost=True, why=f"{self._the(unit)} {what}")

    def _the(self, unit: str) -> str:
        """``unit`` as a sentence names it: "the load", "the generator afg"."""
        label = self.drivers[unit].instrument_label
        return f"the {unit}" if label in (unit, "instrument") else f"the {label} {unit}"

    # For the server and the tools

    async def lease_call[T](self, method: Callable[..., T], *args: object) -> T:
        """Run a LeaseManager method off the event loop: those that save sync a file,
        and any may wait for another thread's sync. Its ValueError, for a bad or
        unknown session or bad arguments, becomes Refused with its text."""
        try:
            return await anyio.to_thread.run_sync(method, *args)
        except ValueError as e:
            raise Refused(str(e)) from e


# The key a sessionless item's stamp and running entry are kept under, counted as
# every session's own. Its "*" and "-" aren't hex, so no ``_session_hash`` is it.
EVERY_SESSION: Final[str] = "*every-session"


def _session_hash(token: str) -> str:
    """The name a session's stamps and running calls are kept under: its token's
    SHA-256."""
    return hashlib.sha256(token.encode()).hexdigest()


def _own_file(operations: list[dict], loaded_hash: str) -> bool:
    """Whether the newest bench-file intent that didn't fail (nothing is renamed on
    a failure) wrote the file whose hash is ``loaded_hash``: then nobody has edited
    it since Beamfind did."""
    for op in reversed(operations):
        if op["detail"].get("kind") in _BENCH_FILE_KINDS and op["status"] != "failed":
            return op["detail"].get("sha256_after") == loaded_hash
    return False


def _check_predicates(cls: type[Driver], catalog: Catalog) -> None:
    """A catalog's refuse_when predicates must be ones its driver can establish."""
    missing = sorted(set(catalog.predicates) - cls.predicates)
    if missing:
        raise ConfigError(
            f"{cls.catalog_path()}: its predicates {', '.join(missing)} aren't ones the"
            f" {cls.model} driver can establish"
            f" ({', '.join(sorted(cls.predicates)) or 'none'})"
        )


def _report_stopped(book: TimerBook) -> None:
    """``book.stopped()``, logged if it fails: a timer task that raised would
    cancel every other instrument's timer in the group."""
    try:
        book.stopped()
    except Exception:
        log.exception("%s: couldn't mark the service timer stopped", book.unit)


def _overdue(book: TimerBook, channels: Iterable[str], *, ahead: bool = False) -> str:
    """Each of ``channels`` whose service timer is due without a confirmed stop, with
    its deadline, such as "CH1 (due at 12:00:05)"; empty with none. With ``ahead``,
    each whose deadline is still to come too."""
    late = []
    for channel in sorted(channels):
        view = book.view(channel)
        if view is not None and (ahead or view["overdue"]):
            late.append(f"{channel} (due at {view['deadline']})")
    return " and ".join(late)


def _sleep_clock() -> Callable[[], float] | None:
    """Return the clock that counts time asleep, or None without ``CLOCK_BOOTTIME``.

    On the system clocks, ``App.start()`` refuses to start without a boot clock.
    On hosts without ``CLOCK_BOOTTIME``, the simulated daemon passes
    ``time.monotonic`` explicitly as its boot clock, bypassing this lookup.
    """
    try:
        return suspend_counting_clock()
    except RuntimeError:
        log.warning(
            "The real service cannot start without CLOCK_BOOTTIME to count time"
            " asleep. The simulated daemon uses the monotonic clock instead."
        )
        return None


def _shown_as(
    driver: Driver, channel: str, policy: Mapping[str, PolicyValue], prefix: str = ""
) -> str:
    """``policy`` on ``channel`` as a person is shown it, in brackets after
    ``prefix``, such as " (CH1 −1 V to +1 V at High Z)", for a driver that shows its
    limits its own way (``limit_lines``: a generator's signed range); nothing for
    any other driver, or for a policy that doesn't resolve."""
    try:
        lines = driver.limit_lines(policies={channel: policy})
    except LimitsError, KeyError, TypeError, ValueError:
        return ""
    return f" ({prefix}{lines[0]})" if lines else ""


def _takes_clock(build: Callable[..., object]) -> bool:
    """Whether a simulator builder takes ``clock`` by keyword: a ``clock`` that
    isn't positional-only, or ``**`` keywords. Its annotations are left
    unevaluated, so a name imported only for a type checker doesn't break it."""
    parameters = inspect.signature(
        build, annotation_format=Format.FORWARDREF
    ).parameters
    clock = parameters.get("clock")
    if clock is not None:
        return clock.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _check_question(cls: type[Driver], catalog: Catalog) -> None:
    """The catalog's identity query is the one that the driver declares, which is all that
    may go to an instrument before anyone knows who it is."""
    entry = next((e for e in catalog.entries if e.id == IDN_ENTRY), None)
    wire = None if entry is None or entry.query is None else entry.query.wire
    if wire is not None and wire != cls.identity_question():
        raise TypeError(
            f"{cls.__qualname__} asks an instrument who it is with"
            f" {cls.identity_question()}, and its catalog's {IDN_ENTRY} is {wire}"
        )
    if (sequence := cls.identity_sequence) and sequence.remote is not None:
        entry = next((e for e in catalog.entries if e.id == sequence.remote), None)
        form = None if entry is None else entry.set
        if form is None or form.args or form.effect is not Effect.CONFIGURE:
            raise TypeError(
                f"{cls.__qualname__} sends {sequence.remote} before it knows who's there, so"
                " that has to be a CONFIGURE set without arguments in its catalog"
            )


def _check_framing(cls: type[Driver], catalog: Catalog) -> None:
    """A catalog's replies must fit how its driver's transport frames them. On a
    serial line whose every line gets a prompt (``line_framing.prompts``), each
    query is read through its prompt (reply ``prompt``), and a set reads its
    prompt whatever it declares, so it declares none or ``prompt``. Anywhere else
    no form is read through a prompt: a USBTMC reply, or a serial line without
    prompts, has none to end it."""
    framing = cls.line_framing
    prompted = (
        kinds_of(cls) == ("serial",) and framing is not None and bool(framing.prompts)
    )
    misfits = []
    for entry in catalog.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is None:
                continue
            if prompted:
                allowed = (
                    {ReplyKind.PROMPT}
                    if kind == "query"
                    else {ReplyKind.NONE, ReplyKind.PROMPT}
                )
            else:
                allowed = set(ReplyKind) - {ReplyKind.PROMPT}
                if kinds_of(cls) == ("serial",):  # it can't tell where one ends
                    allowed -= {ReplyKind.BLOCK, ReplyKind.BINARY}
                else:
                    allowed -= {ReplyKind.COUNT, ReplyKind.QUIET}
            if form.reply not in allowed:
                misfits.append(f"{entry.id}'s {kind} form {form.wire} ({form.reply})")
    if misfits:
        how = (
            "a serial line whose lines each get a prompt: a query is read through its"
            " prompt (reply prompt), and a set declares none or prompt"
            if prompted
            else "a link with no prompts to read, so no form's reply is prompt, nor block"
            " or binary on a serial line, nor count or quiet on any other"
        )
        raise ConfigError(
            f"{cls.catalog_path()}: the {cls.model} driver reaches its instrument over"
            f" {how}; these don't fit: {'; '.join(misfits)}"
        )


def _check_manual(cls: type[Driver], catalog: Catalog) -> None:
    """The catalog of a model from its manual (``ModelRow.from_manual``) checks what
    backs its queries. Once a firmware is confirmed, a page counts no more, so each query
    cited needs its bench record, or a stop there would go out and read nothing after
    it."""
    rows = [row for row in cls.models if row.from_manual]
    if not rows:
        return
    problems = []
    if not catalog.queries_require_verification:
        problems.append("set queries_require_verification")
    forms = [
        (kind, form)
        for entry in catalog.entries
        for kind in ("query", "set")
        if (form := getattr(entry, kind)) is not None
    ]
    for row in rows:
        profile = getattr(row, "profile", None)
        missing = [
            text
            for kind, form in forms
            if kind == "query" or is_request(kind, form)
            for text in form.manual_by_profile.get(profile, {})
            # A form that answers is cited without its argument, and recorded with it.
            if text
            not in {
                form.cited_as(sent) if kind == "set" else sent
                for sent in form.verified_by_profile.get(profile, {})
            }
        ]
        if row.bench_checked and missing:
            problems.append(
                f"give {row.idn_model}, which is confirmed on"
                f" {', '.join(sorted(row.bench_checked))}, a bench record for"
                f" {', '.join(missing)}"
            )
    if problems:
        raise ConfigError(
            f"{cls.catalog_path()}: the {cls.model} driver has a model from its manual,"
            f" so {'; '.join(problems)}"
        )


def _sim_opener(
    sim: SimDevice | SimLineDevice | SimGateway | SimAr488,
    cls: type[Driver],
    unit: UnitConfig,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    *,
    usb_path: str | None = None,
) -> Callable[[], Transport]:
    """Build a fresh transport and port around the same simulator on every open.

    The transport is the one that the family's link makes (``transports.open``). The
    simulated USB link supplies ``usb_path`` if present. One on a network has a pretend
    adapter, or a pretend port of its own, in memory and never a socket.
    """
    how: dict[str, Any] = {"clock": clock}
    link = link_of(cls, unit)
    if isinstance(link, Vxi11):
        if not isinstance(sim, SimGateway):
            port = SimOnLink(sim, clock=clock, sleep=sleep)
            says = f"ACME,GPIB adapter,{unit.gateway_serial},1.0\n".encode()
            adapter = SimAnswerer({b"*IDN?\n": says})
            at = {OWN_PORT: adapter, unit.link or OWN_PORT: port}
            sim = SimGateway(at, clock=clock, sleep=sleep)
        return partial(link.to_unit, cls, unit, connect=sim.connect, sleep=sleep, **how)
    how |= {"sleep": sleep, "usb_path": usb_path}
    if isinstance(link, UsbGpib):
        if not isinstance(sim, SimUsbGpib):
            port = SimOnLink(sim, clock=clock, sleep=sleep)
            sim = SimUsbGpib({gpib_address(unit.link): port}, clock=clock)

        def open_port() -> Any:
            return SimUsbGpibPort(sim, clock=clock, sleep=sleep)
    elif isinstance(link, Ar488):
        if not isinstance(sim, SimAr488):
            port = SimOnLink(sim, clock=clock, sleep=sleep)
            sim = SimAr488({gpib_address(unit.link): port}, unit.gateway_serial)

        def open_port() -> Any:
            return SimSerialPort(sim, ar488.LINE, clock=clock, sleep=sleep)
    elif isinstance(link, Serial):
        settings = cls.line_settings_for(unit)

        def open_port() -> Any:
            return SimSerialPort(sim, settings, clock=clock, sleep=sleep)
    else:

        def open_port() -> Any:
            return SimKernelPort(sim, clock=clock, sleep=sleep)

    return partial(link.over, cls, unit, open_port, **how)


def _sim_usb(
    cls: type[Driver], unit: UnitConfig, sim: SimDevice, clock: Callable[[], float]
) -> SimUsb | None:
    """The simulated USB link of a simulated unit that leaves a quarantine by
    re-enumeration: its driver's vendor ID, the product ID of the row for the
    simulated device's model (any row's, for a model the table lacks, which its
    identity check refuses) and the bench file's USB serial. None for any other
    unit, or a driver that lists no USB IDs: its quarantine then stands, as the
    worker says."""
    pids = cls.usb_ids()
    if unit.address is not None:
        return None
    if cls.quarantine_exit != "reenumeration" or cls.vid is None or not pids:
        return None
    model = getattr(sim, "model", None)
    own = [
        f"{cls.vid}:{row.pid}"
        for row in cls.models
        if row.pid is not None and row.idn_model == model
    ]
    vid, _, pid = (own or pids)[0].partition(":")
    return SimUsb(
        sim,
        vid=vid,
        pid=pid,
        usb_serial=unit.usb_serial,
        clock=clock,
    )


def _device_opener(driver: Driver) -> Callable[[], Transport]:
    """Find the instrument now, on every open (a replugged device has a new node)."""

    def open_transport() -> Transport:
        return driver.open_transport(driver.unit)

    return open_transport
