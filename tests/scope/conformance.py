"""The scope class's conformance suite (design 13), written once for every family.

``run_conformance(family, make_sim, tmp_path=..., only=..., channel_off=...,
error_read=..., learn_add=...)`` runs
the class's contract against ``family`` driving its own simulator, as the server
runs it: a real ``InstrumentWorker`` over a ``UsbtmcTransport`` reading blind,
around a ``SimKernelPort`` and the family's simulated device, all on one fake
clock. A family's test module runs each check as its own test::

    @pytest.mark.parametrize("check", CHECKS)
    async def test_conformance(check, tmp_path):
        await run_conformance(
            MyFamily,
            make_sim,
            tmp_path=tmp_path,
            only=check,
            channel_off=off,
            error_read=("*ESR?", "ALLEv?"),
            learn_add=add,
        )

``make_sim(clock=..., serial=...)`` builds the family's simulated device on that
clock, answering ``*IDN?`` with that serial; the family's ``on_connect`` sets it
up as each connection opens.
``channel_off(device, ch)`` turns a channel off at that device's front panel.
``error_read`` is the family's error read as its error model sends it (the
messages of ``collect_errors``, which the worker sends after every call's hook):
a call's whole traffic is checked against the hook's own messages and exactly
these. ``learn_add(text, unit)`` is the family's setup text ``text`` with one more
message unit, ``unit``, added where the family's learn string takes one. Run
without ``only``, a check that skips ends only itself.

What it checks, from the hooks' contracts (``beamfind.scope.driver``):

- ``identity``: the simulated scope identifies as one of the family's rows.
- ``refuses_limits_in_the_bench_file``: a unit whose bench file entry gives a
  supply's limits is refused (a ConfigError naming them) by the family and by an
  App built with it: a scope has no outputs for them to bound. One without is
  taken.
- ``setters_return_the_readback``: each setter writes the fields given, one write
  each and nothing else, and returns what the getter reads afterwards (the scope
  rounds). An edge setting goes with the type set to edge, since the scope may
  have been left on another type; where it was, the fields not given may read
  differently under edge, and only the fields given are checked.
- ``plain_hooks_answer``: ``read_errors``, ``panel_release`` and
  ``acquisition_counter``, which take only the context, answer and raise nothing.
- ``learn_check_refuses_unknown_headers_and_queries``: the family's own setup text
  passes ``learn_check``; with a header added that no family defines
  (``UNKNOWN_HEADER``), and separately with a query added (``channel_on``'s own,
  and ``*IDN?``), it is refused, and the refusal names what was added; and the
  class's restore of either refuses with nothing sent to the instrument.
- ``writing_hooks_save_first``: each hook that writes the scope's settings keeps
  the setup first (the class's ``before_write``): in a new lease epoch, the
  setup read (``setup_text``'s messages) comes before the hook's first write and
  the store keeps one setup more; in the same epoch it isn't read again.
- ``arm_single_then_running_turns_false``: a Single, forced once the trigger is
  ready where the family needs that, ends: ``running`` turns False, the counter
  (if any) counts it, and ``trigger_state`` reads only ``TriggerState`` values.
- ``run_and_stop_take_effect``: after ``run`` the scope reads as running, until
  stopped; after ``stop`` it reads as stopped; ``run`` and ``arm_single`` set
  ``stop_after``.
- ``poll_hooks_send_one_query``: ``running``, ``trigger_state`` and
  ``acquisition_counter`` send one query a call and wait for nothing (the worker
  owns retrying).
- ``readbacks_never_invent_values``: with every reply but ``*IDN?`` garbled, each
  read-back is "not read" (None, ``"unknown"``), ``channel_on`` refuses with a
  ToolError (never False: unknown is never off), ``probe_ratio_settable`` says
  no, and the polls still send one query and return at once, without waiting.
- ``probe_ratio_refused_when_not_settable``: with only the probe type unreadable
  (the replies to ``probe_ratio_settable``'s own messages garbled), the ratio
  reads as not settable, and ``require_probe_ratio`` and a ``channel_set`` giving
  a ratio both refuse with a ToolError having written nothing: the call's traffic
  is queries only, and the channel reads afterwards as it did before.
- ``waveform_read_preconditions``: an off channel is refused (a ToolError) after
  its on-check alone, nothing else sent; every channel-taking hook
  (``CHANNEL_HOOKS``) refuses a channel the model lacks with a ToolError naming
  it, nothing sent; and, on a model of the family's with fewer channels than its
  catalog can name (identified as that row's), so do those hooks and every direct
  command naming such a channel, by an infix or an argument (``before_query`` for
  a query, ``direct_snapshot`` for a set, or ``check_parsed`` before either),
  while the same command naming the model's own last channel is taken. With the
  channel on and a record taken, a width of 3 is refused (a ToolError, or
  ValueError), the unit stays healthy (no query went unanswered), and the next
  read works; and a channel turned off at the panel between any two messages of a
  read (one exchange ended, the next not yet sent), except just after an
  on-check, leaves no query unanswered: the check before the next query about
  its record refuses the read (cleanup after the last such query may end well).
- ``waveform_read_and_to_waveform``: a record of a channel that is on transfers at
  either width and calibrates: one code for each ``width`` bytes sent, codes of
  ``width`` bytes, a positive step, finite volts, and the same volts at either width to within one 1-byte
  level; and a known block, whose codes a wrong byte order or sign would change,
  decodes exactly at either width, whatever the record held. The transfer
  carries the whole record, at either width: as many codes as the timebase's
  actual record length, and again, at width 1, after the record length is set to
  another of the row's.
- ``waveform_read_is_marked_busy``: at either width, the read sets the unit's busy
  marker once, naming the channel, and clears it; inside it are the last
  on-check and the transfer (the one message whose reply carries the record) and
  nothing else, and it still stands, on the fake clock, when the transfer has
  ended at the simulator's pace. How long a family's marker must last on the
  bench is the family's, pinned in its own tests.
- ``to_waveform_marks_rails_and_sentinels_invalid``: in Sample and in Average, at
  either width, a code at the rails the family states for the record
  (``provenance["rails"]``, or the signed type's own where it states none) or at
  a sentinel code it states (``sentinel_codes``) is never valid, and the code
  just inside each rail, in the format's steps, is valid unless it is a sentinel;
  the values are the family's, pinned in its own tests. And a sentinel in the preamble never
  decodes as a plain number (a ToolError, or no calibration number at the
  sentinel's size).
- ``outputs_inventory``: the scope's own outputs, described, with no I/O.

An ``UncountedScope`` has no counter, no Single, no saved setups and no averages, and
reads only what's on the screen, in one width (``bytes_a_point``). A check that needs one of the first three is
skipped there, naming what's missing (``_needs_a_counter``). In the others the type has a
branch of its own, which asks for what it does in their place: a refusal of averages, the
scope's own status word, and 1200 points where a family can't give the whole record.

These three run only on a family with digital lines (``digital_channels``):

- ``digital_capture_returns_the_lines``: with two lines driven differently, one in
  each half of the word, a capture (``capture_new``) stores each line's levels as
  driven, at the samples where it was driven, and no other line changes. The transfer is marked busy as a channel's
  is: once, around the last on-checks and the transfer and nothing else.
- ``off_line_is_never_transferred``: a line that is off is refused (a ToolError)
  after its on-check alone, with nothing else asked. One turned off at the panel
  between any two messages of a read, except just after an on-check, gets the read
  refused, with no query unanswered and no record sent.
- ``change_list_matches_the_samples``: the change list a capture stores has the
  edges driven on the lines asked for, at their times, as its samples do, and
  leaves out a line that wasn't asked for.

The suite reads what it can from the family's own declarations: its rows,
capabilities and flags, the preamble its transfer read and the provenance its
waveform records. What it still assumes, each the family's to meet or the suite's
to widen when a family can't:

- Messages are SCPI text: one with ``?`` is a query, one without a write. The
  setter, poll and refusal counts count so.
- Channels are named ``CH1`` to ``CHn``, n the row's ``analog_channels``, and
  ``CH<n+1>`` is one the model lacks.
- ``make_sim`` answers ``*IDN?`` with the serial given, and the family's
  ``on_connect`` sets it up on each connection. ``channel_off`` turns a channel off at once, so the
  next message finds it off. A query about an off channel's record may go
  unanswered, so a hang (the unit's health) shows a missing check.
- The read's on-checks are the very messages ``channel_on`` sends: the SELECT
  sweep knows them by their text, and an off channel's read sends them alone.
- The probe type is read by the very messages ``probe_ratio_settable`` sends.
- A record comes in one reply, the only one of a read as long as its codes.
- ``*IDN?``'s reply is the four fields maker, model, serial and firmware, and the
  family identifies a model by its maker and model; channels in the catalog are
  named by a ``CH{x}`` infix or an argument whose values are ``CH<n>``.
- A setup text is SCPI message units, and the family's learn string takes one
  more, a header with a value or a query, wherever ``learn_add`` puts it.
- A record is had by ``channel_set(enabled=True)``, then ``arm_single``, forced
  once ``trigger_state`` reads ``ready``, ending within 30 s of the fake clock.
- The setters: a channel takes 0.1234 V/div to within 2 % and coupling ``ac``; the
  timebase takes 1 ms/div (to 1 part in 10^6) and the row's first record length;
  the trigger takes type ``edge`` with mode ``normal`` and slope ``falling``; the
  acquisition takes ``average`` with the first of ``average_counts``, and also
  ``sample``. Each field given is one write. Where the trigger was already on
  edge, the fields not given read the same afterwards.
- ``run`` leaves ``stop_after`` at ``runstop``, ``arm_single`` at ``sequence``.
- Digital lines are ``D0`` to ``D15``. Their simulated device takes
  ``set_digital_signal(line, steps)``, (sample, volts) changes counted from the
  trigger being ready, and ``channel_off`` turns a line off too. An edge trigger
  takes a line as its source, and 3.3 V reads high at the thresholds the device
  starts with. The family has ``line_on``, whose message is the read's on-check.
  With the delay on at 0 s a record is ten divisions with its trigger halfway.
- ``?GARBLED?`` is a reply no read-back takes for a value. While replies are
  garbled, only the hook's own are (``garbled``): ``*IDN?`` and the worker's own
  messages around the hook, its error read included, are left alone.
- The driver waits only through the ``sleep`` it is given, so the polls' waits
  are counted there.
- A transfer is 1 or 2 bytes a code, and one acquisition read at either width
  gives the same volts to within one 1-byte level.
- The transfer's format is in ``RawWaveform.preamble`` under the WFMOutpre names
  (IEEE 488.2 style): ``BN_FMT`` (``RI``, signed, the only one the suite writes;
  absent is read as ``RI``) and ``BYT_OR`` (``MSB`` or ``LSB``; absent is read
  as ``MSB``). How many high bits a code carries is ``provenance["bits"]``
  (absent: all of the width's), so codes written into a record keep the rest
  zero.
- The rails are ``provenance["rails"]`` (absent: the signed type's own, as the
  summary takes them) and sentinel codes ``provenance["sentinel_codes"]`` or the
  same key in ``provenance["settings"]``. The code one step of the format inside
  each rail is a reading unless it is a sentinel. A stated sentinel the record's
  format can't carry (its low bits set where the format keeps them zero) is
  skipped there, as a record of that format can't hold it.
- A preamble field whose text parses as a number is one a sentinel value
  (``capabilities.sentinels``) can arrive in.
- The class's words, which every family maps its own spellings to: coupling
  ``ac``, ``dc``, ``gnd``; trigger mode ``auto``, ``normal``; slope ``rising``,
  ``falling``; acquisition mode ``sample``, ``average``; trigger source a
  channel's name or ``line``.
"""

import asyncio
import dataclasses
import itertools
import math
import re
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import astuple
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import numpy as np
import pytest
from conftest import FakeClock, make_unit_config

from beamfind import app as app_module
from beamfind.app import App
from beamfind.catalog.model import ArgType, Argument, Catalog, Entry, Form, load_catalog
from beamfind.catalog.scpi import ParsedCommand, parse, render
from beamfind.config import BenchConfig, ConfigError, UnitConfig
from beamfind.instruments.base import DriverServices, ToolError
from beamfind.journal import Journal
from beamfind.scope.capture import CaptureIn, CaptureOut, capture_new
from beamfind.scope.captures import CaptureStore
from beamfind.scope.counting import SetupRestoreArgs
from beamfind.scope.driver import DigitalScope, ScopeModelRow
from beamfind.scope.types import (
    TRIGGER_STATES,
    AcquisitionChange,
    AcquisitionSettings,
    ChannelChange,
    ChannelSettings,
    RawWaveform,
    Timebase,
    TimebaseChange,
    TriggerChange,
    TriggerSettings,
)
from beamfind.scope.uncounted import ChannelDetails, ScopeDetails, UncountedScope
from beamfind.scope.waveform import Waveform
from beamfind.sim.kernel import SimDevice, SimKernelPort
from beamfind.transports.usbtmc import UsbtmcTransport
from beamfind.workers import Authority, Health, InstrumentWorker, Priority

SERIAL = "C000000"  # a scope's placeholder serial (CLAUDE.md)
READER = Authority("token-a", "session A", "none")
WAIT_S = 5.0  # real seconds to wait for the worker's thread at teardown
GARBLED = b"?GARBLED?\n"
# A header no family defines, for the learn-string check.
UNKNOWN_HEADER = ":BEAMFIND:NOTAHEADER"
# The hooks that take a channel, with the rest of their arguments.
CHANNEL_HOOKS: tuple[tuple[str, tuple, dict[str, Any]], ...] = (
    ("channel_get", (), {}),
    ("channel_set", (ChannelChange(enabled=True),), {}),
    ("channel_on", (), {}),
    ("probe_ratio_settable", (), {}),
    ("require_probe_ratio", (), {}),
    ("waveform_read", (), {"width": 1}),
)
_CHANNEL_VALUE = re.compile(r"CH([0-9]+)", re.IGNORECASE)

type MakeSim = Callable[..., SimDevice]
type ChannelOff = Callable[[SimDevice, str], None]
type LearnAdd = Callable[[str, str], str]


class DeviceTap:
    """Stands between ``SimKernelPort`` and a simulated device, passing everything
    through, and lets a test see and change the traffic at the device:

    - ``received``: each message the port delivered, as text without its LF;
    - ``replied``: beside it, how many bytes of reply to each were served;
    - ``drop(text)``: True drops the message before the device sees it (a write the
      scope never took);
    - ``before(text)``: runs as the message arrives, before the device handles it,
      so after the exchange before it has ended (a panel press between messages);
    - ``after(text)``: runs once the device has handled the message, which for a
      query may be before its reply is read (a panel press timed against the
      traffic);
    - ``rewrite(text)``: a function to apply to the whole reply to that message, or
      None to pass it on as it comes. A rewritten reply is collected whole from the
      device first, at the device's own pace, then served in reads of the size each
      asks for.

    A tap wraps the device, never the port: a scope unit accepts only a plain
    ``SimKernelPort``."""

    def __init__(self, device: SimDevice) -> None:
        self.device = device
        self.received: list[str] = []
        self.replied: list[int] = []
        self.drop: Callable[[str], bool] | None = None
        self.before: Callable[[str], None] | None = None
        self.after: Callable[[str], None] | None = None
        self.rewrite: Callable[[str], Callable[[bytes], bytes] | None] | None = None
        self._transform: Callable[[bytes], bytes] | None = None
        self._buffer = bytearray()
        self._out: bytes | None = None
        self._size = 1 << 16

    # The device's state, passed through both ways.

    @property
    def gone(self) -> bool:
        return self.device.gone

    @gone.setter
    def gone(self, value: bool) -> None:
        self.device.gone = value

    @property
    def stalled(self) -> bool:
        return self.device.stalled

    @stalled.setter
    def stalled(self, value: bool) -> None:
        self.device.stalled = value

    @property
    def connection(self) -> int:
        return self.device.connection

    def __getattr__(self, name: str) -> Any:
        # The device's optional hooks (bulk_out_fault, on_stale_discarded) and its
        # own attributes, as the port and the tests look for them.
        return getattr(self.device, name)

    def handle(self, message: bytes) -> None:
        text = message.decode("latin-1").removesuffix("\n")
        self.received.append(text)
        self.replied.append(0)
        if self.before is not None:
            self.before(text)
        self._transform = None if self.rewrite is None else self.rewrite(text)
        self._buffer.clear()
        self._out = None
        if self.drop is not None and self.drop(text):
            self._transform = None
            return
        self.device.handle(message)
        if self.after is not None:
            self.after(text)

    def on_read_request(self, size: int) -> None:
        self._size = size
        requested = getattr(self.device, "on_read_request", None)
        if requested is not None:
            requested(size)

    def next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        chunk = self._next_transfer(max_len)
        if chunk is not None and self.replied:
            self.replied[-1] += len(chunk[0])
        return chunk

    def _next_transfer(self, max_len: int) -> tuple[bytes, bool] | None:
        if self._transform is None:
            return self.device.next_transfer(max_len)
        if self._out is None and not self._collect():
            return None
        assert self._out is not None
        data, self._out = self._out[:max_len], self._out[max_len:]
        if self._out:
            return data, False
        self._transform = self._out = None
        return data, True

    def reply_pending(self) -> bool:
        if self._transform is None or self._out is not None:
            return self.device.reply_pending()
        return not self._collect() and self.device.reply_pending()

    def on_unanswered_read(self) -> None:
        self.device.on_unanswered_read()

    def clear(self) -> None:
        self.device.clear()

    def stb(self) -> int:
        return self.device.stb()

    def _collect(self) -> bool:
        """Take what the device has ready of the reply being rewritten; once it has
        come whole, rewrite it. Whether it is ready to serve."""
        assert self._transform is not None
        while (chunk := self.device.next_transfer(self._size)) is not None:
            data, eom = chunk
            self._buffer += data
            if eom:
                self._out = self._transform(bytes(self._buffer))
                return True
        return False


class ScopeRig:
    """A started worker running ``family`` against its simulated device (behind a
    ``DeviceTap``) on a fake clock. Hooks run inside sequences (``run``, ``call``);
    ``received`` is every message the device was sent.

    The driver has its services (``DriverServices``), with fakes but for the
    worker's background schedule: its state directory is under the rig's
    folder, and ``epoch`` is the unit's lease epoch as ``lease_epoch`` gives it
    (0, no lease, unless a test sets it; ``before_write`` saves when it
    changes)."""

    def __init__(
        self,
        family: type[DigitalScope],
        make_sim: MakeSim,
        journal_dir: Path,
        *,
        unit: UnitConfig | None = None,
        sim_options: dict[str, Any] | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.family = family
        self.unit = unit or scope_unit(family)
        self.sim = make_sim(
            clock=self.clock.monotonic,
            serial=self.unit.instrument_serial,
            **(sim_options or {}),
        )
        self.tap = DeviceTap(self.sim)
        # What the last ``call``'s hook sent, and everything the device took
        # during that call, the worker's own messages included (``call``).
        self.sent: list[str] = []
        self.traffic: list[str] = []
        # Whether a hook of ``call`` or ``counted`` is running (``garbled``).
        self.in_hook = False
        # Every wait the driver makes through its own sleep, in seconds.
        self.driver_sleeps: list[float] = []
        self.driver = family(self.unit, sleep=self._driver_sleep)
        self.catalog = load_catalog(family.catalog_path())
        self.journal = Journal(journal_dir)
        self.state_dir = journal_dir / "state"
        self.epoch = 0
        # The lease epoch whose setup was last kept, as the lease manager marks it
        # (``mark_setup_kept``): 0 for none.
        self.kept = 0
        self.setup_id: str | None = None
        # What the class's sequence wrapper (``in_sequence``) sends before a hook:
        # HEADer OFF, rendered from the family's catalog, where replies carry
        # headers.
        self.sequence_start: list[str] = (
            [render(self.catalog.entry("header").set, {"state": "OFF"})]
            if family.capabilities.header_mode == "off_command"
            else []
        )
        self.worker = InstrumentWorker(
            self.unit,
            self.driver,
            self.open_transport,
            self.catalog,
            self.journal,
            admit=lambda authority, unit, *, label: None,
            authorize=lambda *args, **kwargs: None,
            finished=lambda authority, unit, wrote, *, label, stimulus_wall: None,
            on_generation=lambda unit, generation: None,
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
            kernel_log=lambda usb_path, since: [],  # never the real journalctl
            wall=self.clock.wall,
        )
        self.driver.attach(
            DriverServices(
                wall=self.clock.wall,
                state_dir=self.state_dir,
                holds_lease=lambda unit, session: True,
                lease_epoch=lambda unit: self.epoch,
                taken_back=lambda unit: False,
                setup_kept=lambda unit: self.kept,
                mark_setup_kept=self._mark_setup_kept,
                stimulus_snapshot=lambda session, unit, since_wall: ([], []),
                schedule_background=self.worker.schedule_background,
            )
        )

    def _mark_setup_kept(self, unit: str, epoch: int, setup_id: str) -> None:
        self.kept = epoch
        self.setup_id = setup_id

    def _driver_sleep(self, seconds: float) -> None:
        self.driver_sleeps.append(seconds)
        self.clock.sleep(seconds)

    def open_transport(self) -> UsbtmcTransport:
        return UsbtmcTransport(
            lambda: SimKernelPort(
                self.tap, self.clock.monotonic, sleep=self.clock.sleep
            ),
            self.family.stb_mode,
            usb_path="1-8.1",
            clock=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    @property
    def received(self) -> list[str]:
        return self.tap.received

    @property
    def health(self) -> Health:
        return self.worker.state.health

    @property
    def row(self):
        identity = self.worker.state.identity
        assert identity is not None, "the unit hasn't been identified"
        return identity.row

    async def initialize(self) -> None:
        """Start-up (open, identify, on_connect, snapshot), and wait for it."""
        self.worker.initialize()
        await self.settle()

    async def settle(self) -> None:
        await self.run(lambda ctx: None, writes=False, priority=Priority.JOB)

    async def run[T](
        self,
        fn: Callable[[Any], T],
        *,
        writes: bool = True,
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

    async def in_sequence[T](
        self, fn: Callable[[Any], T], *, writes: bool = True, **options: Any
    ) -> T:
        """``fn`` in a sequence of its own, inside the class's sequence wrapper
        (``DigitalScope.in_sequence``), as every scope tool runs: HEADer OFF first
        (``sequence_start``), the body framed as a write sequence when
        ``writes``. ``options`` go to ``run``."""
        return await self.run(
            lambda ctx: self.driver.in_sequence(ctx, fn, writes=writes),
            writes=writes,
            **options,
        )

    async def call(self, hook: str, *args: Any, **kwargs: Any) -> Any:
        """``hook`` on the driver, in a sequence of its own inside the class's
        sequence wrapper (``in_sequence``). ``sent`` is then the messages the hook
        sent, whether it returned or raised: the worker's own before and after it
        (opening, identity, on_connect and the error read at the item's end) and
        the wrapper's (``sequence_start``) don't count. ``traffic`` is every
        message of the call, those included."""

        def sequence(ctx) -> Any:
            mark = len(self.received)
            self.in_hook = True
            try:
                return getattr(self.driver, hook)(ctx, *args, **kwargs)
            finally:
                self.in_hook = False
                self.sent = self.received[mark:]

        self.sent = []
        start = len(self.received)
        try:
            return await self.in_sequence(sequence)
        finally:
            self.traffic = self.received[start:]

    async def counted(self, hook: str, *args: Any) -> tuple[Any, list[str]]:
        """``hook``'s result and the messages it sent, counted inside its sequence
        (the worker's own reads before and after it don't count)."""

        def sequence(ctx) -> tuple[Any, list[str]]:
            mark = len(self.received)
            self.in_hook = True
            try:
                value = getattr(self.driver, hook)(ctx, *args)
            finally:
                self.in_hook = False
            return value, self.received[mark:]

        return await self.in_sequence(sequence)

    async def writes(self, hook: str, *args: Any) -> tuple[Any, list[str]]:
        """``hook``'s result and the writes it sent: its messages that aren't
        queries (SCPI: no ``?``)."""
        value, sent = await self.counted(hook, *args)
        return value, [message for message in sent if "?" not in message]

    async def stop(self) -> None:
        await self.worker.stop(drain_s=WAIT_S)
        thread = self.worker._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, WAIT_S)
            assert not thread.is_alive()


def scope_unit(family: type[DigitalScope], **overrides: Any) -> UnitConfig:
    """A scope unit on ``family``: no limits or wiring (a scope has no outputs). The
    user has accepted a model from its manual."""
    fields = {
        "name": "scope",
        "driver": family.model,
        "usb_serial": SERIAL,
        "instrument_serial": SERIAL,
        "limits": {},
        "wiring": {},
        "unconfirmed": any(row.from_manual for row in family.models),
    } | overrides
    return make_unit_config(**fields)


_rigs = itertools.count()


@asynccontextmanager
async def scope_rig(
    family: type[DigitalScope],
    make_sim: MakeSim,
    tmp_path: Path,
    *,
    initialize: bool = True,
    unit: UnitConfig | None = None,
    **sim_options: Any,
):
    """A started ``ScopeRig``, initialized unless told not to, stopped at the end."""
    journal_dir = tmp_path / f"rig-{next(_rigs)}"
    journal_dir.mkdir()
    rig = ScopeRig(family, make_sim, journal_dir, unit=unit, sim_options=sim_options)
    rig.worker.start()
    try:
        if initialize:
            await rig.initialize()
        yield rig
    finally:
        await rig.stop()


@contextmanager
def garbled(rig: ScopeRig, only: Collection[str] | None = None) -> Iterator[None]:
    """Every reply to a hook's own message (``call``, ``counted``) but ``*IDN?``'s,
    or only to those of its messages in ``only``, reads as nonsense while it
    lasts. The worker's own messages around the hook are left alone: its error
    read at the end of the item is the family's, and a reply there it can't parse
    is ambiguous I/O, which isn't what this checks."""

    def rewrite(text: str) -> Callable[[bytes], bytes] | None:
        if not rig.in_hook or text.strip().upper().startswith("*IDN?"):
            return None
        if only is not None and text not in only:
            return None
        return lambda reply: GARBLED

    rig.tap.rewrite = rewrite
    try:
        yield
    finally:
        rig.tap.rewrite = None


def channels(rig: ScopeRig) -> list[str]:
    return [f"CH{n}" for n in range(1, rig.row.analog_channels + 1)]


def _uncounted(family: type[DigitalScope]) -> bool:
    return issubclass(family, UncountedScope)


def _needs_a_counter(family: type[DigitalScope], what: str) -> None:
    if _uncounted(family):
        pytest.skip(f"{family.family_label} is an UncountedScope, with no {what}")


def _widths(family: type[DigitalScope]) -> tuple[int, ...]:
    return (family.bytes_a_point,) if _uncounted(family) else (1, 2)


# --- The checks ----------------------------------------------------------------------


async def check_identity(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        assert rig.health is Health.OK, rig.worker.state.health_reason
        assert rig.row in family.models


async def check_refuses_limits_in_the_bench_file(
    family, make_sim, tmp_path, **_
) -> None:
    # A scope has no outputs: a supply's limits would have nothing to bound.
    limited = scope_unit(family, limits={"CH1": {"volts": 5.0, "amps": 0.1}})
    _refuses_limits(family.__name__, lambda: family(limited))
    # The App builds the unit's driver from the family its loader finds.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            app_module, "load_drivers", lambda drivers_dir: {family.model: family}
        )
        _refuses_limits(
            f"an App on {family.__name__}",
            lambda: App(BenchConfig(units={"scope": limited}, state_dir=tmp_path)),
        )
    family(scope_unit(family))  # no limits: taken


def _refuses_limits(who: str, build: Callable[[], object]) -> None:
    try:
        build()
    except ConfigError as e:
        assert "limits" in str(e), (
            f"{who} refused a scope unit with limits, but didn't say so: {e}"
        )
    else:
        raise AssertionError(
            f"{who} took limits in a scope's bench file entry, which a scope has no"
            " outputs for"
        )


async def check_setters_return_the_readback(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        ch = channels(rig)[0]
        before = await rig.call("channel_get", ch)
        assert isinstance(before, ChannelSettings)
        # An awkward value, which the scope may round: the read-back is what counts.
        # An UncountedScope takes only its steps, and its tool refuses any other.
        scale = 0.2 if _uncounted(family) else 0.1234
        result, writes = await rig.writes(
            "channel_set", ch, ChannelChange(volts_per_div=scale)
        )
        _one_write_a_field(writes, 1)
        after = await rig.call("channel_get", ch)
        assert result == after
        assert after.volts_per_div is not None
        assert math.isclose(after.volts_per_div, scale, rel_tol=0.02)
        unchanged = dataclasses.replace(after, volts_per_div=before.volts_per_div)
        assert unchanged == before, "only the field given is written"

        result, writes = await rig.writes(
            "channel_set", ch, ChannelChange(enabled=True, coupling="ac")
        )
        _one_write_a_field(writes, 2)
        assert result == await rig.call("channel_get", ch)
        assert (result.enabled, result.coupling) == (True, "ac")

        before_tb = await rig.call("timebase_get")
        assert isinstance(before_tb, Timebase)
        # One that chooses its record length itself takes none, and the class refuses it.
        length = rig.row.record_lengths[0]
        if getattr(family, "chooses_its_length", False):
            length = None
        result_tb, writes = await rig.writes(
            "timebase_set",
            TimebaseChange(seconds_per_div=1e-3, record_length_nominal=length),
        )
        _one_write_a_field(writes, 1 if length is None else 2)
        after_tb = await rig.call("timebase_get")
        assert result_tb == after_tb
        assert math.isclose(after_tb.seconds_per_div, 1e-3, rel_tol=1e-6)
        assert after_tb.record_length_nominal == length
        assert after_tb.record_length_actual is not None
        assert (after_tb.delay_s, after_tb.delay_on) == (
            before_tb.delay_s,
            before_tb.delay_on,
        )

        before_tr = await rig.call("trigger_get")
        assert isinstance(before_tr, TriggerSettings)
        # The slope is the edge trigger's, so the type goes with it: the scope may
        # have been left on another type.
        change = TriggerChange(type="edge", mode="normal", slope="falling")
        result_tr, writes = await rig.writes("trigger_set", change)
        _one_write_a_field(writes, 3)
        after_tr = await rig.call("trigger_get")
        assert result_tr == after_tr
        assert (after_tr.type, after_tr.mode, after_tr.slope) == (
            "edge",
            "normal",
            "falling",
        )
        # The fields not given are the type's own: where the type changed, what
        # can be read of them may change too (a field not read before may be read
        # now). Where it was already edge, each field read before is unchanged.
        if before_tr.type == "edge":
            given = {
                f.name
                for f in dataclasses.fields(change)
                if getattr(change, f.name) is not None
            }
            for field in dataclasses.fields(TriggerSettings):
                earlier = getattr(before_tr, field.name)
                if field.name not in given and earlier is not None:
                    assert getattr(after_tr, field.name) == earlier, (
                        f"trigger_set changed {field.name}, which wasn't given"
                    )

        averages = family.capabilities.average_counts[0]
        if _uncounted(family):  # nothing tells how many of an average are done
            with pytest.raises(ToolError, match="averages"):
                await rig.call(
                    "acquisition_set",
                    AcquisitionChange(mode="average", averages=averages),
                )
            assert not [message for message in rig.sent if "?" not in message]
            return
        result_acq, writes = await rig.writes(
            "acquisition_set", AcquisitionChange(mode="average", averages=averages)
        )
        _one_write_a_field(writes, 2)
        after_acq = await rig.call("acquisition_get")
        assert isinstance(after_acq, AcquisitionSettings)
        assert (result_acq.mode, result_acq.averages) == (
            after_acq.mode,
            after_acq.averages,
        )
        assert (after_acq.mode, after_acq.averages) == ("average", averages)


def _one_write_a_field(writes: list[str], fields: int) -> None:
    """A setter writes the fields it was given, one write each, and nothing else,
    even a write that would leave a setting as it was."""
    assert len(writes) == fields, (
        f"{fields} field(s) given, but the setter wrote {writes}"
    )


async def check_plain_hooks_answer(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        counter = () if _uncounted(family) else ("acquisition_counter",)
        for hook in ("read_errors", "panel_release", *counter):
            await rig.counted(hook)  # answers, raising nothing


async def check_setups(family, make_sim, tmp_path, **_) -> None:
    _needs_a_counter(family, "saved setups")
    async with scope_rig(family, make_sim, tmp_path) as rig:
        text = await rig.call("setup_text")
        check = rig.driver.learn_check(text)
        assert check.ok, check.problem


async def check_learn_check_refuses_unknown_headers_and_queries(
    family, make_sim, tmp_path, *, learn_add: LearnAdd, **_
) -> None:
    _needs_a_counter(family, "saved setups")
    async with scope_rig(family, make_sim, tmp_path) as rig:
        text = await rig.call("setup_text")
        check = rig.driver.learn_check(text)
        assert check.ok, f"the family's own setup text is refused: {check.problem}"
        _, on_check = await rig.counted("channel_on", channels(rig)[0])
        queries = [message for message in on_check if "?" in message][:1]
        assert queries, f"channel_on sent no query: {on_check}"
        # Each unit added, and what its refusal must name: the header, or the
        # query's header.
        added = [
            (f"{UNKNOWN_HEADER} 1", UNKNOWN_HEADER),
            *((query, query.partition("?")[0]) for query in [*queries, "*IDN?"]),
        ]
        for unit, name in added:
            changed = learn_add(text, unit)
            assert unit in changed and changed != text, (unit, changed)
            check = rig.driver.learn_check(changed)
            assert not check.ok, (
                f"learn_check took the family's setup with {unit!r} added"
            )
            problem = check.problem or ""
            assert name.lstrip(":").upper() in problem.upper(), (
                f"learn_check refused the setup with {unit!r} added, but its"
                f" refusal doesn't name {name!r}: {problem!r}"
            )
            await _restore_sends_nothing(rig, changed, unit)


async def _restore_sends_nothing(rig: ScopeRig, text: str, unit: str) -> None:
    """The class's restore (``setup_restore``) of ``text``, kept as one of the
    unit's setups, is refused with nothing sent to the instrument."""
    identity = rig.worker.state.identity
    assert identity is not None
    store = rig.driver.setups
    record = store.save(
        text,
        unit=rig.unit.name,
        model=identity.row.idn_model,
        firmware=identity.firmware,
        session_public_id=None,
        reason="asked for",
    )
    kept = len(store.list(rig.unit.name))
    mark = len(rig.received)
    call = SimpleNamespace(
        app=SimpleNamespace(disk_read_limiter=anyio.CapacityLimiter(1))
    )
    try:
        await rig.driver.setup_restore(call, SetupRestoreArgs(setup_id=record.id))
    except ToolError:
        pass
    else:
        raise AssertionError(f"the restore took the setup with {unit!r} added")
    assert rig.received[mark:] == [], (
        f"the restore of the setup with {unit!r} added sent {rig.received[mark:]}"
    )
    assert len(store.list(rig.unit.name)) == kept, "the refused restore kept a setup"


# Each hook that writes the scope's settings, with arguments every family takes.
def _writing_hooks(ch: str) -> list[tuple[str, tuple]]:
    return [
        ("channel_set", (ch, ChannelChange(volts_per_div=0.5))),
        ("timebase_set", (TimebaseChange(seconds_per_div=1e-3),)),
        ("trigger_set", (TriggerChange(mode="normal"),)),
        ("acquisition_set", (AcquisitionChange(mode="sample"),)),
        ("run", ()),
        ("stop", ()),
        ("arm_single", ()),
        ("force_trigger", ()),
    ]


def _find(messages: list[str], run: list[str]) -> int | None:
    """Where ``run`` first comes, whole and in order, in ``messages``."""
    for i in range(len(messages) - len(run) + 1):
        if messages[i : i + len(run)] == run:
            return i
    return None


async def check_writing_hooks_save_first(family, make_sim, tmp_path, **_) -> None:
    _needs_a_counter(family, "saved setups")
    async with scope_rig(family, make_sim, tmp_path) as rig:
        _, reading = await rig.counted("setup_text")
        assert reading, "setup_text sent nothing"
        store = rig.driver.setups
        for hook, args in _writing_hooks(channels(rig)[0]):
            rig.epoch += 1
            kept = len(store.list(rig.unit.name))
            await rig.call(hook, *args)
            sent = rig.sent
            writes = [i for i, message in enumerate(sent) if "?" not in message]
            assert writes, f"{hook} wrote nothing: {sent}"
            at = _find(sent, reading)
            assert at is not None and at + len(reading) <= writes[0], (
                f"{hook} wrote {sent[writes[0]]!r} before keeping the setup: {sent}"
            )
            assert len(store.list(rig.unit.name)) == kept + 1, (
                f"{hook} read the setup but didn't keep it"
            )
            await rig.call(hook, *args)
            assert _find(rig.sent, reading) is None, (
                f"{hook} kept the setup again in the same lease: {rig.sent}"
            )


async def check_screen_image(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        image = await rig.call("screen_image")
        assert image.png


async def check_arm_single_then_running_turns_false(
    family, make_sim, tmp_path, **_
) -> None:
    _needs_a_counter(family, "Single")
    async with scope_rig(family, make_sim, tmp_path) as rig:
        clock = rig.clock

        def single(ctx) -> tuple[list[str], bool | None, int | None]:
            driver = rig.driver
            driver.arm_single(ctx)
            states: list[str] = []
            forced = False
            end = clock.monotonic() + 30.0
            running = driver.running(ctx)
            while running is not False and clock.monotonic() < end:
                state = driver.trigger_state(ctx)
                states.append(state)
                if not forced and state == "ready":
                    driver.force_trigger(ctx)
                    forced = True
                clock.sleep(0.05)
                running = driver.running(ctx)
            counted = None
            end = clock.monotonic() + 5.0
            while clock.monotonic() < end:
                counted = driver.acquisition_counter(ctx)
                if counted:
                    break
                clock.sleep(0.05)
            states.append(driver.trigger_state(ctx))
            return states, running, counted

        states, running, counted = await rig.in_sequence(single)
        assert running is False, "the Single never ended"
        assert set(states) <= set(TRIGGER_STATES), states
        assert counted is not None and counted >= 1


async def check_run_and_stop_take_effect(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        await rig.call("stop")
        assert await rig.call("running") is False, "stopped, but reads as running"
        await rig.call("run")
        assert await rig.call("running") is True, "run, but reads as stopped"
        assert await rig.call("stop_after") == "runstop"
        await rig.call("stop")
        assert await rig.call("running") is False, "stopped, but reads as running"
        if _uncounted(family):
            return  # it has no Single
        await rig.call("arm_single")
        assert await rig.call("stop_after") == "sequence"
        await rig.call("stop")
        assert await rig.call("running") is False, "stopped, but reads as running"


async def check_poll_hooks_send_one_query(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        hooks = ("running", "trigger_state", "acquisition_counter")
        if _uncounted(family):  # its trigger state is never known, and asks nothing
            assert await _poll(rig, "trigger_state") == ("unknown", [], [])
            hooks = ("running", "status_word")
        for hook in hooks:
            value, sent, waits = await _poll(rig, hook)
            assert len(sent) == 1, (hook, sent)
            assert waits == [], f"{hook} waited {waits}"
            assert value is not None and value != "unknown", (hook, value)


async def _poll(rig: ScopeRig, hook: str) -> tuple[Any, list[str], list[float]]:
    """A poll hook's value, the messages it sent and the waits it made."""
    mark = len(rig.driver_sleeps)
    value, sent = await rig.counted(hook)
    return value, sent, rig.driver_sleeps[mark:]


async def check_readbacks_never_invent_values(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        ch = channels(rig)[0]
        with garbled(rig):
            read = await rig.call("channel_get", ch)
            assert isinstance(read, ChannelSettings) and set(astuple(read)) == {None}
            assert await rig.call("timebase_get") == Timebase()
            assert await rig.call("trigger_get") == TriggerSettings()
            assert await rig.call("acquisition_get") == AcquisitionSettings()
            assert await rig.call("stop_after") is None
            assert await rig.call("panel_lock_state") == "unknown"
            # channel_on answers bool, and unknown is never off: it refuses.
            with pytest.raises(ToolError):
                await rig.call("channel_on", ch)
            polls = {
                "running": None,
                "trigger_state": "unknown",
                "acquisition_counter": None,
            }
            if _uncounted(family):
                assert await rig.call("channel_details", ch) == ChannelDetails()
                edge = TriggerSettings(type="edge", source=ch)
                assert await rig.call("scope_details", edge) == ScopeDetails()
                polls = {"running": None, "status_word": None}
            else:
                assert await rig.call("probe_ratio_settable", ch) is False
            for hook, unread in polls.items():
                # One query, and back at once: no retry, no wait (the class's
                # poll_* wrappers treat the unknown as ambiguous I/O).
                value, sent, waits = await _poll(rig, hook)
                assert value == unread, (hook, value)
                assert len(sent) == 1, (hook, sent)
                assert waits == [], f"{hook} waited {waits} on an unknown reply"
        assert rig.health is Health.OK


async def check_probe_ratio_refused_when_not_settable(
    family, make_sim, tmp_path, *, error_read: Sequence[str], **_
) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        ch = channels(rig)[0]
        before = await rig.call("channel_get", ch)
        # A scale the channel isn't at, given with the ratio: a write of it would
        # show in the channel's settings too.
        scale = 0.5 if before.volts_per_div != 0.5 else 1.0
        settable, probe_read = await rig.counted("probe_ratio_settable", ch)
        if _uncounted(family):
            assert settable and not probe_read
            pytest.skip(f"{family.family_label} has no probe that sets its own ratio")
        assert probe_read, "probe_ratio_settable read nothing"
        with garbled(rig, only=probe_read):
            assert await rig.call("probe_ratio_settable", ch) is False, (
                f"{ch}'s probe type couldn't be read, but its ratio reads as settable"
            )
            await _refused_unwritten(rig, error_read, "require_probe_ratio", ch)
            await _refused_unwritten(
                rig,
                error_read,
                "channel_set",
                ch,
                ChannelChange(volts_per_div=scale, probe_ratio=10.0),
            )
        assert await rig.call("channel_get", ch) == before, (
            f"{ch}'s settings changed though the ratio change was refused"
        )
        assert rig.health is Health.OK


async def _refused_unwritten(
    rig: ScopeRig, error_read: Sequence[str], hook: str, *args: Any
) -> None:
    """``hook`` refuses a probe ratio it can't confirm, having written nothing."""
    try:
        await rig.call(hook, *args)
    except ToolError:
        pass
    except Exception as e:  # any other end is the failure
        raise AssertionError(
            f"{hook} ended in {e!r} with the probe type unreadable, not a refusal"
        ) from e
    else:
        raise AssertionError(f"{hook} took a probe ratio with the probe type unread")
    writes = [message for message in rig.sent if "?" not in message]
    assert writes == [], (
        f"{hook} wrote {writes} before refusing a probe ratio it couldn't confirm"
    )
    assert rig.traffic == [*rig.sequence_start, *rig.sent, *error_read], (
        f"the call sent {rig.traffic}, not {rig.sequence_start}, the hook's"
        f" {rig.sent} and then the error read {error_read}"
    )


async def check_waveform_read_preconditions(
    family,
    make_sim,
    tmp_path,
    *,
    channel_off: ChannelOff,
    error_read: Sequence[str],
    **_,
) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        names = channels(rig)
        ch = names[0]
        _, on_check = await rig.counted("channel_on", ch)
        assert on_check, "channel_on sent nothing"
        # A record taken, then the channel off: the record is still there.
        await _a_record(rig, ch)
        await rig.call("channel_set", ch, ChannelChange(enabled=False))
        with pytest.raises(ToolError):
            await rig.call("waveform_read", ch, width=_widths(family)[0])
        assert rig.health is Health.OK
        # Refused on the on-check alone: nothing set up, nothing else asked.
        assert rig.sent == on_check, (
            f"{ch} is off, so the read is refused after its on-check {on_check}"
            f" alone, but it sent {rig.sent}"
        )
        assert rig.traffic == [*rig.sequence_start, *on_check, *error_read], (
            f"the call sent {rig.traffic}, not only {rig.sequence_start}, the"
            f" on-check {on_check} and the error read {error_read}"
        )
        await _check_channels_beyond(rig, error_read)
        # Width 3 with the channel on and a record to read, so nothing else
        # refuses it.
        await _a_record(rig, ch)
        try:
            await rig.call("waveform_read", ch, width=3)
        except ToolError, ValueError:
            pass
        else:
            raise AssertionError(f"width 3 was taken for {ch}, which is on")
        assert rig.health is Health.OK
        assert await rig.call("channel_get", ch) != ChannelSettings()
        await _check_the_channel_going_off(rig, ch, channel_off, error_read)
    await _check_a_smaller_model(family, make_sim, tmp_path, error_read)


async def _check_channels_beyond(rig: ScopeRig, error_read: Sequence[str]) -> None:
    """Each channel-taking hook refuses the channel after the model's last,
    nothing sent."""
    beyond = f"CH{rig.row.analog_channels + 1}"
    for hook, args, kwargs in CHANNEL_HOOKS:
        await _refused_before_io(
            rig, error_read, hook, beyond, rig.call(hook, beyond, *args, **kwargs)
        )


async def _refused_before_io(
    rig: ScopeRig,
    error_read: Sequence[str],
    what: str,
    beyond: str,
    call: Awaitable[Any],
) -> None:
    """``call``, of a hook naming ``beyond``, a channel the model lacks, refuses
    it with a ToolError naming it, having sent nothing."""
    try:
        await call
    except ToolError as e:
        refusal = str(e)
    except Exception as e:  # any other end is the failure
        raise AssertionError(
            f"{what} for {beyond}, which the model lacks, ended in {e!r}, not a refusal"
        ) from e
    else:
        raise AssertionError(f"{what} took {beyond}, which the model lacks")
    assert rig.sent == [], (
        f"{what} sent {rig.sent} for {beyond}: nothing is sent for a channel it lacks"
    )
    # The whole call: nothing but the sequence's start and the family's error
    # read after it.
    assert rig.traffic == [*rig.sequence_start, *error_read], (
        f"the call sent {rig.traffic}, not only {rig.sequence_start} and the"
        f" error read {error_read}"
    )
    assert beyond in refusal, f"{what}'s refusal doesn't name {beyond}: {refusal!r}"


async def _check_a_smaller_model(
    family, make_sim: MakeSim, tmp_path: Path, error_read: Sequence[str]
) -> None:
    """On a model with fewer channels than the catalog can name, identified as
    that row's (``identifies_as``), the channel-taking hooks and every direct
    command naming a channel after its last are refused before any I/O, and the
    same command naming its own last channel is taken. A family whose catalog
    names no channel beyond any of its models has none to refuse here: the
    catalog refuses them."""
    catalog = load_catalog(family.catalog_path())
    forms = _channel_forms(catalog)
    most = max((top for *_, top in forms), default=0)
    smaller = [row for row in family.models if row.analog_channels < most]
    if not smaller:
        return
    row = min(smaller, key=lambda row: row.analog_channels)
    n = row.analog_channels
    async with scope_rig(family, make_sim, tmp_path, initialize=False) as rig:
        rig.tap.rewrite = identifies_as(row)
        await rig.initialize()
        assert rig.health is Health.OK, rig.worker.state.health_reason
        assert rig.row == row
        await _check_channels_beyond(rig, error_read)
        for entry, kind, form, top in forms:
            hook = "before_query" if kind == "query" else "direct_snapshot"
            # Each channel after the model's last that the catalog can name.
            for k in range(n + 1, top + 1):
                lacking = _parsed(catalog, entry, kind, form, k)
                what = f"{hook} of {lacking.text!r}"
                try:
                    rig.driver.check_parsed(lacking)
                except ToolError as e:  # refused before it is queued: no I/O
                    assert f"CH{k}" in str(e), (
                        f"check_parsed's refusal of {lacking.text!r} doesn't name"
                        f" CH{k}: {e}"
                    )
                else:
                    await _refused_before_io(
                        rig, error_read, what, f"CH{k}", rig.call(hook, lacking)
                    )
            if top <= n:
                continue
            own = _parsed(catalog, entry, kind, form, n)
            # The model's own last channel is taken.
            rig.driver.check_parsed(own)
            await rig.call(hook, own)
        assert rig.health is Health.OK


def identifies_as(
    row: ScopeModelRow,
) -> Callable[[str], Callable[[bytes], bytes] | None]:
    """A ``DeviceTap.rewrite`` under which the device answers ``*IDN?`` as
    ``row``'s maker and model, its serial and firmware as they were."""

    def reply(data: bytes) -> bytes:
        fields = data.decode("latin-1").split(",", 3)
        assert len(fields) == 4, f"*IDN? read {data!r}, not four fields"
        return ",".join([row.idn_maker, row.idn_model, *fields[2:]]).encode("latin-1")

    def rewrite(text: str) -> Callable[[bytes], bytes] | None:
        return reply if text.strip().upper() == "*IDN?" else None

    return rewrite


def _channel_forms(catalog: Catalog) -> list[tuple[Entry, str, Form, int]]:
    """Each form a direct command may name a channel in, by a ``CH{x}`` infix or
    an argument whose values are channels, with the last channel it can name:
    every set or query form that is neither refused nor the driver's own."""
    found = []
    for entry in catalog.entries:
        for kind in ("set", "query"):
            form = getattr(entry, kind)
            if form is None or entry.refused or form.refused or form.internal:
                continue
            tops = [
                entry.infixes[name][1]
                for name in entry.infixes
                if f"CH{{{name}}}" in form.wire
            ]
            for arg in form.args:
                tops += [
                    int(m[1])
                    for m in map(_CHANNEL_VALUE.fullmatch, arg.values or [])
                    if m
                ]
            if tops:
                found.append((entry, kind, form, max(tops)))
    return found


def _parsed(
    catalog: Catalog, entry: Entry, kind: str, form: Form, k: int
) -> ParsedCommand:
    """``form`` naming channel ``k`` in each place it names one, with plain values
    for its other arguments, as the direct-command tools parse it."""
    args: dict[str, Any] = {
        name: k for name in entry.infixes if f"CH{{{name}}}" in form.wire
    }
    for arg in form.args:
        if arg.optional:
            continue
        values = [value.upper() for value in arg.values or []]
        args[arg.name] = f"CH{k}" if f"CH{k}" in values else _plain_value(arg)
    assert k in args.values() or f"CH{k}" in args.values(), (
        f"{form.wire} can't name CH{k}: {args}"
    )
    parsed = parse(catalog, render(form, args))
    assert (parsed.entry.id, parsed.kind) == (entry.id, kind), (parsed, entry.id, kind)
    return parsed


def _plain_value(arg: Argument) -> Any:
    """A value ``arg`` takes, for a command whose channel is what's checked."""
    match arg.type:
        case ArgType.NUMBER | ArgType.INT:
            value = 1 if arg.min is None else max(arg.min, 1)
            value = value if arg.max is None else min(arg.max, value)
            return int(value) if arg.type is ArgType.INT else float(value)
        case ArgType.BOOL:
            return True
        case ArgType.STRING:
            return "x"
        case _:
            assert arg.values, arg
            return arg.values[0]


async def _check_the_channel_going_off(
    rig: ScopeRig, ch: str, channel_off: ChannelOff, error_read: Sequence[str]
) -> None:
    """The panel stays live, so the channel can go off at any moment during a
    transfer, and a query about an off channel's record can go unanswered. So the
    family checks the channel (as ``channel_on`` does) again before each such
    query. Between each two messages of a whole read (once one exchange has ended,
    its reply read, and before the next message is sent), the channel goes off at
    the panel, and no query may go unanswered: the unit stays healthy. The read is
    refused with a ToolError where a query about the record was still to come;
    where none was (cleanup after the last one), it may end well. (Off just after
    an on-check is the race no check can close, and off while a reply is still
    coming is the scope's to settle; the class recovers either hang.)"""
    _, on_check = await rig.counted("channel_on", ch)
    await _a_record(rig, ch)
    width = _widths(rig.family)[0]
    await rig.call("waveform_read", ch, width=width)
    sent = rig.sent
    traffic = rig.traffic
    assert traffic == [*rig.sequence_start, *sent, *error_read], (
        f"the call sent {traffic}, not {rig.sequence_start}, the hook's {sent} and"
        f" then the error read {error_read}"
    )
    for k, message in enumerate(sent[:-1]):
        if message in on_check:
            continue
        await _a_record(rig, ch)
        # Where the hook's own messages start, after the sequence's.
        start = len(rig.received) + len(rig.sequence_start)

        def before(text: str, k: int = k, start: int = start) -> None:
            if len(rig.received) - start - 1 == k + 1:
                channel_off(rig.sim, ch)

        rig.tap.before = before
        try:
            await rig.call("waveform_read", ch, width=width)
        except ToolError:
            pass
        except Exception as e:  # any other end is the failure
            raise AssertionError(
                f"{ch} went off after {message!r}; the read ended in {e!r}"
            ) from e
        finally:
            rig.tap.before = None
        assert rig.health is Health.OK, (
            f"{ch} went off after {message!r}, and the next query about its record"
            f" went unanswered: no check of the channel came before it"
            f" ({rig.received[start:]})"
        )


async def _a_record(rig: ScopeRig, ch: str) -> None:
    """``ch`` on, then one Single, forced once ready. An ``UncountedScope`` runs for a
    while and is stopped."""
    await rig.call("channel_set", ch, ChannelChange(enabled=True))
    if _uncounted(rig.family):
        await rig.call("run")
        rig.clock.sleep(1)
        await rig.call("stop")
        assert await rig.call("running") is False
        return

    def single(ctx) -> bool | None:
        driver = rig.driver
        driver.arm_single(ctx)
        end = rig.clock.monotonic() + 30.0
        forced = False
        while (running := driver.running(ctx)) is not False:
            if rig.clock.monotonic() > end:
                return running
            if not forced and driver.trigger_state(ctx) == "ready":
                driver.force_trigger(ctx)
                forced = True
            rig.clock.sleep(0.05)
        return running

    assert await rig.in_sequence(single) is False


async def check_waveform_read_and_to_waveform(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        ch = channels(rig)[0]
        await _a_record(rig, ch)
        read = {}
        raws = []
        for width in _widths(family):
            raw = await rig.call("waveform_read", ch, width=width)
            assert isinstance(raw, RawWaveform)
            assert (raw.channel, raw.width) == (ch, width)
            assert raw.codes
            wf = rig.driver.to_waveform(raw)
            assert isinstance(wf, Waveform)
            assert wf.codes.shape[0] == len(raw.codes) // width
            assert wf.dt > 0
            assert wf.codes.dtype.itemsize == width
            assert np.isfinite(wf.volts()).all()
            read[width] = wf
            raws.append(raw)
            _check_byte_order(rig.driver, raw)
        assert rig.health is Health.OK
        if _uncounted(family) and family.most_points is None:
            # The screen's points, whatever the record has: 100 a division.
            points = 100 * family.capabilities.record_divisions
            assert [len(raw.codes) for raw in raws] == [points * family.bytes_a_point]
            return
        timebase = await rig.call("timebase_get")
        for raw in raws:
            _check_the_whole_record(raw, timebase)
        if _uncounted(family):
            return  # it has one width
        # The same record at either width: the same volts, to within one level of
        # the 1-byte codes (a 2-byte decode in the wrong byte order is far off).
        one, two = read[1], read[2]
        assert one.codes.shape == two.codes.shape
        valid = one.valid & two.valid
        gap = np.abs(one.volts() - two.volts())[valid]
        assert gap.size and gap.max() <= abs(one.y_mult), (
            f"the 2-byte record's volts differ from the 1-byte one's by up to"
            f" {gap.max()} V; one 1-byte level is {abs(one.y_mult)} V"
        )
        # Another record length, so a transfer range left from the last read
        # can't pass for the whole record.
        lengths = rig.row.record_lengths
        other = [n for n in lengths if n != timebase.record_length_nominal]
        if other:
            await rig.call(
                "timebase_set", TimebaseChange(record_length_nominal=other[-1])
            )
            await _a_record(rig, ch)
            timebase = await rig.call("timebase_get")
            assert timebase.record_length_nominal == other[-1], timebase
            raw = await rig.call("waveform_read", ch, width=1)
            _check_the_whole_record(raw, timebase)
            assert rig.health is Health.OK


async def check_waveform_read_is_marked_busy(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        ch = channels(rig)[0]
        _, on_check = await rig.counted("channel_on", ch)
        await _a_record(rig, ch)
        for width in _widths(family):
            await _check_the_transfer_is_marked(rig, ch, width, on_check)
        assert rig.health is Health.OK


async def _check_the_transfer_is_marked(
    rig: ScopeRig, ch: str, width: int, on_check: list[str]
) -> None:
    """One read of ``ch`` at ``width`` is marked busy (``_marked``)."""

    async def read() -> int:
        return len((await rig.call("waveform_read", ch, width=width)).codes)

    await _marked(rig, f"width {width}", ch, on_check, read)


async def _marked(
    rig: ScopeRig,
    where: str,
    named: str,
    on_check: list[str],
    read: Callable[[], Awaitable[int]],
) -> None:
    """``read``, which returns its record's size in bytes, marks the unit busy once,
    naming what it reads (``named``), around the last on-checks and the transfer
    and nothing else, for at least as long as the transfer took on the fake clock,
    and clears the marker."""
    journal = rig.journal
    # Each marker set or cleared: what, where among the messages, its end on the
    # wall clock (set) or the wall clock's time (cleared), and its reason.
    marks: list[tuple[str, int, float, str | None]] = []
    busy, cleared = journal.busy, journal.busy_cleared

    def marked(unit: str, until_wall: float, reason: str) -> None:
        marks.append(("busy", len(rig.received), until_wall, reason))
        busy(unit, until_wall, reason)

    def unmarked(unit: str) -> None:
        marks.append(("cleared", len(rig.received), rig.clock.wall(), None))
        cleared(unit)

    recorded = len(_busy_records(journal))
    start = len(rig.received)
    journal.busy, journal.busy_cleared = marked, unmarked
    try:
        size = await read()
    finally:
        journal.busy, journal.busy_cleared = busy, cleared
    assert [mark[0] for mark in marks] == ["busy", "cleared"], (
        f"{where}: the read set and cleared the busy marker as {marks}, not once"
        " around the transfer"
    )
    assert _busy_records(journal)[recorded:] == ["busy", "busy_cleared"]
    (_, up, until, reason), (_, down, ended, _) = marks
    assert reason is not None and named in reason, (
        f"{where}: the busy marker's reason {reason!r} doesn't name {named}"
    )
    # The transfer: the one message whose reply carried the record.
    transfers = [
        i for i in range(start, len(rig.received)) if rig.tap.replied[i] >= size
    ]
    assert len(transfers) == 1, (
        f"{where}: the record of {size} bytes came in reply to"
        f" {[rig.received[i] for i in transfers]}, not one message"
    )
    [at] = transfers
    transfer = rig.received[at]
    assert up <= at < down, (
        f"{where}: the transfer {transfer!r} wasn't inside the busy marker, which"
        f" held {rig.received[up:down]}"
    )
    assert rig.received[up:down] == [*on_check, transfer], (
        f"{where}: the busy marker held {rig.received[up:down]}, not only the last"
        f" on-check {on_check} and the transfer {transfer!r}"
    )
    assert ended <= until, (
        f"{where}: the busy marker ran out {ended - until:.3f} s before the transfer"
        " ended"
    )


def _busy_records(journal: Journal) -> list[str]:
    """The journal's busy markers, set and cleared, oldest first."""
    return [
        record["type"]
        for record in journal.recent_audit(10_000)
        if record["type"] in ("busy", "busy_cleared")
    ]


def _check_the_whole_record(raw: RawWaveform, timebase: Timebase) -> None:
    """``raw`` carries the whole record the timebase reads: a code for each of its
    actual points, ``raw.width`` bytes each."""
    points = timebase.record_length_actual
    assert points, f"the record length didn't read: {timebase}"
    carried, odd = divmod(len(raw.codes), raw.width)
    assert (carried, odd) == (points, 0), (
        f"width {raw.width}: the transfer carried {len(raw.codes)} bytes, not the"
        f" whole record's {points} points of {raw.width} bytes"
    )


async def check_to_waveform_marks_rails_and_sentinels_invalid(
    family, make_sim, tmp_path, **_
) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        ch = channels(rig)[0]
        averages = family.capabilities.average_counts[0]
        for mode in ("sample", "average"):
            if _uncounted(family):
                mode = {"sample": "sample", "average": "high_resolution"}[mode]
                averages = None
            await rig.call(
                "acquisition_set", AcquisitionChange(mode=mode, averages=averages)
            )
            await _a_record(rig, ch)
            for width in _widths(family):
                raw = await rig.call("waveform_read", ch, width=width)
                _check_rails(rig.driver, raw, mode)
                _check_sentinels(family, rig.driver, raw)


# Codes a decode in the wrong byte order (or the wrong sign) can't give back:
# each one's bytes differ from its swap's. Codes of fewer bits than the width are
# these, of that many bits, moved up into the high bits.
ORDER_PROBES = {
    8: [-128, -1, 0, 1, 127],
    16: [0x0102, 0x0180, -2, 0x1234, -0x1234, 0x7F00, -0x8000],
}


@dataclasses.dataclass(frozen=True)
class _Format:
    """How a record's codes go on the wire, as the family's own transfer says:
    ``width`` bytes each, in ``order`` ("big" or "little"), each carrying ``bits``
    significant bits, the high ones (the rest zero)."""

    width: int
    order: str
    bits: int

    @property
    def step(self) -> int:
        """The difference between neighbouring codes this format can carry."""
        return 1 << (8 * self.width - self.bits)


def _format(raw: RawWaveform, wf: Waveform) -> _Format:
    """The transfer's format, from the family's own declarations: the byte order
    and number format the preamble it read states (``BYT_OR``, ``BN_FMT``), and
    the bits a code carries as its waveform's provenance records them (``bits``;
    where it records none, all of the width's)."""
    width = raw.width
    signed = raw.preamble.get("BN_FMT", "RI").strip().upper()
    assert signed == "RI", (
        f"the transfer's BN_FMT is {signed!r}: the suite writes only signed codes"
        f" (RI); extend _encode for this family's format"
    )
    order = raw.preamble.get("BYT_OR", "MSB").strip().upper()
    assert width == 1 or order in ("MSB", "LSB"), f"the transfer's BYT_OR is {order!r}"
    bits = wf.provenance.get("bits", 8 * width)
    assert isinstance(bits, int) and 1 <= bits <= 8 * width, ("bits", bits)
    return _Format(width, "little" if order == "LSB" else "big", bits)


def _with_codes(driver: DigitalScope, raw: RawWaveform, codes: list[int]) -> Waveform:
    """``raw`` with its first codes replaced by ``codes``, written in the transfer's
    own format, decoded by the family; each decoded code is checked against the
    one written."""
    fmt = _format(raw, driver.to_waveform(raw))
    assert len(raw.codes) >= len(codes) * fmt.width
    block = _encode(codes, fmt)
    wf = driver.to_waveform(
        dataclasses.replace(raw, codes=block + raw.codes[len(block) :])
    )
    decoded = wf.codes[: len(codes)].astype(np.int64).tolist()
    assert decoded == codes, (
        f"width {fmt.width}: codes sent as {codes} decoded as {decoded}"
    )
    return wf


def _check_byte_order(driver: DigitalScope, raw: RawWaveform) -> None:
    """``to_waveform`` decodes a known block exactly, whatever the record held. The
    block is in the transfer's own format, so a code with fewer bits than its
    width keeps its low bits zero."""
    fmt = _format(raw, driver.to_waveform(raw))
    probes = ORDER_PROBES[8 if fmt.bits <= 8 else 16]
    half = 1 << (fmt.bits - 1)
    _with_codes(
        driver, raw, [code * fmt.step for code in probes if -half <= code < half]
    )


def _check_rails(driver: DigitalScope, raw: RawWaveform, mode: str) -> None:
    """The family applies the rails and sentinel codes it states: a code at either
    rail (``sample_meaning``'s ``clipped``, which a recording keeps and its readers go
    by) or at a sentinel code (``sentinel_codes``, in the
    provenance or its settings) decodes as invalid, and the code just inside each
    rail decodes as valid unless it is a sentinel. The values are the family's
    to choose; its own tests pin them. Codes are written in the transfer's own
    format (``_format``)."""
    width = raw.width
    where = f"{mode} mode, width {width}"
    wf = driver.to_waveform(raw)
    low, high = driver.sample_meaning(raw).clipped
    settings = wf.provenance.get("settings", {})
    declared = wf.provenance.get("sentinel_codes", settings.get("sentinel_codes", ()))
    # A family may state one list for formats that can't all carry each code
    # (a word code with its low byte set, in padded Sample): only those this
    # record's format can carry are written into it.
    fmt = _format(raw, wf)
    sentinels = [c for c in declared if c % fmt.step == 0]
    probe = [low, high, *sentinels]
    marked = _with_codes(driver, raw, probe)
    assert not marked.valid[: len(probe)].any(), (
        f"{where}: a code at a rail or a sentinel code is never valid",
        dict(zip(probe, marked.valid[: len(probe)].tolist(), strict=True)),
    )
    # The code just inside each rail, in the format's own steps, is a reading
    # unless the family states it as a sentinel: the mask stops at the rails.
    step = fmt.step
    inside = [c for c in (low + step, high - step) if c not in sentinels]
    kept = _with_codes(driver, raw, inside)
    assert kept.valid[: len(inside)].all(), (
        f"{where}: a code just inside a rail, not a sentinel, is valid",
        dict(zip(inside, kept.valid[: len(inside)].tolist(), strict=True)),
    )


def _encode(codes: list[int], fmt: _Format) -> bytes:
    """``codes`` as a transfer in ``fmt`` carries them: two's complement, in its
    byte order. A code it can't carry (low bits set that it keeps zero) is the
    check's own mistake."""
    assert all(code % fmt.step == 0 for code in codes), (codes, fmt)
    return b"".join(code.to_bytes(fmt.width, fmt.order, signed=True) for code in codes)


def _check_sentinels(family, driver: DigitalScope, raw: RawWaveform) -> None:
    """A sentinel in any numeric preamble field never decodes as a plain number."""
    for name, text in raw.preamble.items():
        if not _is_number(text):
            continue
        for value in family.capabilities.sentinels:
            changed = dict(raw.preamble) | {name: f"{value:.4E}"}
            try:
                wf = driver.to_waveform(dataclasses.replace(raw, preamble=changed))
            except ToolError:
                continue
            numbers = (wf.t0, wf.dt, wf.y_mult, wf.y_off, wf.y_zero)
            assert all(abs(n) < 1e36 for n in numbers), (name, numbers)


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


async def check_outputs_inventory(family, make_sim, tmp_path, **_) -> None:
    async with scope_rig(family, make_sim, tmp_path) as rig:
        mark = len(rig.received)
        outputs = rig.driver.outputs_inventory()
        assert isinstance(outputs, list)
        assert all(isinstance(o, str) and o.strip() for o in outputs)
        assert rig.received[mark:] == []


# --- The digital lines ---------------------------------------------------------------


@asynccontextmanager
async def _digital_rig(family, make_sim, tmp_path):
    """A rig on a model with digital lines, one 0 to 7 and one 8 to 15 (bits a
    wrong byte order would swap), both on. D1 triggers 1000 samples after the
    trigger is ready, D10 rises 250 samples later, and every other line is low.
    The trigger is halfway through the record (``_driven``)."""
    async with scope_rig(family, make_sim, tmp_path) as rig:
        if not rig.row.digital_channels:
            pytest.skip(f"{family.family_label} has no digital lines")
        for n in range(rig.row.digital_channels):
            rig.sim.set_digital_signal(f"D{n}", ())
        rig.sim.set_digital_signal("D1", ((1000, 3.3),))
        rig.sim.set_digital_signal("D10", ((1250, 3.3),))
        for line in ("D1", "D10"):
            assert (await rig.call("line_set", line, enabled=True)).enabled is True
        await rig.call("trigger_set", TriggerChange(type="edge", source="D1"))
        await rig.call("timebase_set", TimebaseChange(delay_on=True, delay_s=0.0))
        yield rig


def _driven(points: int) -> list[tuple[int, int, int]]:
    """What ``_digital_rig`` drives, as a change list of ``points`` samples: each
    row's sample, the word then and the bits that changed. From the signals alone."""
    d1, d10 = 1 << 1, 1 << 10
    middle = points // 2
    return [(0, 0, 0), (middle, d1, d1), (middle + 250, d1 | d10, d10)]


async def _capture_lines(rig: ScopeRig, tmp_path: Path) -> tuple[CaptureOut, Path]:
    """A new capture of D1 and D10, through the class, and its folder."""
    store = CaptureStore(tmp_path / "captures")
    args = CaptureIn(channels=["D1", "D10"])

    def take(ctx) -> CaptureOut:
        return capture_new(rig.driver, ctx, args, store, "session")

    out = await rig.in_sequence(take, deadline_s=120.0)
    return out, store.root / out.capture_id


def _words(folder: Path) -> list[int]:
    data = (folder / "digital.bin").read_bytes()
    return [low | high << 8 for low, high in zip(data[::2], data[1::2], strict=True)]


async def _on_checks(rig: ScopeRig) -> list[str]:
    sent = []
    for line in ("D1", "D10"):
        on, check = await rig.counted("line_on", line)
        assert on is True, f"{line} reads as {on}, not on"
        sent += check
    return sent


async def check_digital_capture_returns_the_lines(
    family, make_sim, tmp_path, **_
) -> None:
    async with _digital_rig(family, make_sim, tmp_path) as rig:
        on_checks = await _on_checks(rig)
        words: list[int] = []

        async def read() -> int:
            _, folder = await _capture_lines(rig, tmp_path)
            words.extend(_words(folder))
            return 2 * len(words)

        await _marked(rig, "the digital lines", "digital", on_checks, read)
        assert rig.health is Health.OK
    driven = _driven(len(words))
    ends = [start for start, _, _ in driven[1:]] + [len(words)]
    levels = [
        word
        for (start, word, _), end in zip(driven, ends, strict=True)
        for _ in range(start, end)
    ]
    wrong = next(
        (i for i, (a, b) in enumerate(zip(words, levels, strict=True)) if a != b), None
    )
    assert wrong is None, (
        f"sample {wrong} is {words[wrong]:#06x}, not {levels[wrong]:#06x} as driven"
    )


async def check_off_line_is_never_transferred(
    family, make_sim, tmp_path, *, channel_off, **_
) -> None:
    async with _digital_rig(family, make_sim, tmp_path) as rig:
        on_checks = await _on_checks(rig)
        lines = ("D1", "D10")
        await _a_record(rig, channels(rig)[0])
        record = len((await rig.call("digital_read", lines)).data)
        sent = rig.sent

        async def refused(where: str) -> None:
            start = len(rig.received)
            try:
                await rig.call("digital_read", lines)
            except ToolError:
                pass
            except Exception as e:  # any other end is the failure
                raise AssertionError(f"D10 off {where}: the read ended in {e!r}") from e
            else:
                raise AssertionError(f"D10 off {where}: the read was taken")
            assert rig.health is Health.OK, f"D10 off {where}: a query went unanswered"
            assert not any(n >= record for n in rig.tap.replied[start:]), (
                f"D10 off {where}: the record was transferred"
            )

        for k, message in enumerate(sent[:-1]):
            if message in on_checks:
                continue
            await rig.call("line_set", "D10", enabled=True)
            start = len(rig.received) + len(rig.sequence_start)

            def before(text: str, k: int = k, start: int = start) -> None:
                if len(rig.received) - start - 1 == k + 1:
                    channel_off(rig.sim, "D10")

            rig.tap.before = before
            try:
                await refused(f"after {message!r}")
            finally:
                rig.tap.before = None
        await refused("from the start")
        assert rig.sent == on_checks, (
            f"with D10 off, the read sent {rig.sent}, not the on-checks alone"
        )


async def check_change_list_matches_the_samples(
    family, make_sim, tmp_path, **_
) -> None:
    async with _digital_rig(family, make_sim, tmp_path) as rig:
        # A line that isn't asked for changes too.
        rig.sim.set_digital_signal("D4", ((1100, 3.3),))
        _, folder = await _capture_lines(rig, tmp_path)
        timebase = await rig.call("timebase_get")
    words = _words(folder)
    assert any(word & 1 << 4 for word in words), "D4 isn't in the samples"
    driven = _driven(len(words))
    asked = [word & (1 << 1 | 1 << 10) for word in words]
    sampled = [(0, asked[0], 0)] + [
        (i, after, before ^ after)
        for i, (before, after) in enumerate(itertools.pairwise(asked), 1)
        if before != after
    ]
    assert sampled == driven, f"the samples change at {sampled}, not {driven}"
    header, *rows = (folder / "digital-changes.csv").read_text().splitlines()
    assert header == "index,time_s,word,changed"
    cells = [row.split(",") for row in rows]
    listed = [
        (int(index), int(word, 16), int(changed, 16))
        for index, _, word, changed in cells
    ]
    assert listed == driven, f"the change list holds {listed}, not {driven}"
    # Ten divisions, with the trigger at 0 s.
    interval = 10 * timebase.seconds_per_div / len(words)
    times = [float(time) for _, time, _, _ in cells]
    expected = [(index - len(words) // 2) * interval for index, _, _ in driven]
    assert times == pytest.approx(expected, rel=1e-6, abs=interval / 1000), (
        f"the change list gives the times {times}, not {expected}"
    )


CHECKS: dict[str, Callable[..., Awaitable[None]]] = {
    "identity": check_identity,
    "refuses_limits_in_the_bench_file": check_refuses_limits_in_the_bench_file,
    "setters_return_the_readback": check_setters_return_the_readback,
    "plain_hooks_answer": check_plain_hooks_answer,
    "setups": check_setups,
    "learn_check_refuses_unknown_headers_and_queries": (
        check_learn_check_refuses_unknown_headers_and_queries
    ),
    "writing_hooks_save_first": check_writing_hooks_save_first,
    "screen_image": check_screen_image,
    "arm_single_then_running_turns_false": check_arm_single_then_running_turns_false,
    "run_and_stop_take_effect": check_run_and_stop_take_effect,
    "poll_hooks_send_one_query": check_poll_hooks_send_one_query,
    "readbacks_never_invent_values": check_readbacks_never_invent_values,
    "probe_ratio_refused_when_not_settable": (
        check_probe_ratio_refused_when_not_settable
    ),
    "waveform_read_preconditions": check_waveform_read_preconditions,
    "waveform_read_and_to_waveform": check_waveform_read_and_to_waveform,
    "waveform_read_is_marked_busy": check_waveform_read_is_marked_busy,
    "to_waveform_marks_rails_and_sentinels_invalid": (
        check_to_waveform_marks_rails_and_sentinels_invalid
    ),
    "outputs_inventory": check_outputs_inventory,
    "digital_capture_returns_the_lines": check_digital_capture_returns_the_lines,
    "off_line_is_never_transferred": check_off_line_is_never_transferred,
    "change_list_matches_the_samples": check_change_list_matches_the_samples,
}


async def run_conformance(
    family: type[DigitalScope],
    make_sim: MakeSim,
    *,
    tmp_path: Path,
    only: str | None = None,
    channel_off: ChannelOff,
    error_read: Sequence[str],
    learn_add: LearnAdd,
) -> None:
    """Run the class's checks (``CHECKS``), or only the one named, against
    ``family`` on the devices ``make_sim`` builds; ``channel_off(device, ch)``
    turns a channel off at the simulated device's front panel, ``error_read``
    is the family's error read and ``learn_add(text, unit)`` adds a unit to its
    setup text (the module docstring). Each check's state stays under
    ``tmp_path``. A check that skips (one for digital lines, on a family with
    none) ends only itself: the rest still run, and the skips are reported
    together once they have."""
    options = {
        "channel_off": channel_off,
        "error_read": error_read,
        "learn_add": learn_add,
    }
    if only is not None:
        await CHECKS[only](family, make_sim, tmp_path, **options)
        return
    skipped = []
    for name in list(CHECKS):
        try:
            await CHECKS[name](family, make_sim, tmp_path, **options)
        except pytest.skip.Exception as e:
            skipped.append(f"{name}: {e.msg}")
    if skipped:
        pytest.skip(f"every other check passed; skipped {'; '.join(skipped)}")
