"""The meter class's conformance suite, written once for every family.

``run_conformance(family, make_sim, tmp_path=..., only=...)`` runs the class's
contract against ``family`` driving its own simulator, as the server runs it: a
real ``InstrumentWorker`` over a ``SerialTransport`` around a ``SimSerialPort`` and
the family's simulated meter, all on one fake clock. A family's test module runs
each check as its own test::

    @pytest.mark.parametrize("check", list(CHECKS))
    async def test_conformance(check, tmp_path):
        await run_conformance(MyFamily, make_sim, tmp_path=tmp_path, only=check)

``make_sim(clock=..., serial=..., line_settings=...)`` builds the family's
simulated meter on that clock, answering ``*IDN?`` with that serial, at those line
settings. It keeps a log of the lines it received (``log``: events whose ``kind``
is ``"line"`` carry the line's ``text``; a Ctrl-C is a ``"clear"``).

What it checks:

- ``identity``: the simulated meter identifies as one of the family's rows, and
  the unit's profile is that row's.
- ``refuses_limits_and_unknown_jacks``: a unit whose bench file entry gives a
  supply's limits, or a ``current_jack`` outside the family's words (or none), is
  refused (a ConfigError saying so) by the family and by an App built with it: a
  meter has no outputs for limits to bound, and which jack the current lead is in
  decides what a current function does. Each of the family's words is taken.
- ``model_outside_table_refused``: with the simulated meter's row taken out of the
  table, its identity is refused, and nothing but the opening clear and ``*IDN?``
  ever reaches it.

The session (``panel``, the family's ``Panel``: its simulated meter's panel and
power, and the texts of an ordinary direct setting and query):

- ``connect_clears_then_identifies_then_frees_the_panel``: on a meter left in
  remote, the connection's first byte is the clear, then ``*IDN?``, then
  ``*ESR?``; it ends with the local command, and the meter is local.
- ``a_takeover_while_held_sends_no_setter``: a session's change holds the meter in
  remote; once the user takes the panel back and changes a setting, the next
  change is a takeover, refused with no setter sent (the hand-back's local command
  aside); readings still work; changes are refused before any I/O until
  bench_reclaim, then work.
- ``a_panel_change_while_not_held_is_reported_not_a_takeover``: with nobody
  holding the meter, a panel change is reported in the next result and
  remembered, no takeover, and changes go on.
- ``a_power_cycle_reidentifies_before_any_write``: after a power cycle the next
  sequence reads ``*ESR?``, then ``*IDN?`` before any setter, then goes on (not
  held), or is a takeover with the meter local and the change refused (held), or,
  for an approved call (route prompt), is refused with nothing it asked for sent.
  A meter that answers as another after a power cycle gets nothing written.
- ``reads_never_lock_the_panel``: direct queries, even while a session holds the
  meter and across a power cycle, never send the remote command, and the panel
  stays usable.
- ``a_lost_prompt_recovers_once_and_names_the_menu``: a dropped line is ambiguous;
  recovery sends the clear, then ``*IDN?``, and never a lost change again. Both
  answered: the meter stays OK, and the error says that the answer was lost and that
  a menu may have been open. While held, recovery then reads every setting, and the
  hold stays only if each is as before; a second dropped line in the same hold is a
  takeover, and so is one that was a change of Beamfind's or that may have reported
  a power cycle. With the menu still open: the meter is absent, the reason names the
  menu, the power switch and the RS-232 settings, and while held it is a takeover.
- ``the_meter_is_never_quarantined_or_wedged``: a meter switched off, a reply with
  no prompt and a bad ``*ESR?`` reply leave it OK or absent, never quarantined or
  wedged; nothing it does keeps a restart waiting, and once back the next call
  opens it again.

The readings checks start on DC volts in autorange. They use the panel to
choose a trigger type or fix the range, and vary the input between samples.
They check the commands on the link as well as the records returned.

A family on USBTMC (``reached_by``) runs over a ``UsbtmcTransport`` around a
``SimKernelPort`` instead, and only the checks that need no serial line:
``USBTMC_CHECKS``. Its ``make_sim`` takes no ``line_settings``, and its simulated meter
keeps each command it got in ``received``. One behind a network adapter runs over a
``Vxi11Transport`` and a pretend adapter in the same way, and only ``NETWORK_CHECKS``,
since no jack of its is in the bench file. So does one on a serial line without a prompt,
over the link's own transport. The meter check (``meter_check``) knows only the Fluke 45
family's commands, so it doesn't judge such a rig.

A family with several links can run once for each. ``make_sim.entry`` has the fields that
the entry gives beside the usual ones, and by those the entry picks its link. Without any
it's the family's first.

What it assumes otherwise, each the family's to meet or the suite's to widen when a family
can't: the family is serial, its framing ends each line with a prompt, and
``*IDN?``'s reply names the maker and model a row lists; its catalog names the
event status query ``common.esr`` and the remote and local commands ``remote`` and
``local``.
"""

import asyncio
import contextlib
import itertools
import threading
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import FakeClock, make_unit_config
from meter_check import MeterLog, assert_meter_safe

from beamfind import app as app_module
from beamfind.app import App
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse
from beamfind.command_tools import _query_sequence, _set_sequence
from beamfind.config import BenchConfig, ConfigError, UnitConfig, entry_kind
from beamfind.instruments.base import DriverServices, ToolError
from beamfind.journal import Journal
from beamfind.meter import mismatch as jack_record
from beamfind.meter.current_path import (
    ConfigureArgs,
    CurrentPathArgs,
    CurrentPathMeter,
    ReadArgs,
    StatusArgs,
)
from beamfind.meter.driver import MeterDriver
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.serial_port import SimSerialPort
from beamfind.sim.vxi11 import SimAnswerer, SimGateway
from beamfind.transports.base import AmbiguousIO, Transport
from beamfind.transports.open import kind_of, kinds_of, link_of
from beamfind.transports.usbtmc import UsbtmcTransport
from beamfind.transports.vxi11 import ADAPTER, Vxi11Transport
from beamfind.workers import (
    TAKEN_BACK,
    Authority,
    Health,
    InstrumentWorker,
    Priority,
)

SERIAL = "1234567"  # a meter's placeholder serial (CLAUDE.md)
READER = Authority("token-a", "session A", "none")
APPROVED = Authority("token-a", "session A", "prompt")
WAIT_S = 5.0  # real seconds to wait for the worker's thread at teardown

type MakeSim = Callable[..., Any]
type SimHook = Callable[[Any], object]


@dataclass(frozen=True)
class Panel:
    """A family's simulated meter, as the session checks drive it: its panel and
    power, and two ordinary direct commands, a setting that changes nothing the
    panel change touches (``setting``, ``other_setting``) and a query."""

    enter_remote: SimHook  # left in remote over the link, as a crashed run leaves it
    in_remote: Callable[[Any], bool]
    take_back: SimHook  # the local key, in remote
    change: SimHook  # a setting changed at the panel, in local
    power_cycle: SimHook
    open_menu: SimHook
    close_menu: SimHook
    drop_line: SimHook  # the next line is dropped, unanswered
    press_modifier: SimHook  # a modifier key, such as REL or HOLD, in local
    switch_off: SimHook
    switch_on: SimHook
    setting: str
    other_setting: str
    query: str
    volts: Callable[[Any, float], None]
    trigger: Callable[[Any, int], None]
    fix_range: Callable[[Any, int], None]
    # The current path: the lead moved to one of the family's current jacks, and
    # each display's function chosen at the panel (None turns the secondary off).
    move_lead: Callable[[Any, str], object]
    select: Callable[[Any, str, str | None], object]


LINE = ("baud", "data_bits", "parity", "stop_bits", "flow_control")


def meter_unit(family: type[MeterDriver], **overrides: Any) -> UnitConfig:
    """A meter unit on ``family``: an FTDI cable, the bench's 9600 8N1 line, the
    lead in the first of the family's current jacks, no limits, and the family's
    wiring keys. On USBTMC there's no cable or line, and a network has an adapter."""
    fields = {
        "name": "meter",
        "driver": family.model,
        "usb_vid": "0403",
        "usb_pid": "6001",
        "usb_serial": "A1B2C3D4",
        "instrument_serial": SERIAL,
        "baud": 9600,
        "data_bits": 8,
        "parity": "none",
        "stop_bits": 1,
        "flow_control": "none",
        "current_jack": min(family.current_jacks or (None,)),
        "limits": {},
        "wiring": dict.fromkeys(sorted(family.wiring_keys or ()), "nothing"),
    } | overrides
    kind = entry_kind(overrides)
    kind = kind if kind in kinds_of(family) else kinds_of(family)[0]
    if kind == "usbtmc":
        cable = ("usb_vid", "usb_pid", *LINE)
        fields = {k: v for k, v in fields.items() if k not in cable}
        fields["unconfirmed"] = any(row.from_manual for row in family.models)
    if kind == "adapter":
        own = ("name", "driver", "limits", "wiring", *overrides)
        fields = {k: v for k, v in fields.items() if k in own}
        place = {"address": "192.0.2.10", "link": "gpib0,22", "gateway_serial": SERIAL}
        # Not from the tests' own bench file, whose supply has a USB serial number.
        fields |= {"wiring_date": "2026-12-26", "unconfirmed": True}
        return UnitConfig(**fields, **place)
    return make_unit_config(**fields)


class MeterRig:
    """A started worker running ``family`` against its simulated meter on a fake
    clock. ``lines`` is every line the meter received, in order."""

    def __init__(
        self,
        family: type[CurrentPathMeter],
        make_sim: MakeSim,
        journal_dir: Path,
        *,
        unit: UnitConfig | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.family = family
        self.unit = unit or meter_unit(family, **getattr(make_sim, "entry", {}))
        kind = kind_of(self.unit, family)
        by_line = kind == "serial"
        self.settings = family.line_settings_for(self.unit) if by_line else None
        # A serial line with a prompt, which is what the meter check knows.
        self.serial = self.settings is not None and bool(self.settings.framing.prompts)
        self.network = kind == "adapter"
        self.sim = make_sim(
            clock=self.clock.monotonic,
            **({} if self.network else {"serial": self.unit.instrument_serial}),
            **({"line_settings": self.settings} if self.settings else {}),
        )
        self.driver = family(self.unit, sleep=self.clock.sleep)
        self.catalog = load_catalog(family.catalog_path())
        # What the leases say about the meter; a takeover the worker records makes
        # it "taken_back", as the App's leases do until bench_reclaim.
        self.hold = "free"
        self.worker = InstrumentWorker(
            self.unit,
            self.driver,
            self.open_transport,
            self.catalog,
            Journal(journal_dir),
            admit=lambda authority, unit, *, label: None,
            authorize=lambda *args, **kwargs: None,
            finished=lambda authority, unit, wrote, *, label, stimulus_wall: None,
            on_generation=lambda unit, generation: None,
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
            kernel_log=lambda usb_path, since: [],  # never the real journalctl
            wall=self.clock.wall,
            hold=lambda unit: self.hold,
            on_taken_back=self._taken_back,
        )
        # The meter check's observation log (``meter_check``), checked when the rig
        # stops after its test's body ran through.
        self.observed = MeterLog(self.sim, self.unit.name)
        if self.serial:
            self.observed.watch(self.worker)
        # The state directory the wiring-mismatch record lives in, as the App lends
        # it (``attach``).
        self.state_dir = state_dir or journal_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.driver.attach(
            DriverServices(
                wall=self.clock.wall,
                state_dir=self.state_dir,
                holds_lease=lambda unit, session: True,
                lease_epoch=lambda unit: 0,
                taken_back=lambda unit: self.hold == "taken_back",
                setup_kept=lambda unit: 0,
                mark_setup_kept=lambda unit, epoch, setup_id: None,
                stimulus_snapshot=lambda session, unit, since_wall: ([], []),
                schedule_background=self.worker.schedule_background,
            )
        )

    def _taken_back(self, unit: str, detail: str) -> list[dict]:
        self.hold = "taken_back"
        return []

    def _behind_adapter(self) -> Vxi11Transport:
        says = f"ACME,GPIB adapter,{self.unit.gateway_serial},1.0\n".encode()
        clock, sleep = self.clock.monotonic, self.clock.sleep
        self.server = SimGateway(
            {ADAPTER: SimAnswerer({b"*IDN?\n": says}), self.unit.link: self.sim},
            clock=clock,
            sleep=sleep,
        )
        link = link_of(self.family, self.unit)
        return link.to_unit(
            self.family, self.unit, clock=clock, connect=self.server.connect
        )

    def open_transport(self) -> Transport:
        """As the family's own ``open_transport`` builds it: at the unit's line
        settings, with the family's stream test. On USBTMC it's a plain one."""
        if self.network:
            return self._behind_adapter()
        if self.settings is None:
            clock, sleep = self.clock.monotonic, self.clock.sleep
            return UsbtmcTransport(
                partial(SimKernelPort, self.sim, clock, sleep),
                self.family.stb_mode,
                clock=clock,
                sleep=sleep,
            )
        return link_of(self.family, self.unit).over(
            self.family,
            self.unit,
            lambda: SimSerialPort(
                self.sim,
                self.settings,
                clock=self.clock.monotonic,
                sleep=self.clock.sleep,
            ),
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
            usb_path="1-8.3",
        )

    @property
    def lines(self) -> list[str]:
        if not self.serial:
            return list(self.sim.received)
        return [event.detail["text"] for event in self.sim.log if event.kind == "line"]

    @property
    def health(self) -> Health:
        return self.worker.state.health

    async def initialize(self) -> None:
        """Start-up (open, identify), and wait for it."""
        self.worker.initialize()
        await self.settle()

    async def settle(self) -> None:
        await self.run(lambda ctx: None, writes=False, priority=Priority.JOB)

    async def run[T](
        self,
        fn: Callable[[Any], T],
        *,
        writes: bool = False,
        priority: Priority = Priority.NORMAL,
        deadline_s: float = 60.0,
    ) -> T:
        return await self.worker.submit(
            fn,
            label="test",
            authority=READER,
            writes=writes,
            deadline_s=deadline_s,
            priority=priority,
        )

    def wire(self, entry: str) -> str:
        """The wire text of the catalog entry's set form, or else its query."""
        found = self.catalog.entry(entry)
        return (found.set or found.query).wire

    async def query(self, text: str, *, authority: Authority = READER):
        """A direct query, framed as command_query frames it."""
        parsed = parse(self.catalog, text)
        return await self.worker.submit(
            _query_sequence(self.driver, self.unit.name, parsed, text),
            label="command_query",
            authority=authority,
            writes=False,
            deadline_s=60.0,
        )

    async def set(self, text: str, *, authority: Authority = READER):
        """A direct set, framed as command_set frames it."""
        parsed = parse(self.catalog, text)
        return await self.worker.submit(
            _set_sequence(self.driver, self.unit.name, parsed, text, live=False),
            label="command_set",
            authority=authority,
            writes=True,
            deadline_s=60.0,
        )

    async def configure(self, *, authority: Authority = READER, **args: Any):
        """meter_configure's own sequence, as the tool submits it."""
        parsed = ConfigureArgs(**args)
        return await self.worker.submit(
            lambda ctx: self.driver.configure_in(ctx, parsed),
            label=f"{self.unit.name}_configure",
            authority=authority,
            writes=True,
            deadline_s=60.0,
        )

    async def current_path(self, *, authority: Authority = APPROVED, **args: Any):
        """meter_current_path's own sequence, as the tool submits it: approved in
        Claude Code's prompt unless ``authority`` says otherwise."""
        parsed = CurrentPathArgs(**args)
        return await self.worker.submit(
            lambda ctx: self.driver.current_path_in(ctx, parsed),
            label=f"{self.unit.name}_current_path",
            authority=authority,
            writes=True,
            deadline_s=60.0,
        )

    async def jack(self):
        """The family's jack status, read on the worker."""
        return await self.run(self.driver.jack_status)

    def requested(self, lines: list[str]) -> list[str]:
        """The setters among ``lines`` that a call asked for: neither queries nor
        the remote and local commands its framing sends."""
        framing = {self.wire("remote"), self.wire("local")}
        return [
            line for line in lines if not line.endswith("?") and line not in framing
        ]

    def since(self, count: int) -> list[str]:
        return self.lines[count:]

    @property
    def call(self):
        app = SimpleNamespace(
            workers={self.unit.name: self.worker}, wall=self.clock.wall
        )
        return SimpleNamespace(app=app, authority=READER)

    async def read(self, **args):
        return await self.driver.read(self.call, ReadArgs(**args))

    async def status(self):
        return await self.driver.status(self.call, StatusArgs())

    def after_reply(self, entry: str, action: Callable[[int], None]) -> None:
        """Arrange a change on the worker's clock, between prompt transactions."""
        observe = self.driver.observe_reply
        replies = itertools.count(1)

        def observed(ctx, entry_id, reply):
            observe(ctx, entry_id, reply)
            if entry_id == entry:
                action(next(replies))

        self.driver.observe_reply = observed

    async def stop(self) -> None:
        await self.worker.stop(drain_s=WAIT_S)
        thread = self.worker._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, WAIT_S)
            assert not thread.is_alive()


_rigs = itertools.count()


@asynccontextmanager
async def meter_rig(
    family: type[CurrentPathMeter],
    make_sim: MakeSim,
    tmp_path: Path,
    *,
    initialize: bool = True,
    unit: UnitConfig | None = None,
    state_dir: Path | None = None,
):
    """A started ``MeterRig``, initialized unless told not to, stopped at the end.
    ``state_dir`` is the state directory to lend its driver (a fresh one under
    ``tmp_path`` by default)."""
    journal_dir = tmp_path / f"rig-{next(_rigs)}"
    journal_dir.mkdir()
    rig = MeterRig(family, make_sim, journal_dir, unit=unit, state_dir=state_dir)
    rig.worker.start()
    ran = False
    try:
        if initialize:
            await rig.initialize()
        yield rig
        ran = True
    finally:
        await rig.stop()
    if ran and rig.serial:  # the meter check's rules hold over everything the test did
        assert_meter_safe(
            rig.observed,
            serial=rig.unit.instrument_serial,
            jack=rig.unit.current_jack,
        )


# --- The checks ----------------------------------------------------------------------


async def check_identity(family, make_sim, tmp_path, **_) -> None:
    async with meter_rig(family, make_sim, tmp_path) as rig:
        assert rig.health is Health.OK, rig.worker.state.health_reason
        identity = rig.worker.state.identity
        assert identity is not None and identity.row in family.models
        assert rig.worker.state.profile == identity.row.profile


async def check_refuses_limits_and_unknown_jacks(
    family, make_sim, tmp_path, **_
) -> None:
    for jack in sorted(family.current_jacks):
        family(meter_unit(family, current_jack=jack))
    refused = {
        "limits": meter_unit(family, limits={"CH1": {"volts": 5.0, "amps": 0.1}}),
        "current_jack": meter_unit(family, current_jack="no such jack"),
    }
    refused["current_jack, one of"] = meter_unit(family, current_jack=None)
    for said, unit in refused.items():
        with pytest.raises(ConfigError, match=said):
            family(unit)
        # The App builds the unit's driver from the family its loader finds, so
        # a bench file edit adding such a unit is refused too.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                app_module, "load_drivers", lambda drivers_dir: {family.model: family}
            )
            with pytest.raises(ConfigError, match=said):
                App(BenchConfig(units={"meter": unit}, state_dir=tmp_path / "state"))


async def check_model_outside_table_refused(family, make_sim, tmp_path, **_) -> None:
    # Which row the simulated meter answers as, from a rig of the whole table.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        identity = rig.worker.state.identity
        assert identity is not None, rig.worker.state.health_reason
        answered = identity.row
    rows = tuple(row for row in family.models if row != answered)
    rows = rows or (replace(answered, idn_model="NONE"),)  # a table can't be empty
    narrow = type(
        f"Without{answered.idn_model}",
        (family,),
        {
            "models": rows,
            # Only rows still in the table can name bench-checked firmware.
            "checked_text": (
                family.checked_text if any(row.bench_checked for row in rows) else None
            ),
            "__module__": __name__,
        }
        | (
            {}
            if kinds_of(family) == ("serial",)
            else {"identity_sequence": family.identity_sequence}
        ),
    )
    async with meter_rig(narrow, make_sim, tmp_path, initialize=False) as rig:
        rig.worker.initialize()
        # The refusal is checked below, on the worker's state.
        with contextlib.suppress(Exception):
            await rig.settle()
        assert rig.health is not Health.OK
        assert rig.worker.state.identity is None
        reason = rig.worker.state.health_reason or ""
        # One on a bus isn't asked again, and then its whole reply is there.
        named = answered.idn_model if rig.network else repr(answered.idn_model)
        assert named in reason, reason
        # Nothing but the identity query was ever sent: no setter, no other query.
        assert rig.lines and set(rig.lines) == {"*IDN?"}, rig.lines


# --- The session ----------------------------------------------------------------------


def gives_back(rig: MeterRig) -> bool:
    """Whether a command gives the panel back. Only one behind an adapter may lack it."""
    return not rig.network or getattr(rig.driver, "gives_back", True)


def _setters(rig: MeterRig, lines: list[str]) -> list[str]:
    """The lines that aren't queries, nor the local command (which only gives the
    panel back). On a serial line without a prompt each call begins with the remote
    command, which isn't one either."""
    own = {rig.wire("local")} if gives_back(rig) else set()
    if rig.settings and not rig.serial:
        own.add(rig.wire("remote"))
    return [line for line in lines if not line.endswith("?") and line not in own]


async def check_connect_clears_then_identifies_then_frees_the_panel(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path, initialize=False) as rig:
        panel.enter_remote(rig.sim)
        assert panel.in_remote(rig.sim)
        start = len(rig.sim.log)
        await rig.initialize()
        assert rig.health is Health.OK, rig.worker.state.health_reason
        traffic = [e for e in rig.sim.log[start:] if e.kind in ("clear", "line")]
        lines = [e.detail["text"] for e in traffic if e.kind == "line"]
        assert traffic[0].kind == "clear", traffic[:3]  # Ctrl-C before anything
        assert lines[:2] == [rig.wire("common.idn"), rig.wire("common.esr")], lines
        # The connect sequence ends with the local command; start-up then reads.
        local = lines.index(rig.wire("local"))
        assert all(line.endswith("?") for line in lines[local + 1 :]), lines
        assert rig.wire("remote") not in lines
        assert not panel.in_remote(rig.sim)
        assert rig.worker.state.remote == "local"


async def check_a_takeover_while_held_sends_no_setter(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set(panel.setting)
        assert rig.worker.state.remote == "held" and panel.in_remote(rig.sim)
        panel.take_back(rig.sim)
        panel.change(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set(panel.other_setting)
        await rig.settle()
        assert _setters(rig, rig.since(count)) == [], rig.since(count)
        assert rig.worker.takeovers() == 1
        assert any(n.startswith(TAKEN_BACK) for n in rig.worker.state.notices)
        assert rig.worker.state.remote in ("unknown", "local")
        # Readings still work; changes are refused with nothing sent.
        result = await rig.query(panel.query)
        assert result.reply.strip()
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set(panel.other_setting)
        assert rig.since(count) == []
        # bench_reclaim, approved: changes work again.
        assert rig.worker.reclaimed(rig.worker.takeovers())
        rig.hold = "held"
        await rig.set(panel.other_setting)
        assert panel.other_setting in rig.lines[count:]


async def check_a_panel_change_while_not_held_is_reported_not_a_takeover(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path) as rig:
        await rig.query(panel.query)
        panel.change(rig.sim)
        result = await rig.query(panel.query)
        assert any("changed at its panel" in note for note in result.notes), (
            result.notes
        )
        # Remembered: the next read reports nothing more.
        again = await rig.query(panel.query)
        assert not any("changed at its panel" in n for n in again.notes)
        assert rig.worker.takeovers() == 0
        after = "local" if gives_back(rig) else "unknown"
        assert rig.worker.state.remote == after
        count = len(rig.lines)
        await rig.set(panel.setting)
        assert panel.setting in rig.since(count)


async def check_a_power_cycle_reidentifies_before_any_write(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    idn, esr = "", ""

    def before_any_setter(rig: MeterRig, lines: list[str]) -> None:
        assert lines[:2] == [esr, idn], lines
        first = min(
            (i for i, line in enumerate(lines) if not line.endswith("?")),
            default=len(lines),
        )
        assert idn in lines[:first], lines

    # Not held: re-identified, then the change goes on.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        idn, esr = rig.wire("common.idn"), rig.wire("common.esr")
        await rig.query(panel.query)
        panel.power_cycle(rig.sim)
        count = len(rig.lines)
        result = await rig.set(panel.setting)
        before_any_setter(rig, rig.since(count))
        assert panel.setting in rig.since(count)
        assert any("power-on" in note for note in result.notes), result.notes
        assert rig.worker.takeovers() == 0 and rig.health is Health.OK
    # Held: a takeover, the meter local, and the change refused.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set(panel.setting)
        assert rig.worker.state.remote == "held"
        panel.power_cycle(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set(panel.other_setting)
        lines = rig.since(count)
        before_any_setter(rig, lines)
        assert panel.other_setting not in lines
        assert rig.worker.takeovers() == 1
        assert rig.worker.state.remote == "local"
        assert (await rig.query(panel.query)).reply.strip()  # reads go on
    # Mid-burst, a power-up invalidates the comparison. Nothing else (even
    # the worker's error read) goes out under the old identity.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set(panel.setting)
        rig.after_reply(
            "measure.display", lambda n: panel.power_cycle(rig.sim) if n == 2 else None
        )
        result = await rig.read(mode="burst", count=5)
        assert result.partial and "power-on" in result.reason and result.samples == 1
        assert rig.worker.takeovers() == 1
        assert rig.lines[-1] == esr and rig.worker.state.identity is None
        assert (await rig.status()).last_reading is None
    # An approved call (route prompt, a direct set's sequence) meeting the power
    # cycle: refused, with nothing it asked for sent.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        await rig.query(panel.query)
        panel.power_cycle(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match="approved call never goes on"):
            await rig.set(panel.setting, authority=APPROVED)
        lines = rig.since(count)
        before_any_setter(rig, lines)
        assert panel.setting not in lines and rig.wire("remote") not in lines
        assert rig.worker.state.identity is not None  # re-identified all the same
        # The next call, not approved, goes on.
        await rig.set(panel.setting)
        assert panel.setting in rig.since(count)
        # An approved call that opens the link again after the meter was switched
        # off and on: its connect sequence reads the power-on bit, and it is
        # refused all the same.
        panel.switch_off(rig.sim)
        with pytest.raises(Exception):  # noqa: B017 - it isn't there
            await rig.query(panel.query)
        assert rig.health is Health.ABSENT
        panel.power_cycle(rig.sim)
        panel.switch_on(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match="approved call never goes on"):
            await rig.set(panel.setting, authority=APPROVED)
        lines = rig.since(count)
        assert lines[:2] == [idn, esr], lines
        assert panel.setting not in lines and rig.wire("remote") not in lines
    # Another meter answering after the power-up: nothing written.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.sim.serial = "7654321"
        count = len(rig.lines)
        with pytest.raises(ToolError):
            await rig.set(panel.setting)
        assert rig.since(count) == [esr, idn], rig.since(count)
        assert rig.worker.state.identity is None


async def check_reads_never_lock_the_panel(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"  # a session holds it: its reads still don't lock it
        count = len(rig.lines)
        await rig.query(panel.query)
        panel.power_cycle(rig.sim)
        await rig.query(panel.query)
        await rig.query(panel.query)
        lines = rig.since(count)
        assert rig.wire("remote") not in lines, lines
        assert not panel.in_remote(rig.sim)
        assert rig.worker.state.remote == "local"
        panel.change(rig.sim)  # the panel answers its keys


async def check_a_lost_prompt_recovers_once_and_names_the_menu(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    def lose(rig, *at_the_panel):
        """Drop the line after the next ``*ESR?``, once, with that done before it."""
        done = []

        def after_esr(_):
            if not done:
                done.append(True)
                for act in at_the_panel:
                    act(rig.sim)
                panel.drop_line(rig.sim)

        rig.after_reply("common.esr", after_esr)

    # One line dropped, no menu open by the time recovery runs: a lost answer. The
    # meter is OK, and while held the hold stays until a second one.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set(panel.setting)
        start = len(rig.sim.log)
        lose(rig)
        with pytest.raises(AmbiguousIO) as caught:
            await rig.query(panel.query)
        notes = " ".join(getattr(caught.value, "__notes__", ()))
        assert "lost the answer" in notes and "one may have been" in notes, notes
        assert "the session goes on" in notes, notes
        # The lost line, then the clear, then *IDN?, before anything else.
        traffic = [
            e.detail.get("text", "<clear>")
            for e in rig.sim.log[start:]
            if e.kind in ("clear", "line")
        ]
        lost = traffic.index("<clear>") - 1
        assert traffic[lost] == caught.value.command
        assert traffic[lost + 2] == rig.wire("common.idn"), traffic
        assert _setters(rig, traffic[lost + 3 :]) in ([], ["PRINT 0"]), traffic
        assert rig.health is Health.OK
        assert rig.worker.takeovers() == 0 and rig.worker.state.remote == "held"
        await rig.set(panel.setting)  # nothing changed at the panel: it goes on
        for _ in range(2):  # the second one of this hold, then the first of the next
            lose(rig)
            with pytest.raises(AmbiguousIO):
                await rig.query(panel.query)
            assert rig.worker.takeovers() == 1
            rig.hold = "held"  # reclaimed
            await rig.set(panel.setting)
    # Someone at the panel around the lost answer: the recovery finds it itself.
    # A power cycle leaves every setting as it was here, but the lost line is the
    # one that would have reported it.
    for act in (lambda sim: panel.fix_range(sim, 2), panel.press_modifier, None):
        async with meter_rig(family, make_sim, tmp_path) as rig:
            rig.hold = "held"
            await rig.set(panel.setting)
            if act is None:
                panel.drop_line(rig.sim)  # the call's first line, *ESR?
            else:
                lose(rig, panel.take_back, act)
            with pytest.raises(AmbiguousIO):
                await rig.query(panel.query)
            assert rig.worker.takeovers() == 1, "settings not compared at once"
            assert rig.health is Health.OK
    # The answer to a change of Beamfind's own is lost: whether it took can't be told
    # from a change at the panel, and it isn't sent again.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set(panel.setting)
        before_write = rig.driver.before_write

        def drop_it(ctx, form):
            before_write(ctx, form)
            panel.drop_line(rig.sim)

        rig.driver.before_write = drop_it
        with pytest.raises(AmbiguousIO):
            await rig.set(panel.other_setting)
        assert rig.lines.count(panel.other_setting) == 1
        assert rig.worker.takeovers() == 1
    # The menu still open: Ctrl-C answers, *IDN? doesn't, and the meter is absent.
    for held in (False, True):
        async with meter_rig(family, make_sim, tmp_path) as rig:
            if held:
                rig.hold = "held"
                await rig.set(panel.setting)
                panel.take_back(rig.sim)
            panel.open_menu(rig.sim)
            with pytest.raises(AmbiguousIO) as caught:
                await rig.query(panel.query)
            step = caught.value.fault.next_step  # the likely cause comes first
            assert step.index("menu") < step.index("switched on") < step.index("cable")
            assert rig.health is Health.ABSENT and rig.worker.takeovers() == held
            reason = rig.worker.state.health_reason or ""
            for words in ("menu", "power switch", "RS-232"):
                assert words in reason, reason
            panel.close_menu(rig.sim)
            assert (await rig.query(panel.query)).reply.strip()
            assert rig.health is Health.OK


async def check_the_meter_is_never_quarantined_or_wedged(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    never = (Health.QUARANTINED, Health.WEDGED)
    async with meter_rig(family, make_sim, tmp_path) as rig:
        # Switched off: absent, and absent again while it stays off.
        panel.switch_off(rig.sim)
        for _ in range(2):
            with pytest.raises(Exception):  # noqa: B017 - it isn't there
                await rig.query(panel.query)
            assert rig.health is Health.ABSENT, rig.worker.state.health_reason
            assert rig.driver.busy_reasons(rig.worker.state) == []
        panel.switch_on(rig.sim)
        assert (await rig.query(panel.query)).reply.strip()
        assert rig.health is Health.OK
        # A reply with no prompt, and an *ESR? reply that isn't a number.
        panel.drop_line(rig.sim)
        with pytest.raises(AmbiguousIO):
            await rig.query(panel.query)
        assert rig.health is Health.OK
        esr = rig.wire("common.esr")
        original = rig.sim._queries[esr]
        rig.sim._queries[esr] = lambda t: "garbled"
        with pytest.raises(AmbiguousIO, match="not a number"):
            await rig.query(panel.query)
        rig.sim._queries[esr] = original
        assert rig.health not in never
        assert (await rig.query(panel.query)).reply.strip()
        assert rig.health is Health.OK


# --- Readings and status -------------------------------------------------------------


async def check_a_fresh_reading_in_trigger_1(family, make_sim, tmp_path, *, panel):
    async with meter_rig(family, make_sim, tmp_path) as rig:
        panel.volts(rig.sim, 0.125)
        start = len(rig.lines)
        [reading] = (await rig.read()).readings
        lines = rig.since(start)
        assert all(line.endswith("?") for line in lines)
        assert lines.count("MEAS1?") == 1 and "VAL?" not in lines
        assert reading.acquisition == "fresh" and reading.validity == "ok"
        assert reading.value == 0.125 and reading.range_code == 1
        assert reading.display == "primary" and reading.measured_at is None
        assert not panel.in_remote(rig.sim)


async def check_a_fresh_reading_in_trigger_2_or_3_triggers_then_reads(
    family, make_sim, tmp_path, *, panel
):
    async with meter_rig(family, make_sim, tmp_path) as rig:
        panel.trigger(rig.sim, 2)
        panel.volts(rig.sim, 0.15)
        start = len(rig.lines)
        [reading] = (await rig.read()).readings
        lines = rig.since(start)
        assert _setters(rig, lines) == ["*TRG"]
        assert lines[lines.index("*TRG") + 1] == "VAL?"
        assert not any(line.startswith("MEAS") for line in lines)
        assert reading.value == 0.15 and reading.acquisition == "fresh"
        assert not panel.in_remote(rig.sim)


async def check_latest_says_when_it_was_read_and_may_be_old(
    family, make_sim, tmp_path, *, panel
):
    async with meter_rig(family, make_sim, tmp_path) as rig:
        panel.volts(rig.sim, 0.12)
        panel.trigger(rig.sim, 3)
        [first] = (await rig.read()).readings
        panel.volts(rig.sim, 1.6)
        rig.clock.sleep(3600)
        start, now = len(rig.lines), rig.clock.wall()
        [latest] = (await rig.read(mode="latest")).readings
        assert latest.value == first.value == 0.12
        assert first.range_code == 1
        assert latest.range_code is None and latest.resolution is None
        assert latest.acquisition == "latest" and latest.may_be_arbitrarily_old
        assert latest.measured_at is None and now <= latest.read_at <= rig.clock.wall()
        assert latest.read_at >= first.read_at + 3600
        # A rate change blanks the display until the next external trigger.
        panel.change(rig.sim)
        result = await rig.read(mode="latest")
        [blank] = result.readings
        assert blank.validity == "no_data" and blank.value is None
        assert "no reading" in result.reason.lower()
        lines = rig.since(start)
        assert lines.count("VAL?") == 2 and not _setters(rig, lines)
        assert not any(line.startswith("MEAS") for line in lines)
        assert rig.health is Health.OK


async def check_overload_of_either_sign_is_never_a_value(
    family, make_sim, tmp_path, *, panel
):
    async with meter_rig(family, make_sim, tmp_path) as rig:
        panel.fix_range(rig.sim, 1)
        panel.volts(rig.sim, 1)
        [positive] = (await rig.read()).readings
        panel.volts(rig.sim, -1)
        result = await rig.read(mode="burst", count=2)
        assert len(result.readings) == 2
        for reading in [positive, *result.readings]:
            assert reading.validity == "overload" and reading.value is None
        stats = result.statistics["primary"]
        assert stats.count == 0 and stats.mean is stats.minimum is stats.maximum is None


async def check_settled_ends_when_steady_or_at_its_limit(
    family, make_sim, tmp_path, *, panel
):
    async with meter_rig(family, make_sim, tmp_path) as rig:
        # Less than three counts apart, but on different ranges. The first
        # sample can't count toward the window on the new range.
        panel.volts(rig.sim, 0.199999)
        rig.after_reply(
            "common.esr", lambda n: panel.volts(rig.sim, 0.2) if n == 2 else None
        )
        start = len(rig.lines)
        result = await rig.read(mode="settled")
        assert result.settled and not result.partial
        assert [r.range_code for r in result.readings] == [1, 2, 2, 2]
        assert result.tolerance == pytest.approx(3e-5)
        assert not _setters(rig, rig.since(start))

        rig.sim._queries["RANGE1?"] = lambda t: "?"
        start = rig.clock.monotonic()
        result = await rig.read(mode="settled", timeout_s=3)
        assert result.settled is None and result.partial and result.tolerance is None
        assert "range" in result.reason and "limit" in result.reason
        assert len(result.readings) >= 3
        assert all(r.range_code is None for r in result.readings)
        assert rig.clock.monotonic() - start <= 4
    async with meter_rig(family, make_sim, tmp_path) as rig:
        # The second measurement dips just below the boundary. By the
        # range query the input is back, within one count of every sample.
        panel.volts(rig.sim, 0.2)
        rig.after_reply(
            "common.esr", lambda n: panel.volts(rig.sim, 0.199999) if n == 2 else None
        )
        rig.after_reply(
            "measure.display", lambda n: panel.volts(rig.sim, 0.2) if n == 2 else None
        )
        result = await rig.read(mode="settled")
        second = result.readings[1]
        assert second.value == 0.199999
        assert second.range_code is None and second.resolution is None
        assert [r.range_code for r in result.readings] == [2, None, 2, 2, 2]
        assert result.settled and not result.partial
        assert result.tolerance == pytest.approx(3e-5)
    async with meter_rig(family, make_sim, tmp_path) as rig:
        # On the fast rate the last digit here is 10 microvolts. A spread
        # of exactly three counts qualifies, but four counts doesn't.
        panel.change(rig.sim)
        panel.volts(rig.sim, 0.1)
        await rig.read()  # Let autorange settle after the rate change.

        def vary(n):
            if n == 2:
                panel.volts(rig.sim, 0.10004)
            if n == 3:
                panel.volts(rig.sim, 0.10001)

        rig.after_reply("common.esr", vary)
        result = await rig.read(mode="settled")
        assert result.settled and result.samples == 4
        assert all(r.range_code == 1 for r in result.readings)
        assert result.tolerance == pytest.approx(3e-5)


async def check_burst_reports_statistics_and_ends_only_on_a_configuration_change(
    family, make_sim, tmp_path, *, panel
):
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set(panel.setting)
        panel.volts(rig.sim, 0.1)
        # The opening rate query fails. The first sample establishes the
        # rate against which the later panel change must still be caught.
        rate = rig.sim._queries["RATE?"]

        def unreadable_once(t):
            rig.sim._queries["RATE?"] = rate
            return "?"

        rig.sim._queries["RATE?"] = unreadable_once

        def change(n):
            if n == 2:
                panel.volts(rig.sim, 1.0)  # autorange moves
            if n == 3:
                panel.take_back(rig.sim)
                panel.change(rig.sim)

        rig.after_reply("common.esr", change)
        start = len(rig.lines)
        result = await rig.read(mode="burst", count=6)
        assert result.partial and "rate" in result.reason
        assert [r.range_code for r in result.readings] == [1, 2]
        stats = result.statistics["primary"]
        assert stats.count == 2 and stats.minimum == 0.1 and stats.maximum == 1.0
        assert stats.mean == pytest.approx(0.55) and result.samples_per_s > 0
        assert rig.worker.takeovers() == 1
        assert not _setters(rig, rig.since(start))
        assert (await rig.status()).remote == "taken_back"
        with pytest.raises(ToolError, match=TAKEN_BACK):
            await rig.set(panel.other_setting)
    # The opening comparison can find the takeover before the first sample.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set(panel.setting)
        panel.take_back(rig.sim)
        panel.change(rig.sim)
        result = await rig.read(mode="burst", count=5)
        assert result.partial and not result.readings
        assert rig.worker.takeovers() == 1 and "MEAS1?" not in rig.lines
    # Cancel while the first reply is arriving. Let the worker finish the
    # transaction, then wait behind it to check there was no second sample.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        arrived, resume = threading.Event(), threading.Event()

        def pause(n):
            if n == 1:
                arrived.set()
                assert resume.wait(WAIT_S)

        rig.after_reply("measure.display", pause)
        call = asyncio.create_task(rig.read(mode="burst", count=5))
        try:
            assert await asyncio.to_thread(arrived.wait, WAIT_S)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        finally:
            resume.set()
        await rig.settle()
        assert rig.lines.count("MEAS1?") == 1


async def check_status_shows_unknown_for_what_it_could_not_read(
    family, make_sim, tmp_path, *, panel
):
    async with meter_rig(family, make_sim, tmp_path) as rig:
        start = len(rig.lines)
        empty = await rig.status()
        assert empty.last_reading is None and empty.wire_mode_as_sent is None
        assert empty.configuration.secondary.on is False
        assert empty.esr == 16  # the expected refusal, as read
        [last] = (await rig.read()).readings
        rig.sim._queries["FUNC2?"] = lambda t: "?"
        rig.sim._queries["RATE?"] = lambda t: "?"
        rig.sim._queries["TRIGGER?"] = lambda t: "0"
        rig.sim._queries["RANGE1?"] = lambda t: "0"
        rig.sim._queries["FORMAT?"] = lambda t: "99"
        result = await rig.status()
        state = result.configuration
        assert state.rate is None and state.secondary.on is None
        assert state.secondary.function is None and state.secondary.range_code is None
        assert state.primary.autorange and state.primary.function == "VDC"
        assert state.primary.range_code is state.format is state.trigger is None
        assert result.local_key is None
        assert result.health == "ok" and result.remote == "local"
        assert result.profile == rig.worker.state.profile
        assert result.jack.declared == rig.unit.current_jack
        assert result.last_reading == last
        assert all(line.endswith("?") for line in rig.since(start))
        assert rig.since(start).count("MEAS1?") == 1 and "VAL?" not in rig.since(start)
        assert not panel.in_remote(rig.sim)
        with pytest.raises(ToolError, match="unknown trigger"):
            await rig.read()
        assert rig.since(start).count("MEAS1?") == 1
    async with meter_rig(family, make_sim, tmp_path) as rig:
        # The typed wire selection records its last successful send. A
        # direct command invalidates that information even if it was a rate.
        rig.driver.wire_mode_as_sent = 4
        assert (await rig.status()).wire_mode_as_sent == 4
        [last] = (await rig.read()).readings
        await rig.set(panel.setting)
        after = await rig.status()
        assert after.wire_mode_as_sent is None
        # A reading is no setting: the direct set leaves the last one shown.
        assert after.last_reading == last
        rig.driver.wire_mode_as_sent = 2
        panel.power_cycle(rig.sim)
        assert (await rig.status()).wire_mode_as_sent is None


# --- The current path ------------------------------------------------------------------
#
# These checks drive the class's DMM4020 column of the effect table, so the family's
# simulated meter must speak the ``dmm4020`` profile by default (a family's own tests
# cover its other profiles).


def _dmm4020(rig: MeterRig) -> None:
    assert rig.worker.state.profile == "dmm4020", rig.worker.state.profile


def _lead(family: type[CurrentPathMeter], jack: str, **overrides: Any) -> UnitConfig:
    return meter_unit(family, current_jack=jack, **overrides)


def _path_args(rig: MeterRig, primary: str, secondary: str = "off", **args: Any):
    """meter_current_path's arguments for a meter whose displays read ``primary``
    and ``secondary``, with the bench file's jack, no mismatch recorded and the
    DMM4020 profile, unless ``args`` says otherwise."""
    return {
        "expect": {"primary": primary, "secondary": secondary},
        "jack": rig.unit.current_jack,
        "wiring_mismatch": False,
        "profile": "dmm4020",
    } | args


def _probe_lines(rig: MeterRig, lines: list[str]) -> list[int]:
    """Where a range setter (the probe's, and its restore) appears in ``lines``."""
    ranging = (rig.wire("range.set") + " ", rig.wire("range.auto"))
    return [
        i
        for i, line in enumerate(lines)
        if not line.endswith("?")
        and (line.startswith(ranging[0]) or line == ranging[1])
    ]


async def check_resistance_continuity_and_diode_are_ordinary_settings(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    # A test current is an ordinary setting: no prompt, no probe.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        _dmm4020(rig)
        count = len(rig.lines)
        for function, extra in (("OHMS", {"wires": 4}), ("CONT", {}), ("DIODE", {})):
            result = await rig.configure(function=function, **extra)
            assert result.stopped is None and not result.probes, result
            assert result.after.primary.function == function, result.after
        sent = rig.requested(rig.since(count))
        assert sent == ["OHMS", "WIRE4", "CONT", "DIODE"], sent
        assert _probe_lines(rig, rig.since(count)) == []
        assert rig.driver.wire_mode_as_sent == 4  # as last sent: it can't be read back
        # And back to volts.
        result = await rig.configure(function="VDC")
        assert result.after.primary.function == "VDC"


async def check_entering_current_on_a_declared_10a_jack_is_ordinary_then_probed(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path, unit=_lead(family, "10A")) as rig:
        _dmm4020(rig)
        panel.move_lead(rig.sim, "10A")
        count = len(rig.lines)
        result = await rig.configure(function="ADC", rate="F")
        lines = rig.since(count)
        assert [p.outcome for p in result.probes] == ["10A"], result.probes
        assert result.stopped is None, result.stopped
        # The entry, then the probe right after it, then the rate.
        entry = lines.index(rig.wire("function.adc"))
        probe = _probe_lines(rig, lines)
        assert probe and min(probe) > entry, lines
        assert lines.index("RATE F") > max(probe), lines
        assert result.after.primary.function == "ADC"
        assert result.after.primary.autorange is True  # put back as it was
    # Declared mA, or none: the prompt, with nothing the call asked for sent.
    for jack in ("mA", "none"):
        async with meter_rig(
            family, make_sim, tmp_path, unit=_lead(family, jack)
        ) as rig:
            count = len(rig.lines)
            with pytest.raises(ToolError, match="meter_current_path"):
                await rig.configure(function="ADC")
            assert rig.requested(rig.since(count)) == [], rig.since(count)


async def check_a_confirmed_ma_probe_records_a_mismatch_and_an_inconclusive_one_doesnt(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    # With 10 A declared and the lead in the mA jack, the meter can start
    # measuring current once before the probe reports and records the mismatch.
    # The next entry needs the prompt.
    async with meter_rig(family, make_sim, tmp_path, unit=_lead(family, "10A")) as rig:
        _dmm4020(rig)
        panel.move_lead(rig.sim, "mA")
        result = await rig.configure(function="ADC", rate="F")
        assert [p.outcome for p in result.probes] == ["mismatch"], result.probes
        assert result.stopped and "RATE F" not in result.sent, result
        assert any("mismatch is recorded" in note for note in result.notes)
        status = await rig.jack()
        assert status.mismatch.state == "recorded" and status.mismatch.saved
        assert status.last_probe and status.last_probe.outcome == "mismatch"
        assert jack_record.path_for(rig.state_dir, rig.unit.name).exists()
        # The probe's refused range is no error.
        assert not any("bit 4" in note for note in result.notes), result.notes
        panel.select(rig.sim, "VDC", None)
        count = len(rig.lines)
        with pytest.raises(ToolError, match="meter_current_path"):
            await rig.configure(function="ADC")
        assert rig.requested(rig.since(count)) == [], rig.since(count)
    # An inconclusive probe (REL on, which fixes the range) proves nothing and
    # records nothing: the leave it was for is refused, saying what blocked it.
    async with meter_rig(family, make_sim, tmp_path, unit=_lead(family, "10A")) as rig:
        panel.move_lead(rig.sim, "mA")
        panel.select(rig.sim, "ADC", None)
        await rig.set("REL")
        count = len(rig.lines)
        with pytest.raises(ToolError, match="clear REL first") as caught:
            await rig.configure(function="VDC")
        assert "meter_current_path" in str(caught.value)
        assert rig.wire("function.vdc") not in rig.since(count)
        status = await rig.jack()
        assert status.mismatch.state == "none", status
        assert status.last_probe and status.last_probe.outcome == "inconclusive"
        assert not jack_record.path_for(rig.state_dir, rig.unit.name).exists()


async def check_leaving_current_needs_a_confirmed_10a_probe_or_the_prompt(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path, unit=_lead(family, "10A")) as rig:
        _dmm4020(rig)
        panel.move_lead(rig.sim, "10A")
        panel.select(rig.sim, "ADC", None)
        # Confirmed in the same call, while still in DC current: ordinary.
        count = len(rig.lines)
        result = await rig.configure(function="VDC")
        lines = rig.since(count)
        assert [p.outcome for p in result.probes] == ["10A"], result.probes
        assert max(_probe_lines(rig, lines)) < lines.index(rig.wire("function.vdc"))
        assert result.after.primary.function == "VDC"
        # A probe from an earlier call proves nothing now: the lead moves to the mA
        # jack, and the next leave probes again, and is refused.
        panel.select(rig.sim, "ADC", None)
        panel.move_lead(rig.sim, "mA")
        count = len(rig.lines)
        with pytest.raises(ToolError, match="meter_current_path"):
            await rig.configure(function="VDC")
        assert rig.wire("function.vdc") not in rig.since(count)
        # A current secondary cleared beside a volts primary has no current
        # primary to probe in: the prompt.
        panel.select(rig.sim, "VDC", "ADC")
        count = len(rig.lines)
        with pytest.raises(ToolError, match="meter_current_path"):
            await rig.configure(clear_secondary=True)
        assert rig.requested(rig.since(count)) == [], rig.since(count)
        # Through the prompt: sent, with no probe before it.
        panel.select(rig.sim, "ADC", None)
        count = len(rig.lines)
        result = await rig.current_path(
            **_path_args(
                rig, "ADC", function="VDC", current_path="leaves", wiring_mismatch=True
            )
        )
        lines = rig.since(count)
        assert rig.requested(lines) == ["VDC"], lines
        assert result.current_path == "leaves" and result.probe is None


async def check_the_current_path_tool_checks_its_arguments_and_commits_before_sending(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path, unit=_lead(family, "10A")) as rig:
        _dmm4020(rig)
        panel.move_lead(rig.sim, "10A")
        enter = {"function": "ADC", "current_path": "enters"}
        # Each argument checked against a fresh read and the bench file, and
        # refused with the right value, nothing it asked for sent.
        for wrong, said in (
            ({"expect": {"primary": "OHMS", "secondary": "off"}}, "reads primary VDC"),
            ({"current_path": "leaves"}, "current_path is 'enters'"),
            ({"jack": "mA"}, "jack is '10A'"),
            ({"wiring_mismatch": True}, "wiring_mismatch is false"),
            ({"profile": "fluke45"}, "profile is 'dmm4020'"),
        ):
            count = len(rig.lines)
            with pytest.raises(ToolError, match=said):
                await rig.current_path(**(_path_args(rig, "VDC", **enter) | wrong))
            assert rig.requested(rig.since(count)) == [], (wrong, rig.since(count))
        # Right: the commit comes before anything it asked for, then the entry,
        # then the probe.
        committed: list[int] = []
        args = CurrentPathArgs(**_path_args(rig, "VDC", **enter, range=6))

        def sequence(ctx):
            commit = ctx.commit

            def watched(*a, **k):
                committed.append(len(rig.lines))
                return commit(*a, **k)

            ctx.commit = watched
            return rig.driver.current_path_in(ctx, args)

        count = len(rig.lines)
        result = await rig.worker.submit(
            sequence,
            label="meter_current_path",
            authority=APPROVED,
            writes=True,
            deadline_s=60.0,
        )
        assert len(committed) == 1 and result.op_id
        assert rig.requested(rig.lines[count : committed[0]]) == []
        lines = rig.lines[committed[0] :]
        assert lines.index("ADC") < min(_probe_lines(rig, lines)), lines
        assert result.probe and result.probe.outcome == "10A"
        assert result.after.primary.function == "ADC"
        assert result.after.primary.range_code == 6, result.after
        # A power cycle before the next approved call: refused, nothing it asked
        # for sent, the meter identified again.
        panel.power_cycle(rig.sim)
        count = len(rig.lines)
        with pytest.raises(ToolError, match="approved call never goes on"):
            await rig.current_path(
                **_path_args(rig, "VDC", function="AAC", current_path="enters")
            )
        lines = rig.since(count)
        assert rig.wire("common.idn") in lines
        assert rig.requested(lines) in ([], [rig.wire("print") + " 0"]), lines
        assert "AAC" not in lines


async def check_the_current_path_tool_refuses_an_untouched_path_naming_configure(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path, unit=_lead(family, "10A")) as rig:
        _dmm4020(rig)
        for setup, args in (
            # Volts to resistance: no current function before or after.
            (
                (None, None),
                _path_args(rig, "VDC", function="OHMS", current_path="enters"),
            ),
            # A volts secondary beside a current primary.
            (
                ("ADC", None),
                _path_args(
                    rig,
                    "ADC",
                    display="secondary",
                    function="VDC",
                    current_path="changes function",
                ),
            ),
            # A range change with no current function.
            (
                ("VDC", None),
                _path_args(rig, "VDC", range=2, current_path="changes range"),
            ),
        ):
            if setup[0] is not None:
                panel.select(rig.sim, setup[0], setup[1])
            count = len(rig.lines)
            with pytest.raises(ToolError, match="meter_configure") as caught:
                await rig.current_path(**args)
            assert "untouched" in str(caught.value)
            assert rig.requested(rig.since(count)) == [], rig.since(count)


async def check_configure_reports_before_and_after_read_back(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path) as rig:
        _dmm4020(rig)
        result = await rig.configure(range=3, rate="F", trigger=2)
        assert result.sent == ["RANGE 3", "RATE F", "TRIGGER 2"], result.sent
        assert result.before.rate == "S" and result.before.trigger == 1
        assert result.before.primary.autorange is True
        assert result.after.rate == "F" and result.after.trigger == 2
        assert result.after.primary.autorange is False
        assert result.after.primary.range_code == 3
        assert result.stopped is None
        # A read-back that doesn't match stops the call before the next step, and
        # says what was sent.
        rate = rig.wire("rate") + "?"
        original = rig.sim._queries[rate]
        rig.sim._queries[rate] = lambda t: "M"
        try:
            result = await rig.configure(rate="S", trigger=1)
        finally:
            rig.sim._queries[rate] = original
        assert result.sent == ["RATE S"], result.sent
        assert result.stopped and "RATE? read M" in result.stopped, result.stopped
        assert any(
            "requested settings accepted: ['RATE S']" in note for note in result.notes
        ), result.notes
        # Everything is judged before anything is sent: a refused last step (trigger
        # type 4) stops the whole call.
        count = len(rig.lines)
        with pytest.raises(ToolError, match="rear trigger"):
            await rig.configure(function="OHMS", rate="M", trigger=4)
        assert rig.requested(rig.since(count)) == [], rig.since(count)


async def check_an_unread_secondary_refuses_the_unmarked_route_and_names_the_way(
    family, make_sim, tmp_path, *, panel: Panel, **_
) -> None:
    async with meter_rig(family, make_sim, tmp_path) as rig:
        _dmm4020(rig)
        # A secondary the family can't decode (as an emulating meter might name it).
        rig.sim._secondary = lambda: "PERIOD"
        count = len(rig.lines)
        with pytest.raises(ToolError, match="couldn't be read") as caught:
            await rig.configure(function="OHMS")
        assert "meter_current_path" in str(caught.value)
        assert "meter_status" in str(caught.value)
        with pytest.raises(ToolError, match="meter_configure reads the displays"):
            await rig.set("OHMS")
        assert rig.requested(rig.since(count)) == [], rig.since(count)
        # What doesn't depend on the displays still goes.
        result = await rig.configure(trigger=2)
        assert result.sent == ["TRIGGER 2"]


CHECKS: dict[str, Callable[..., Awaitable[None]]] = {
    "identity": check_identity,
    "refuses_limits_and_unknown_jacks": check_refuses_limits_and_unknown_jacks,
    "model_outside_table_refused": check_model_outside_table_refused,
    "connect_clears_then_identifies_then_frees_the_panel": (
        check_connect_clears_then_identifies_then_frees_the_panel
    ),
    "a_takeover_while_held_sends_no_setter": check_a_takeover_while_held_sends_no_setter,
    "a_panel_change_while_not_held_is_reported_not_a_takeover": (
        check_a_panel_change_while_not_held_is_reported_not_a_takeover
    ),
    "a_power_cycle_reidentifies_before_any_write": (
        check_a_power_cycle_reidentifies_before_any_write
    ),
    "reads_never_lock_the_panel": check_reads_never_lock_the_panel,
    "a_lost_prompt_recovers_once_and_names_the_menu": (
        check_a_lost_prompt_recovers_once_and_names_the_menu
    ),
    "the_meter_is_never_quarantined_or_wedged": (
        check_the_meter_is_never_quarantined_or_wedged
    ),
    "a_fresh_reading_in_trigger_1": check_a_fresh_reading_in_trigger_1,
    "a_fresh_reading_in_trigger_2_or_3_triggers_then_reads": (
        check_a_fresh_reading_in_trigger_2_or_3_triggers_then_reads
    ),
    "latest_says_when_it_was_read_and_may_be_old": (
        check_latest_says_when_it_was_read_and_may_be_old
    ),
    "overload_of_either_sign_is_never_a_value": check_overload_of_either_sign_is_never_a_value,
    "settled_ends_when_steady_or_at_its_limit": check_settled_ends_when_steady_or_at_its_limit,
    "burst_reports_statistics_and_ends_only_on_a_configuration_change": (
        check_burst_reports_statistics_and_ends_only_on_a_configuration_change
    ),
    "status_shows_unknown_for_what_it_could_not_read": (
        check_status_shows_unknown_for_what_it_could_not_read
    ),
    "resistance_continuity_and_diode_are_ordinary_settings": check_resistance_continuity_and_diode_are_ordinary_settings,
    "entering_current_on_a_declared_10a_jack_is_ordinary_then_probed": check_entering_current_on_a_declared_10a_jack_is_ordinary_then_probed,
    "a_confirmed_ma_probe_records_a_mismatch_and_an_inconclusive_one_doesnt": check_a_confirmed_ma_probe_records_a_mismatch_and_an_inconclusive_one_doesnt,
    "leaving_current_needs_a_confirmed_10a_probe_or_the_prompt": check_leaving_current_needs_a_confirmed_10a_probe_or_the_prompt,
    "the_current_path_tool_checks_its_arguments_and_commits_before_sending": check_the_current_path_tool_checks_its_arguments_and_commits_before_sending,
    "the_current_path_tool_refuses_an_untouched_path_naming_configure": check_the_current_path_tool_refuses_an_untouched_path_naming_configure,
    "configure_reports_before_and_after_read_back": check_configure_reports_before_and_after_read_back,
    "an_unread_secondary_refuses_the_unmarked_route_and_names_the_way": check_an_unread_secondary_refuses_the_unmarked_route_and_names_the_way,
}


# Those that need no serial line, for a family on USBTMC.
USBTMC_CHECKS = (
    "identity",
    "refuses_limits_and_unknown_jacks",
    "model_outside_table_refused",
    "a_takeover_while_held_sends_no_setter",
    "a_panel_change_while_not_held_is_reported_not_a_takeover",
)

# And for one behind a network adapter.
NETWORK_CHECKS = tuple(c for c in USBTMC_CHECKS if "jacks" not in c)


async def run_conformance(
    family: type[MeterDriver],
    make_sim: MakeSim,
    *,
    tmp_path: Path,
    panel: Panel,
    only: str | None = None,
) -> None:
    """Run the class's checks (``CHECKS``), or only the one named, against
    ``family`` on the meters ``make_sim`` builds, whose panel ``panel`` drives.
    Each check's state stays under ``tmp_path``."""
    names = [only] if only is not None else list(CHECKS)
    for name in names:
        await CHECKS[name](family, make_sim, tmp_path, panel=panel)
