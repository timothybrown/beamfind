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

What it assumes, each the family's to meet or the suite's to widen when a family
can't: the family is serial, its framing ends each line with a prompt, and
``*IDN?``'s reply names the maker and model a row lists.
"""

import asyncio
import contextlib
import itertools
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock, make_unit_config

from beamfind import app as app_module
from beamfind.app import App
from beamfind.catalog.model import load_catalog
from beamfind.config import BenchConfig, ConfigError, UnitConfig
from beamfind.journal import Journal
from beamfind.meter.driver import MeterDriver
from beamfind.sim.serial_port import SimSerialPort
from beamfind.transports.serial import SerialTransport
from beamfind.workers import Authority, Health, InstrumentWorker, Priority

SERIAL = "1234567"  # a meter's placeholder serial (CLAUDE.md)
READER = Authority("token-a", "session A", "none")
WAIT_S = 5.0  # real seconds to wait for the worker's thread at teardown

type MakeSim = Callable[..., Any]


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
        )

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


CHECKS: dict[str, Callable[..., Awaitable[None]]] = {
    "identity": check_identity,
    "refuses_limits_and_unknown_jacks": check_refuses_limits_and_unknown_jacks,
    "model_outside_table_refused": check_model_outside_table_refused,
}


async def run_conformance(
    family: type[MeterDriver],
    make_sim: MakeSim,
    *,
    tmp_path: Path,
    only: str | None = None,
) -> None:
    """Run the class's checks (``CHECKS``), or only the one named, against
    ``family`` on the meters ``make_sim`` builds. Each check's state stays under
    ``tmp_path``."""
    if only is not None:
        await CHECKS[only](family, make_sim, tmp_path)
        return
    for name in list(CHECKS):
        await CHECKS[name](family, make_sim, tmp_path)
