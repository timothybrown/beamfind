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
  recovery sends the clear, then ``*IDN?``, never the lost command again. Both
  answered: the meter stays OK and the error says the panel may be in a menu (a
  takeover while held). With the menu still open: the meter is absent, and the
  reason names the menu, the power switch and the RS-232 settings.
- ``the_meter_is_never_quarantined_or_wedged``: a meter switched off, a reply with
  no prompt and a bad ``*ESR?`` reply leave it OK or absent, never quarantined or
  wedged; nothing it does keeps a restart waiting, and once back the next call
  opens it again.

What it assumes, each the family's to meet or the suite's to widen when a family
can't: the family is serial, its framing ends each line with a prompt, and
``*IDN?``'s reply names the maker and model a row lists; its catalog names the
event status query ``common.esr`` and the remote and local commands ``remote`` and
``local``.
"""

import asyncio
import contextlib
import itertools
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock, make_unit_config

from beamfind import app as app_module
from beamfind.app import App
from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import parse
from beamfind.command_tools import _query_sequence, _set_sequence
from beamfind.config import BenchConfig, ConfigError, UnitConfig
from beamfind.instruments.base import ToolError
from beamfind.journal import Journal
from beamfind.meter.driver import MeterDriver
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.base import AmbiguousIO
from beamfind.transports.serial import SerialTransport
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
    switch_off: SimHook
    switch_on: SimHook
    setting: str
    other_setting: str
    query: str


def meter_unit(family: type[MeterDriver], **overrides: Any) -> UnitConfig:
    """A meter unit on ``family``: an FTDI cable, the bench's 9600 8N1 line, the
    lead in the first of the family's current jacks, no limits, and the family's
    wiring keys."""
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
        "current_jack": min(family.current_jacks),
        "limits": {},
        "wiring": dict.fromkeys(sorted(family.wiring_keys or ()), "nothing"),
    } | overrides
    return make_unit_config(**fields)


class MeterRig:
    """A started worker running ``family`` against its simulated meter on a fake
    clock. ``lines`` is every line the meter received, in order."""

    def __init__(
        self,
        family: type[MeterDriver],
        make_sim: MakeSim,
        journal_dir: Path,
        *,
        unit: UnitConfig | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.family = family
        self.unit = unit or meter_unit(family)
        self.settings = family.line_settings_for(self.unit)
        self.sim = make_sim(
            clock=self.clock.monotonic,
            serial=self.unit.instrument_serial,
            line_settings=self.settings,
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

    def _taken_back(self, unit: str, detail: str) -> list[dict]:
        self.hold = "taken_back"
        return []

    def open_transport(self) -> SerialTransport:
        """As the family's own ``open_transport`` builds it: at the unit's line
        settings, with the family's stream test."""
        return SerialTransport(
            lambda: SimSerialPort(
                self.sim,
                self.settings,
                clock=self.clock.monotonic,
                sleep=self.clock.sleep,
            ),
            self.settings,
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
            usb_path="1-8.3",
            stream_line=self.settings.framing.stream_line,
        )

    @property
    def lines(self) -> list[str]:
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

    def since(self, count: int) -> list[str]:
        return self.lines[count:]

    async def stop(self) -> None:
        await self.worker.stop(drain_s=WAIT_S)
        thread = self.worker._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, WAIT_S)
            assert not thread.is_alive()


_rigs = itertools.count()


@asynccontextmanager
async def meter_rig(
    family: type[MeterDriver],
    make_sim: MakeSim,
    tmp_path: Path,
    *,
    initialize: bool = True,
    unit: UnitConfig | None = None,
):
    """A started ``MeterRig``, initialized unless told not to, stopped at the end."""
    journal_dir = tmp_path / f"rig-{next(_rigs)}"
    journal_dir.mkdir()
    rig = MeterRig(family, make_sim, journal_dir, unit=unit)
    rig.worker.start()
    try:
        if initialize:
            await rig.initialize()
        yield rig
    finally:
        await rig.stop()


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
        },
    )
    async with meter_rig(narrow, make_sim, tmp_path, initialize=False) as rig:
        rig.worker.initialize()
        # The refusal is checked below, on the worker's state.
        with contextlib.suppress(Exception):
            await rig.settle()
        assert rig.health is not Health.OK
        assert rig.worker.state.identity is None
        reason = rig.worker.state.health_reason or ""
        assert repr(answered.idn_model) in reason, reason
        # Nothing but the identity query was ever sent: no setter, no other query.
        assert rig.lines and set(rig.lines) == {"*IDN?"}, rig.lines


# --- The session ----------------------------------------------------------------------


def _setters(rig: MeterRig, lines: list[str]) -> list[str]:
    """The lines that aren't queries, nor the local command (which only gives the
    panel back)."""
    local = rig.wire("local")
    return [line for line in lines if not line.endswith("?") and line != local]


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
        assert rig.worker.state.remote == "local"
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
    # One line dropped, the menu closed by the time recovery runs: OK, with the
    # menu advice, and while held a takeover.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        rig.hold = "held"
        await rig.set(panel.setting)
        await rig.query(panel.query)
        start = len(rig.sim.log)
        panel.drop_line(rig.sim)
        with pytest.raises(AmbiguousIO) as caught:
            await rig.query(panel.query)
        notes = " ".join(getattr(caught.value, "__notes__", ()))
        assert "may be in a menu" in notes and "close it" in notes, notes
        # The lost line, then the clear, then *IDN?: the lost one isn't sent again
        # (what follows is the worker's hand-back, after the takeover).
        traffic = [
            e.detail.get("text", "<clear>")
            for e in rig.sim.log[start:]
            if e.kind in ("clear", "line")
        ]
        assert traffic[:3] == [caught.value.command, "<clear>", rig.wire("common.idn")]
        assert rig.health is Health.OK
        assert rig.worker.takeovers() == 1
    # The menu still open: Ctrl-C answers, *IDN? doesn't, and the meter is absent.
    async with meter_rig(family, make_sim, tmp_path) as rig:
        panel.open_menu(rig.sim)
        with pytest.raises(AmbiguousIO):
            await rig.query(panel.query)
        assert rig.health is Health.ABSENT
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
}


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
