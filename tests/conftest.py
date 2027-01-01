"""Shared fixtures and test doubles.

Test modules import the helpers by name: ``from conftest import FakeClock``.
"""

import os
import re
import shutil
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import pytest
import xdist
from xdist.scheduler import LoadGroupScheduling

from beamfind.config import BenchConfig, UnitConfig, load_bench
from beamfind.instruments.base import (
    Driver,
    Identity,
    ModelRow,
    ToolError,
    untested_notice,
)
from beamfind.instruments.keithley2230 import timer_notes
from beamfind.transports.base import (
    AmbiguousIO,
    DeadlineExceeded,
    ReplyContract,
    Transport,
    TransportError,
)
from beamfind.transports.discovery import DeviceNode, find_usbtmc
from beamfind.transports.open import Serial, Usbtmc
from beamfind.transports.usbtmc import MAV
from beamfind.workers import IDN_ENTRY, Health

# How deep the property machines go, from BEAMFIND_PROPERTY: full (the default) for
# merges and releases, light (a fifth of each machine's examples, the same steps)
# while working. SETTINGS in test_safety_property.py never changes: the mutation
# check builds its machine runs from it.
PROPERTY_SETTINGS = ("full", "light")
LIGHT_DIVISOR = 5


def every_family(state_dir: Path) -> BenchConfig:
    """The example bench and a Rigol DP832 named psu: an instrument of each family."""
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    psu = load_bench(deploy / "examples" / "supply-rigol.toml").units["supply"]
    units = load_bench(deploy / "bench.example.toml").units
    units = {**units, "psu": psu.model_copy(update={"name": "psu"})}
    return BenchConfig(units=units, state_dir=state_dir)


def property_setting() -> str:
    """The run's property setting: "light" only when BEAMFIND_PROPERTY says so, and
    "full" otherwise. pytest_configure has refused any other value by then. It reads
    the environment, not a stored value, so that every copy of this module agrees
    (some tests import it as ``tests.conftest`` too)."""
    return "light" if os.environ.get("BEAMFIND_PROPERTY") == "light" else "full"


def property_line(setting: str | None = None) -> str:
    """The line pytest prints at the start and end of a run, naming the setting."""
    setting = setting or property_setting()
    examples = 300 if setting == "full" else 300 // LIGHT_DIVISOR
    return f"property machines: {setting} ({examples} examples, 40 steps)"


def pytest_configure(config: pytest.Config) -> None:
    value = os.environ.get("BEAMFIND_PROPERTY", "full")
    if value not in PROPERTY_SETTINGS:
        raise pytest.UsageError(
            f"BEAMFIND_PROPERTY must be full or light (or unset, for full), not {value!r}"
        )


def pytest_report_header(config: pytest.Config) -> str:
    return property_line()


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    # Again at the end, since -q hides the header.
    terminalreporter.write_line(property_line())


@pytest.fixture
def output_audit():
    from tests.output_audit import OutputAudit

    with pytest.MonkeyPatch.context() as patch:
        audit = OutputAudit(patch)
        yield audit
        audit.check()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """Report sequence violations as test failures, then audit teardown too."""
    audit = item.funcargs.get("output_audit")
    if audit is None:
        return (yield)
    try:
        result = yield
    except BaseException as original:
        # Preserve the sequence's own assertion, including the specific
        # assertion required by the mutation check.
        try:
            audit.check()
        except AssertionError as violation:
            raise BaseExceptionGroup(
                "Sequence and output audit both failed", [original, violation]
            ) from None
        raise
    try:
        audit.check()
    except AssertionError as violation:
        # A strict xfail for a disk stall must not absorb an energizing fault.
        if item.get_closest_marker("xfail"):
            pytest.fail(str(violation))
        raise
    return result


@pytest.hookimpl(optionalhook=True, tryfirst=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    # Plugins passed to pytest.main stay in the calling process. The mutation
    # check needs its plugin to see the actual exceptions in that process.
    if config.invocation_params.plugins:
        return 0
    # The xdist controller caches no test count, so stepwise can skip new
    # failures before the old stopping point when the selection grows.
    if config.getoption("stepwise", False) or config.getoption("stepwise_skip", False):
        return 0
    if "PYTEST_XDIST_AUTO_NUM_WORKERS" in os.environ:
        return None  # Let xdist handle an explicit override.
    # Four full-length safety machines, with room for other suites in Docker.
    return min(4, os.process_cpu_count() or 1)


class _RepeatedItemsScheduling(LoadGroupScheduling):
    def add_node_collection(self, node, collection, group_names=None):
        # loadgroup keys its queue by node ID. Distinguish repeated entries
        # inside the scheduler only. Workers run by index and report the
        # original IDs, including every occurrence of --keep-duplicates.
        if len(set(collection)) != len(collection):
            collection = [f"{i}:{nodeid}" for i, nodeid in enumerate(collection)]
        super().add_node_collection(node, collection, group_names)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    if config.getoption("dist") == "loadgroup":
        return _RepeatedItemsScheduling(config, log)
    return None


def pytest_collection_modifyitems(
    session: pytest.Session, items: list[pytest.Item]
) -> None:
    def machine_examples(item: pytest.Item) -> int:
        if item.name == "runTest" and item.path.name in (
            "test_safety_property.py",
            "test_scope_property.py",
        ):
            return item.cls.settings.max_examples
        return 0

    def scope_machine(item: pytest.Item) -> bool:
        return item.path.name == "test_scope_property.py"

    # With loadgroup each worker gets one test before any gets a second. Start
    # the machines first, the most examples first and, among equals, the
    # scope's two (the longest), so that a long one isn't left running alone at
    # the end of the run.
    if xdist.is_xdist_worker(session):
        items.sort(
            key=lambda item: (machine_examples(item), scope_machine(item)), reverse=True
        )
        counts = Counter(item.nodeid for item in items)
        for item in items:
            if counts[item.nodeid] > 1 and machine_examples(item):
                # Copies of the same machine read and rewrite the same saved
                # Hypothesis examples. Keep its repetitions on one worker.
                item.add_marker(pytest.mark.xdist_group(item.nodeid))


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture
def short_socket_path() -> Iterator[Path]:
    """A path for a Unix socket, in a fresh directory under /tmp that is removed
    afterwards with whatever is in it. macOS limits a socket's path to 104 bytes,
    which a path under ``tmp_path`` can exceed (Global Constraints: the one use of
    /tmp)."""
    directory = Path(tempfile.mkdtemp(prefix="tg-", dir="/tmp"))
    try:
        # The CLI's XDG_RUNTIME_DIR case binds the longest derived path.
        assert len(os.fsencode(directory / "beamfind" / "mcp.sock")) < 104
        yield directory / "mcp.sock"
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def make_unit_config(**overrides) -> UnitConfig:
    """A valid unit: the tests' bench file's supply (``tests/fixtures/bench.toml``),
    with ``overrides`` replacing fields.

    Tests build every UnitConfig through this (the ``unit_config`` fixture), never
    directly, so a new required field is added here and nowhere else.
    """
    fields = {
        "name": "supply",
        "driver": "keithley2230",
        "usb_serial": "1234567",
        "instrument_serial": "1234567",
        # tests/fixtures/bench.toml's limits and wiring: the shipped example's,
        # with a voltage cap asked for on every channel
        "limits": {
            "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
            "CH2": {"volts": 6.0, "amps": 0.1, "supply_volts_cap": True},
            "CH3": {"volts": 0.0, "amps": 0.1, "supply_volts_cap": True},
            "V1+V2": {"volts": 0, "amps": 0},
            "I1+I2": {"volts": 0, "amps": 0},
        },
        "wiring": {
            "CH1": "10 Ω load through the DMM's A input; DMM V across the load",
            "CH2": "scope CH2, AC coupled, no load",
            "CH3": "nothing",
        },
        "wiring_date": date(2026, 12, 9),
    } | overrides
    return UnitConfig.model_validate(fields)


@pytest.fixture
def unit_config() -> Callable[..., UnitConfig]:
    """A factory ``(**overrides) -> UnitConfig`` for a valid unit (``make_unit_config``)."""
    return make_unit_config


# A two-channel Keithley 2220's limits and wiring: the tests' bench file's CH1 and
# CH2, without CH3. ``unit_config(limits=LIMITS_2220, wiring=WIRING_2220)`` is a
# valid 2220 unit.
LIMITS_2220 = {
    "V1+V2": {"volts": 0, "amps": 0},
    "I1+I2": {"volts": 0, "amps": 0},
    "CH1": {"volts": 12.0, "amps": 1.0, "supply_volts_cap": True},
    "CH2": {"volts": 6.0, "amps": 0.1, "supply_volts_cap": True},
}
WIRING_2220 = {
    "CH1": "10 Ω load through the DMM's A input; DMM V across the load",
    "CH2": "scope CH2, AC coupled, no load",
}


# A notice that speaks of power-on output. Ruling R45: no standing notice ever does.
# The supply powers up with its outputs off only while its Output Recall setting is
# off, which Beamfind can't read (bench, 2026-12-13), so the Output Recall note goes
# in each connection's first result instead, never among the standing notices. The
# one filter every test uses (the final review's F26: it was written three ways).
POWER_ON_NOTICE = re.compile(r"power[- ]on|output recall|OUTPUT:PON", re.IGNORECASE)


def set_up(sim, *channels: str):
    """``sim`` with ``channels`` (by default CH1) enabled at its panel, as a person
    leaves them: a turn-on lights the enabled channels, and enables none itself."""
    for channel in channels or ("CH1",):
        sim.panel_enable(channel, True)
    return sim


def timed(arguments: dict, **own: tuple[bool, float]) -> dict:
    """A Keithley turn-on's arguments with the notes that its preview gives, for timers that
    are off, or as given: ``CH1=(True, 600)``."""
    names, carriers = arguments["channels"], {"V1+V2": "CH1", "I1+I2": "CH1"}
    before = {name: (False, 60) for name in (carriers.get(n, n) for n in names)}
    notes = timer_notes(names, arguments["timer_s"], before | own)
    return arguments | {"notes": notes}


def power_on_notices(notices: Iterable[str]) -> list[str]:
    """The notices that speak of power-on output (``POWER_ON_NOTICE``)."""
    return [n for n in notices if POWER_ON_NOTICE.search(n)]


ASSUMPTIONS = Path(__file__).parent / "sim/assumptions"


def sim_assumptions(simulator: str) -> list[str]:
    """The entries of ``ASSUMPTIONS/<simulator>.txt``: its paragraphs after the first,
    each on one line. What the simulator of that name assumes, for its tests to
    check. Each must say once whether the bench settled it, so a stray blank line or
    a missing one is noticed."""
    text = (ASSUMPTIONS / f"{simulator}.txt").read_text(encoding="utf-8")
    entries = [" ".join(part.split()) for part in re.split(r"\n\s*\n", text)[1:]]
    for entry in entries:
        said = re.findall("Not yet settled|Settled on the bench", entry)
        assert len(said) == 1, f"{simulator}.txt, {entry[:60]!r}: {said}"
    return entries


# What a public text, such as a simulator's SIM_ASSUMPTIONS entry, can't name: a plan,
# task, ruling, design section, review finding or backlog item, the brief, or the
# owner. Each simulator's assumptions test checks its entries against it.
INTERNAL = re.compile(
    r"\bTask \d|[Rr]uling|\bR\d{2,3}\b|[Pp]lan \d|the brief|Design \d|[Bb]acklog"
    r"|\bF\d{1,2}\b|\bL\d{3}\b|fix round|[Tt]he owner"
)


@pytest.fixture
def set_live_enabled(monkeypatch) -> None:
    """supply_set_live enabled (``SET_LIVE_ENABLED``, ruling R76's switch). The
    bench follow-up (2026-12-12) enabled it; the tests that use it say they need it,
    so turning the switch off again fails only the tests of the switch itself."""
    from beamfind.instruments import keithley2230

    monkeypatch.setattr(keithley2230, "SET_LIVE_ENABLED", True)


@pytest.fixture
def set_live_disabled(monkeypatch) -> None:
    """supply_set_live turned off with ruling R76's switch (``SET_LIVE_ENABLED``):
    every call refused before any I/O, giving the route around it."""
    from beamfind.instruments import keithley2230

    monkeypatch.setattr(keithley2230, "SET_LIVE_ENABLED", False)


# How long a FakeTransport hold waits for its release before it fails the call, so a
# test that forgets to release one fails instead of hanging.
HOLD_SAFETY_S = 10.0


@dataclass
class Hold:
    """A command held in FakeTransport.send: ``reached`` is set once the command has
    been recorded as sent; the call returns when ``release`` is set."""

    command: str
    reached: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)


class FakeTransport(Transport):
    """A Transport double for the worker's tests.

    - ``sent`` lists every command that reached the "device", in order; ``calls``
      lists every call as (method, command, deadline).
    - ``replies`` maps a query's text to its reply. A query with no reply poisons the
      transport and raises AmbiguousIO, as an unanswered read does.
    - ``hold(command)`` makes the next send of ``command`` block, after it is recorded
      as sent, until the hold is released.
    - ``fail_next(command, error)`` makes the next send of ``command`` raise ``error``
      after it is recorded; an AmbiguousIO poisons the transport.
    - Given ``clock``, a send after its deadline raises DeadlineExceeded, unsent, as
      UsbtmcTransport does.
    - Opening it clears ``poisoned``, as reopening a UsbtmcTransport does.
    - ``poison(reason)`` poisons it, keeping the reason in ``why``.
    """

    def __init__(
        self,
        replies: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.replies = dict(replies or {})
        self.clock = clock
        self.usb_path = "1-8.4"
        self.node = "/dev/usbtmc1"
        self.poisoned = False
        self.why = ""
        self.is_open = False
        self.opened = 0
        self.closed = 0
        self.sent: list[str] = []
        self.calls: list[tuple[str, str | None, float | None]] = []
        self._holds: dict[str, Hold] = {}
        self._failures: dict[str, BaseException] = {}
        self._last: str | None = None
        self._lock = threading.Lock()

    def hold(self, command: str) -> Hold:
        hold = Hold(command)
        with self._lock:
            self._holds[command] = hold
        return hold

    def release_all(self) -> None:
        with self._lock:
            holds = list(self._holds.values())
        for hold in holds:
            hold.release.set()

    def fail_next(self, command: str, error: BaseException) -> None:
        with self._lock:
            self._failures[command] = error

    def open(self) -> None:
        if self.is_open:
            raise TransportError("already open")
        self.is_open = True
        self.poisoned = False
        self.opened += 1

    def close(self) -> None:
        self.is_open = False
        self.closed += 1

    def send(self, command: str, deadline: float) -> None:
        self.calls.append(("send", command, deadline))
        self._usable()
        if self.clock is not None and self.clock() >= deadline:
            raise DeadlineExceeded("deadline passed; nothing was sent")
        self.sent.append(command)
        self._last = command
        with self._lock:
            failure = self._failures.pop(command, None)
            hold = self._holds.get(command)
        if failure is not None:
            if isinstance(failure, AmbiguousIO):
                self.poisoned = True
            raise failure
        if hold is not None:
            hold.reached.set()
            if not hold.release.wait(HOLD_SAFETY_S):
                raise TransportError(f"the hold on {command!r} was never released")
            with self._lock:
                if self._holds.get(command) is hold:
                    del self._holds[command]

    def receive(self, contract: ReplyContract, deadline: float) -> bytes:
        self.calls.append(("receive", self._last, deadline))
        self._usable()
        reply = self.replies.get(self._last or "")
        if reply is None:
            self.poisoned = True
            raise AmbiguousIO("read", self._last or "", "no reply")
        return reply.encode()

    def read_stb(self, deadline: float) -> int:
        self.calls.append(("read_stb", None, deadline))
        self._usable()
        return 0

    def clear(self, deadline: float) -> None:
        self.calls.append(("clear", None, deadline))
        self.poisoned = False

    def poison(self, reason: str) -> None:
        self.poisoned = True
        self.why = reason

    def _usable(self) -> None:
        if not self.is_open:
            raise TransportError("not open")
        if self.poisoned:
            raise TransportError("needs recovery")


def opened_by(make: Callable[[], Transport]) -> tuple[Usbtmc]:
    """A driver's ``reached_by``, whose link finds what ``make`` returns."""

    class Found(Usbtmc):
        def to_unit(self, cls, unit):
            return make()

    return (Found(),)


class NeverOpened(Serial):
    """The serial link of a driver that tests only simulate, if at all: a route that
    reaches the real cable is a wrong turn, so it fails at once rather than searching
    sysfs."""

    def to_unit(self, cls, unit):
        raise AssertionError(f"{unit.name} is only ever simulated: nothing opens it")


class FakeDriver:
    """A driver double for the worker: it records each hook the worker calls, by name
    and in order, in ``calls``.

    - ``collect_errors`` returns ``errors``; with ``error_query`` (a catalog entry ID)
      it first reads that query through the context, so its command is audited, and
      adds a reply that doesn't start with ``0``.
    - ``models`` is its one row, the model the scripted 2230 of the worker's tests
      answers as. ``check_identity`` accepts a reply naming that row's maker
      (case-insensitively) and model and the serial ``serial``, on any firmware, and
      raises ToolError otherwise.
    - ``identify`` reads ``idn_query`` through the context, if given, and returns
      ``check_identity``'s answer to it, as ``Driver.identify`` does. With no
      ``idn_query`` it reads nothing: after any hook, it hands the worker its row's
      reply (``idn_reply``) through the context's reply path, as if read, so tests
      of other things needn't script an ``*IDN?``. With a hook, or with no
      ``idn_query``, it returns the worker's identity record, so it never hands
      back an identity the worker refused, whatever the hook does.
    - ``snapshot`` returns ``{"source": "fake"}``.
    - ``recover`` records the error in ``recovered``; by default it clears the
      transport and returns ``Health.OK``.
    - ``emergency_off`` (which the worker never calls: a test's bench_safe sequence
      does) by default clears the transport, marks every output verified off and
      returns ``"off"``.
    - ``put_changes_back`` runs its hook ``put_back``, and is due while there is one.
    - ``hand_back`` (remote while held, Task 31; its ``local_key`` is ``"Local"``) by
      default sends ``system.local`` and records the unit's remote mode as local. The
      worker hands back only a unit whose driver has recorded a remote mode, so a
      test whose sequences record none sees no hand-back.
    - ``check_wire`` (the worker calls it before rendering each command) and
      ``before_write`` (just before each of the caller's writes goes) refuse
      nothing; ``check_parsed`` and ``before_query``, which the worker never calls,
      do nothing either. None is recorded in ``calls``.
    - ``untested`` gives the base driver's notice (``untested_notice``, from its
      ``family_label``, ``checked_text`` and ``untested_sentence``) for an identity
      on firmware its row doesn't list, such as a scripted ``*IDN?`` naming another,
      and None for one it does; ``connection_notes`` gives none. Neither is recorded
      in ``calls``.
    - A test changes a hook by setting ``hooks[name]``: it gets the hook's arguments,
      replaces the default behaviour above (after the recorded call and any
      ``idn_query`` read), and its return value is the hook's.
    """

    local_key = "Local"
    # A unit with outputs, whose quarantine ends with bench_safe (the Driver base's
    # exit).
    output_bearing = True
    turn_off_suffix = "output_off"
    quarantine_exit = "safe"
    reauthorize_on_quarantine = False
    quarantine_next_step: str | None = None
    absent_next_step: str | None = None
    models = (
        ModelRow(
            "Keithley instruments", "2230-30-1", "2230", True, frozenset({"1.15-1.03"})
        ),
    )
    serial = "1234567"  # make_unit_config's instrument_serial
    family_label = "fake"
    checked_text = "a 2230-30-1 on firmware 1.15-1.03"
    untested_sentence = "Watch it."

    def __init__(
        self,
        *,
        errors: Sequence[str] = (),
        error_query: str | None = None,
        idn_query: str | None = None,
    ) -> None:
        self.errors = list(errors)
        self.error_query = error_query
        self.idn_query = idn_query
        self.calls: list[str] = []
        self.recovered: list[BaseException] = []
        self.hooks: dict[str, Callable] = {}

    driven_with = Driver.driven_with

    def collect_errors(self, ctx) -> list[str]:
        self.calls.append("collect_errors")
        if "collect_errors" in self.hooks:
            return self.hooks["collect_errors"](ctx)
        found = list(self.errors)
        if self.error_query is not None:
            reply = ctx.query(self.error_query)
            if not reply.startswith("0"):
                found.append(reply)
        return found

    def identify(self, ctx) -> Identity | None:
        self.calls.append("identify")
        reply = None if self.idn_query is None else ctx.query(self.idn_query)
        if "identify" in self.hooks:
            self.hooks["identify"](ctx)
        if reply is None:
            ctx._query_reply(IDN_ENTRY, self.idn_reply().encode())
        elif "identify" not in self.hooks:
            return self.check_identity(reply)
        return ctx.unit.identity

    def idn_reply(self) -> str:
        """The ``*IDN?`` reply its row's unit gives, on its bench-checked firmware."""
        [row] = self.models
        return (
            f"{row.idn_maker}, {row.idn_model}, {self.serial}, {min(row.bench_checked)}"
        )

    def check_identity(self, reply: str) -> Identity:
        [row] = self.models
        fields = [field.strip() for field in reply.split(",")]
        if len(fields) != 4 or (fields[0].casefold(), fields[1], fields[2]) != (
            row.idn_maker.casefold(),
            row.idn_model,
            self.serial,
        ):
            raise ToolError(
                f"the fake driver refuses the identity {reply!r}", command="*IDN?"
            )
        return Identity(row, fields[2], fields[3])

    def untested(self, identity: Identity) -> str | None:
        if "untested" in self.hooks:
            return self.hooks["untested"](identity)
        if identity.bench_checked:
            return None
        return untested_notice(
            family=self.family_label,
            checked=self.checked_text,
            identity=identity,
            sentence=self.untested_sentence,
        )

    def connection_notes(self, identity: Identity) -> list[str]:
        if "connection_notes" in self.hooks:
            return self.hooks["connection_notes"](identity)
        return []

    def on_connect(self, ctx) -> None:
        self.calls.append("on_connect")
        if "on_connect" in self.hooks:
            self.hooks["on_connect"](ctx)

    def hand_back(self, ctx) -> None:
        self.calls.append("hand_back")
        if "hand_back" in self.hooks:
            self.hooks["hand_back"](ctx)
            return
        ctx.send("system.local")
        ctx.record_remote("local")

    def changes_due(self, state) -> bool:
        return "put_back" in self.hooks

    def put_changes_back(self, ctx) -> None:
        self.calls.append("put_back")
        self.hooks["put_back"](ctx)

    def observe_reply(self, ctx, entry_id: str, reply: str) -> None:
        pass

    def check_parsed(self, parsed) -> None:
        pass

    def check_wire(self, form, args) -> None:
        if "check_wire" in self.hooks:
            self.hooks["check_wire"](form, args)

    def before_query(self, ctx, parsed) -> None:
        pass

    def before_write(self, ctx, form) -> None:
        if "before_write" in self.hooks:
            self.hooks["before_write"](ctx, form)

    def snapshot(self, ctx) -> dict:
        self.calls.append("snapshot")
        if "snapshot" in self.hooks:
            return self.hooks["snapshot"](ctx)
        return {"source": "fake"}

    def recover(self, ctx, error) -> Health:
        self.calls.append("recover")
        self.recovered.append(error)
        if "recover" in self.hooks:
            return self.hooks["recover"](ctx, error)
        ctx.transport.clear(ctx.deadline)
        return Health.OK

    def emergency_off(self, ctx):
        self.calls.append("emergency_off")
        if "emergency_off" in self.hooks:
            return self.hooks["emergency_off"](ctx)
        ctx.transport.clear(ctx.deadline)
        ctx.unit.off_verified = True
        return "off"


# FakeClock.wall's time at its start: a wall clock for leases, which persist.
WALL_START = 1_800_000_000.0


class FakeClock:
    """Simulated time: one fake monotonic clock and a sleep that advances it.

    Pass ``clock.monotonic`` as every ``clock=`` (or ``monotonic=``) and
    ``clock.sleep`` as every ``sleep=``, so waiting costs no real time and every part
    agrees on the time (Global Constraints, simulated time).
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> float:
        """The wall time on this clock, for leases (``App(wall=...)``)."""
        return WALL_START + self.now

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        self.now += seconds


# A scripted transfer: (data, eom), or (data, eom, delay_s) for one that becomes
# ready delay_s after its message was handled.
Transfer = tuple[bytes, bool] | tuple[bytes, bool, float]


class ScriptedDevice:
    """A SimDevice (``beamfind.sim.kernel``) that answers fixed messages.

    ``script`` maps each whole message, as written (``b"*IDN?\\n"``), to its reply's
    device transfers. A transfer with a delay becomes ready that long after its message
    was handled, measured on ``clock``: pass the clock the port uses. A message that
    isn't in the script, or maps to ``[]``, gets no reply.

    It behaves as the 2230 did on the bench:
    - MAV (bit 4 of ``stb()``) is set while a reply's next transfer is ready;
    - a read with no reply ready or coming stalls it (``stalled``), so the simulated
      port's writes fail with EPIPE, until ``clear()``;
    - a new message's reply queues behind any reply not yet read: once queued, only
      ``clear()`` takes one back.

    ``next_transfer`` honours the size the host asks for, as USBTMC devices must: a
    longer transfer is split, and its first part goes without EOM.

    ``received`` lists every message handled. Set ``gone`` to unplug it, and clear it
    to plug it back in. Unplugging ends the USB connection (``connection`` counts
    them): the bus reset loses any reply queued for the host, and ports opened before
    stay dead. ``stalled`` and the script are kept.
    """

    def __init__(
        self,
        script: Mapping[bytes, Sequence[Transfer]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.script = dict(script)
        self.clock = clock
        self.received: list[bytes] = []
        self.stalled = False
        self.connection = 0
        self._gone = False
        self._queue: list[tuple[bytes, bool, float]] = []  # (data, eom, ready_at)

    @property
    def gone(self) -> bool:
        return self._gone

    @gone.setter
    def gone(self, value: bool) -> None:
        if value and not self._gone:
            self.connection += 1
            self._queue = []
        self._gone = value

    def handle(self, message: bytes) -> None:
        self.received.append(message)
        now = self.clock()
        self._queue += [
            (data, eom, now + (rest[0] if rest else 0.0))
            for data, eom, *rest in self.script.get(message, [])
        ]

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        if not self._ready():
            return None
        data, eom, ready_at = self._queue[0]
        if len(data) > max_len:
            self._queue[0] = (data[max_len:], eom, ready_at)
            return data[:max_len], False
        del self._queue[0]
        return data, eom

    def reply_pending(self) -> bool:
        return bool(self._queue) and not self._ready()

    def on_unanswered_read(self) -> None:
        self.stalled = True

    def clear(self) -> None:
        self.stalled = False
        self._queue = []

    def stb(self) -> int:
        return MAV if self._ready() else 0

    def _ready(self) -> bool:
        return bool(self._queue) and self._queue[0][2] <= self.clock()


# A USB device's bulk endpoints, as FakeSysfs lays them out by default.
BULK = (("81", "in", "Bulk"), ("02", "out", "Bulk"))


class FakeSysfs:
    """A sysfs tree under ``tmp_path``, laid out as the kernel lays it out.

    Each USB device sits below its hub (``usb3/3-2/3-2.2``), its interface below it
    (``3-2.2:1.0``), and the usbtmc class device below that. ``class/usbmisc/usbtmcN``
    and its ``device`` are relative links, as the kernel makes them, and so are the
    device's and its interface's links in ``bus/usb/devices``. A device has a
    ``devnum`` (by default 10 more than its node's minor) and an ``authorized`` file
    reading 1. Writing ``authorized`` here changes only the file: a test plays the
    kernel's part (``remove_node``, ``add_node``).
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dev = root.parent / "dev"
        (root / "class" / "usbmisc").mkdir(parents=True)
        self.bus_devices = root / "bus" / "usb" / "devices"
        self.bus_devices.mkdir(parents=True)

    def add(
        self,
        minor: int,
        usb_path: str,
        vid: str = "05e6",
        pid: str = "2230",
        serial: str | None = "1234567",
        product: str | None = "2230-30-1",
        caps: tuple[str, str] = ("4", "0"),
        endpoints=BULK,
        devnum: int | None = None,
    ) -> None:
        usb_dev = self._usb_dir(usb_path)
        usb_dev.mkdir(parents=True)
        attrs = {
            "idVendor": vid,
            "idProduct": pid,
            "serial": serial,
            "product": product,
            "devnum": str(10 + minor if devnum is None else devnum),
            "authorized": "1",
        }
        for name, value in attrs.items():
            if value is not None:
                (usb_dev / name).write_text(value + "\n")
        interface = usb_dev / f"{usb_path}:1.0"
        interface.mkdir()
        (interface / "usb488_interface_capabilities").write_text(caps[0] + "\n")
        (interface / "usb488_device_capabilities").write_text(caps[1] + "\n")
        for address, direction, kind in endpoints:
            endpoint = interface / f"ep_{address}"
            endpoint.mkdir()
            (endpoint / "direction").write_text(direction + "\n")
            (endpoint / "type").write_text(kind + "\n")
        for target in (usb_dev, interface):
            link = self.bus_devices / target.name
            link.symlink_to(os.path.relpath(target, self.bus_devices))
        self.add_node(minor, usb_path)

    def remove(self, minor: int, usb_path: str) -> None:
        """Unplug: the class link, the bus's links and the device's directory go."""
        self.remove_node(minor, usb_path)
        for name in (usb_path, f"{usb_path}:1.0"):
            (self.bus_devices / name).unlink()
        shutil.rmtree(self._usb_dir(usb_path))

    def remove_node(self, minor: int, usb_path: str) -> None:
        """The usbtmc node goes and the USB device stays, as when the device is
        deauthorized."""
        (self.root / "class" / "usbmisc" / f"usbtmc{minor}").unlink(missing_ok=True)
        interface = self._usb_dir(usb_path) / f"{usb_path}:1.0"
        shutil.rmtree(interface / "usbmisc", ignore_errors=True)

    def add_node(self, minor: int, usb_path: str) -> None:
        """The device's interface gets a usbtmc node, as when the device is first
        configured, or authorized again."""
        name = f"usbtmc{minor}"
        interface = self._usb_dir(usb_path) / f"{usb_path}:1.0"
        class_device = interface / "usbmisc" / name
        class_device.mkdir(parents=True)
        (class_device / "device").symlink_to(f"../../../{usb_path}:1.0")
        entry = self.root / "class" / "usbmisc" / name
        entry.symlink_to(os.path.relpath(class_device, entry.parent))

    def attribute(self, usb_path: str, name: str) -> str:
        """A USB device's attribute, as written (``authorized``: what was last
        written to it)."""
        return (self._usb_dir(usb_path) / name).read_text().strip()

    def set_attribute(self, usb_path: str, name: str, value: str) -> None:
        (self._usb_dir(usb_path) / name).write_text(value + "\n")

    def _usb_dir(self, usb_path: str) -> Path:
        bus, ports = usb_path.split("-")
        first, *rest = ports.split(".")
        path = self.root / "devices" / "pci0000:00" / "0000:00:14.0" / f"usb{bus}"
        name = f"{bus}-{first}"
        path /= name
        for port in rest:
            name += f".{port}"
            path /= name
        return path

    def find(
        self, vid: str, pids: tuple[str, ...], usb_serial: str | None
    ) -> DeviceNode | None:
        return find_usbtmc(
            vid, pids, usb_serial, sysfs_root=self.root, dev_root=self.dev
        )
